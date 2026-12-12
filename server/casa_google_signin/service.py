"""Every sign-in decision a tool makes, so every plugin makes and words them
the same: the check before each call, the gate in front of every product
tool, the collect, and the setup tool.

Several processes share one data directory, and any of them can replace or
erase the sign-in at any moment. A process that is in service holds its
grant in memory, so what it has to decide before each call is whether that
grant is still the one to use. A wrong answer is silent: the call succeeds,
on a grant the user erased or replaced.

The rules, wherever they are applied here:

- The process remembers the sign-in epoch its grant was activated in. A
  full erase in any process raises the stored epoch, so a grant is used for
  a call only if this call read the stored epoch and found it unchanged. An
  epoch that cannot be read fails that one call; it never lets it through.
- A stored sign-in that is not this session's (another address or OAuth
  client) is never refreshed, activated or served here, and the process
  stops serving its own grant over it.
- A replacement by this same session is taken over in place, under the
  sign-in lock, where the epoch and the record are read again.
- Nothing a decision acts on is read before the lock that covers its write.
- Google is asked under the sign-in lock only where a stored sign-in is
  brought into service by its one refresh: the recovery, the collect pass,
  and the in-place takeover of the check. The probe asks Google without the
  lock, and `settle`, under the lock, asks nobody.
- The setup tool makes a link only under the sign-in lock, after reading
  there once more what its decision was taken from. The link is handed to
  Casa after the lock is released: Casa is never waited for under it.
"""
from __future__ import annotations

import enum
import sys
from dataclasses import dataclass

from . import casa_broker
from .auth import GoogleAuth
from .auth_flow import collect_pass, recover, start
from .casa_callback import CasaCallback
from .errors import (CallbackUnavailable, NotConnected, RefreshConfigError, RefreshRetryable,
                     RefreshScopeError, RefreshTerminal, SignInUnreadable)
from .locks import collect_lock
from .records import Credential, normalise

# How long a call that needs the sign-in waits for another process of this
# plugin to finish its own recovery, collect pass or erase (a Google answer
# or two). Read when it is used.
RECOVERY_WAIT_S = 20.0


class Settle(enum.Enum):
    """How `Service.settle` ended."""
    OK = "ok"                # the record is still the stored one (and, if asked, in service)
    BUSY = "busy"            # another process held the sign-in lock for the whole wait
    CHANGED = "changed"      # the stored sign-in is no longer that record
    ERROR = "error"          # the record could not be brought into service


@dataclass(frozen=True)
class Settled:
    """What `Service.settle` answers."""
    result: Settle
    # What the read under the lock found: on OK the record itself, on
    # CHANGED what is stored now (None: nothing). Not read on BUSY.
    record: Credential | None = None
    detail: str = ""         # on ERROR: why


# The key of a setup answer that carries the sign-in link, and the slot the
# link is handed to Casa in. The answer never holds the URL itself: Casa's
# reference when a link was handed over, None otherwise.
AUTH_SLOT = "auth_url"

# How often setup starts its decision over because the stored sign-in
# changed while it decided.
SETUP_RESTARTS = 2


@dataclass(frozen=True)
class _Link:
    """Setup's decision to hand over a sign-in link, and why."""
    status: str | None = None      # None: nothing is stored
    sentence: str = ""             # what was found, said before the link's own instructions
    undelivered: str = ""          # the same, said for a link Casa did not take
    missing: tuple[str, ...] | None = None    # the permissions the stored grant lacks


@dataclass(frozen=True)
class _Restart:
    """The stored sign-in is no longer the record a decision was taken
    from. `record` is what the read under the lock found: None, nothing."""
    record: Credential | None


@dataclass(frozen=True)
class _Minted:
    """A link made at Casa, not handed over yet."""
    auth_url: str
    redirect_uri: str
    instructions: str


def _no_link(status: str, instructions: str, account: str | None = None) -> dict:
    """A setup answer that hands over no link. `account` is given when the
    answer is about one stored sign-in of this session."""
    answer = {AUTH_SLOT: None, "status": status}
    if account is not None:
        answer["account"] = account
    answer["instructions"] = instructions
    return answer


def _permission_names(scopes) -> tuple[str, ...]:
    """Short names, as the sentences about permissions use them: the last
    part of each scope."""
    return tuple(scope.rsplit("/", 1)[-1] for scope in scopes)


class Service:
    def __init__(self, auth: GoogleAuth, cb: CasaCallback, *, on_leave=None):
        self.auth = auth
        self.cb = cb
        # Run whenever this object takes the process out of service. The
        # plugin's server drops there whatever it built from the grant. If
        # it raises, `leave` logs the exception's type and goes on. An
        # activation whose `on_activate` raised leaves through here too.
        self.on_leave = on_leave
        auth.leave_after_failed_activation = self.leave

    @property
    def in_service(self) -> bool:
        return self.auth.in_service

    def leave(self) -> None:
        """Take the process out of service: the grant first, then the
        plugin's own runtime.

        Also run when an activation's `on_activate` raised, so a plugin
        whose hook built half of its runtime drops it.

        A hook that fails is the plugin's failure, not a reason to stop
        what left service: the recovery of this call, or an erase that has
        raised the epoch and still has every file to delete. It is logged,
        and the process is out of service all the same. Only what is not an
        Exception (the process being stopped) goes through.

        The line names the exception's type, never its text: that is
        whatever the plugin put there, a token included, and producing it
        can fail. Writing the line is best effort too (standard error may
        be a closed pipe).
        """
        self.auth.deactivate()
        if self.on_leave is None:
            return
        try:
            self.on_leave()
        except Exception as exc:
            try:
                print(f"{self.auth.config.log_prefix}: the on_leave hook failed "
                      f"({type(exc).__name__}); the process is out of service all the same.",
                      file=sys.stderr)
            except Exception:
                pass

    # ── The check before every call ──────────────────────────────────────────

    def check(self) -> str | None:
        """Run before every call that needs the sign-in. None when the
        process is in service and its grant is still the one to use;
        otherwise the outcome of the recovery this call ran (the process may
        be in service after it: `in_service` says).

        A sign-in file that cannot be read stops the call with
        SignInUnreadable where the answer depends on it.

        The steps, in order: 1 here, 2 to 5 in `_still_the_one_to_use`, 6
        here again. "Leaves service" below always means `leave()`, then
        step 6.
        """
        # 1. No lock. A process that is not in service has nothing to check.
        if self.auth.in_service and self._still_the_one_to_use():
            return None
        # 6. Not in service, or just left it: recover like a fresh process.
        # The recovery takes the lock itself, waiting up to RECOVERY_WAIT_S.
        return self._recover()

    def _still_the_one_to_use(self) -> bool:
        """Steps 2 to 5 of the check, for a process in service. True: the
        grant in service serves this call. False: the process has left
        service, and the caller recovers."""
        auth, store = self.auth, self.auth.store
        served_epoch = auth.active_epoch
        served_token = auth.active_refresh_token

        # 2. No lock. The epoch first: a full erase anywhere raises it, and
        # nothing else here would notice an erase followed by a new sign-in
        # of this same session. An epoch that cannot be read raises: this
        # call fails, the grant stays in memory, and the next call reads
        # again.
        if store.epoch() != served_epoch:
            return self._left()

        # 3. No lock. The stored sign-in, as the store shows it (current
        # epoch only). A record that cannot be read just now changes
        # nothing: the epoch was confirmed a moment ago.
        try:
            stored = store.load_active()
        except SignInUnreadable:
            return True
        if stored is not None and stored.refresh_token == served_token:
            return True

        # 4. No lock. Something else is stored. Gone, or not this session's:
        # the process stops serving over it. This session's own: take it
        # over in place, below.
        if stored is None or not auth.owns(stored):
            return self._left()

        # 4a. The lock, tried once and not waited for. Busy: the grant in
        # service serves this call, whose step 2 saw it in its epoch; the
        # next call tries again.
        with collect_lock(store.dir) as held:
            if not held:
                return True

            # 4b. Under the lock: the epoch and the record again, because an
            # erase or another sign-in may have finished since step 2. An
            # epoch that cannot be read raises as in step 2, which also
            # releases the lock.
            if store.epoch() != served_epoch:
                return self._left()
            try:
                stored = store.load_active()
            except SignInUnreadable:
                return True                 # the epoch was confirmed under this lock
            if stored is None or not auth.owns(stored):
                return self._left()
            if stored.refresh_token == served_token:
                return True

            # 4c. Under the lock: bring the stored sign-in into service. It
            # is refreshed once; only Google's answer that it is dead removes
            # it. The activation reads the epoch under this same lock. (A
            # read fault in here raises: the call fails and the grant in
            # service is untouched.)
            if auth.load_active():
                return True
            if not auth.in_service:
                return False                # the activation hook failed: out of service already
            try:
                remaining = store.load_active()
            except SignInUnreadable:
                return True
            if remaining is None:
                return self._left()         # removed as dead: nothing of this epoch is stored
            # Kept and not in service yet (Google out of reach, the client
            # refused): the grant in service goes on serving, within the
            # epoch checked under this lock.
            return True
        # 5. The lock is released where the block above ends, on every path.

    def _left(self) -> bool:
        self.leave()
        return False

    def _recover(self) -> str:
        log = self.auth.config.log_prefix
        try:
            outcome = recover(self.auth, self.cb, wait=RECOVERY_WAIT_S)
        except SignInUnreadable:
            raise                           # not "error": the call stops with the read-fault sentence
        except Exception as exc:
            outcome = "error"
            print(f"{log}: sign-in recovery incomplete ({exc}).", file=sys.stderr)
        # Logged every time: a recovery nobody sees is how a lost outcome
        # goes unnoticed. What the user must hear is queued as a notice by
        # the recovery itself.
        print(f"{log}: sign-in recovery: {outcome}.", file=sys.stderr)
        return outcome

    # ── The gate before every product tool ───────────────────────────────────

    def require(self) -> None:
        """Return when this call can be served; otherwise raise NotConnected
        with the sentence that says why and what to do.

        It writes nothing and only picks a sentence, so its own reads take
        no lock. A sign-in file that cannot be read raises SignInUnreadable.
        """
        texts = self.auth.config.texts
        # 1. The check, with its own locking.
        outcome = self.check()
        if self.in_service:
            return
        # 2. A sign-in another session made says so before anything else:
        # no other sentence would tell the user what to do about it.
        stored = self.stored()
        other = self.other_session(stored)
        if other is not None:
            raise NotConnected(other)
        # 3. The recovery could not tell.
        if outcome == "busy":
            raise NotConnected(texts.require_busy)
        if outcome == "error":
            raise NotConnected(texts.require_error)
        # 4. A finished sign-in is waiting to be confirmed.
        if self.sign_in_waiting():
            raise NotConnected(texts.require_waiting)
        # 5. This session's own sign-in is stored and Google did not confirm
        # it; or nothing is stored.
        if stored is not None:
            raise NotConnected(texts.require_kept.format(account=normalise(stored.account)))
        raise NotConnected(texts.require_not_connected)

    # ── What is stored ───────────────────────────────────────────────────────

    def stored(self) -> Credential | None:
        """The stored sign-in of the current epoch, whatever address and
        client it names. Whether it is this session's is `other_session`'s
        question, asked before anything is done with it."""
        return self.auth.store.load_active()

    def other_session(self, cred: Credential | None) -> str | None:
        """None when `cred` is None or this session's; otherwise the
        sentence that says whose it is: the other address when that is what
        differs, else the other OAuth client."""
        if cred is None or self.auth.owns(cred):
            return None
        return self.auth.other_session_text(cred.owner)

    def sign_in_waiting(self) -> bool:
        """True while a finished sign-in of this session sits in the stage.

        Read from the store, not from what a recovery returned: a process in
        service runs none. Until the stage is settled nothing shows that
        another sign-in is needed. A stage whose sign-in is already the
        stored one is settled, and another session's stage is that
        session's to settle: neither counts.
        """
        store = self.auth.store
        staged = store.load_staged()
        if staged is None or not self.auth.owns(staged):
            return False
        active = store.load_active()
        return active is None or active.flow != staged.flow

    # ── What the setup tool decides with ─────────────────────────────────────

    def probe(self, cred: Credential) -> tuple[str, str] | None:
        """Ask Google whether the stored sign-in `cred` still works. None
        when it does; otherwise (kind, detail), kind one of:

        - "other_session": not this session's. Not refreshed: this client's
          answer would say nothing about it.
        - "terminal": Google says the grant is dead.
        - "retryable": Google could not be asked, its answer settles nothing
          (a busy or failing endpoint, a refusal that names no error), or
          the failure could not be classified. Not knowing is never a
          reason to sign in again.
        - "configuration": Google refused this plugin's OAuth client or the
          request, not the grant.
        - "scope": the grant lacks a permission the refresh asked for.

        Which of these a refresh failure is was decided from the token
        endpoint's own answer (`auth.classify_token_answer`); nothing is
        classified again here.

        One call to Google, made without the sign-in lock. It writes
        nothing, removes nothing and changes nothing in service: what it
        found is acted on only after `settle` has read the record again.
        """
        other = self.other_session(cred)
        if other is not None:
            return "other_session", other
        try:
            self.auth.probe_refresh(cred.refresh_token, cred.scopes)
        except RefreshTerminal as exc:
            return "terminal", str(exc)
        except RefreshRetryable as exc:
            return "retryable", str(exc)
        except RefreshScopeError as exc:        # before its base class
            return "scope", str(exc)
        except RefreshConfigError as exc:
            return "configuration", str(exc)
        except Exception as exc:
            return "retryable", str(exc)
        return None

    def settle(self, cred: Credential, live: bool) -> Settled:
        """Under the sign-in lock: is `cred`, read earlier without it, still
        the stored sign-in? If so and `live` (a probe has just shown that it
        works), bring it into service.

        The record is compared whole, every stored key: the same refresh
        token under another flow or with other scopes is another sign-in.
        "In service" means in service on this record: same mint time, same
        refresh token and the same scopes (in any order), because two
        sign-ins can share a mint time, and a refresh token too when only
        what was granted differs. A process already in service on it is left
        alone.

        The lock is waited for; no call to Google is made under it. A read
        fault raises SignInUnreadable.
        """
        auth = self.auth
        try:
            with collect_lock(auth.store.dir, wait=RECOVERY_WAIT_S) as held:
                if not held:
                    return Settled(Settle.BUSY)
                current = auth.store.load_active()
                if current is None or current != cred:
                    return Settled(Settle.CHANGED, current)
                serving = (auth.in_service
                           and auth.active_generation == current.generation
                           and auth.active_refresh_token == current.refresh_token
                           and set(auth.active_scopes) == set(current.scopes))
                if live and not serving:
                    other = self.other_session(current)
                    if other is not None:
                        # Never another session's grant, whoever asks.
                        return Settled(Settle.ERROR, current, other)
                    auth.activate(current)
        except SignInUnreadable:
            raise
        except Exception as exc:
            return Settled(Settle.ERROR, detail=str(exc))
        return Settled(Settle.OK, current)

    # ── The setup tool ───────────────────────────────────────────────────────

    def setup(self) -> dict:
        """The setup tool's answer: a sign-in link handed to Casa, or why
        none is needed or can be made now.

        Keys: `auth_url` (Casa's reference to the link, or None; never the
        URL), `instructions`, `status` (absent for the plain link that
        answers "nothing is stored"), `redirect_uri` when a link was made,
        `account` when the answer is about one stored sign-in of this
        session, `missing_permissions` with `permissions_update_needed`.

        The statuses, and nothing else: `already_connected`,
        `permissions_update_needed`, `reauthorization_needed`,
        `retry_later`, `configuration_error`, `unavailable`,
        `link_not_handed_over`.

        Safe to run again at any time, and it never raises for a closed
        callback route or a refused link: both are answers. A sign-in file
        that cannot be read raises SignInUnreadable, and nothing was made.

        Ten steps. 1 and 2 here, 3 to 7 in `_decide`, 8 in
        `_mint_if_unchanged`, 9 and 10 here again.
        """
        texts = self.auth.config.texts

        # 1. The check, with its own locking: a process that is not in
        # service recovers first. What it answered matters at step 4.
        checked = self.check()

        # 2. No lock. What is stored, whoever made it.
        record = self.stored()
        restarts = 0

        while True:
            # 3 to 7. Decide from `record`: an answer without a link, a
            # link, or (settle found another record) start over.
            decided = self._decide(record, checked if restarts == 0 else None)
            if isinstance(decided, _Link):
                # 8. Under the lock: the stored sign-in once more, then
                # the link.
                link = decided
                decided = self._mint_if_unchanged(record)
                if isinstance(decided, _Minted):
                    break
            if not isinstance(decided, _Restart):
                return decided

            # 9. No lock. The stored sign-in changed while this decided:
            # start over from what was read under the lock, twice at most.
            restarts += 1
            if restarts > SETUP_RESTARTS:
                return _no_link("retry_later", texts.changed)
            record = decided.record

        # 10. No lock. Hand the link to Casa, which posts it in the user's
        # chat. This can take seconds; every other process's calls and an
        # erase would wait on a lock held across it. A sign-in completed in
        # the meantime still gets this link: it is the newest, and replaces
        # that sign-in only if it is used.
        minted = decided
        try:
            reference = casa_broker.deposit_link(
                AUTH_SLOT, minted.auth_url, label=texts.link_label, caption=texts.link_caption)
        except casa_broker.DepositFailed as exc:
            told = texts.setup_link_not_handed_over.format(code=exc.code)
            return {AUTH_SLOT: None, "status": "link_not_handed_over",
                    "redirect_uri": minted.redirect_uri,
                    "instructions": f"{told} {link.undelivered}" if link.undelivered else told}
        answer = {AUTH_SLOT: reference, "redirect_uri": minted.redirect_uri}
        if link.status is not None:
            answer["status"] = link.status
        if link.missing is not None:
            answer["missing_permissions"] = list(link.missing)
        answer["instructions"] = (f"{link.sentence} {minted.instructions}" if link.sentence
                                  else minted.instructions)
        return answer

    def _decide(self, record: Credential | None, checked: str | None):
        """Steps 3 to 7 of setup: what `record`, read earlier, calls for.
        Returns an answer without a link (a dict), the decision to hand
        over a link (`_Link`), or `_Restart` when `settle` found another
        record stored. `checked` is what step 1's check answered, None once
        setup has started over: it belongs to the first reading.

        No lock is held here except inside `settle`; the one call to Google
        (the probe) is made without it.
        """
        auth, texts = self.auth, self.auth.config.texts

        # 3. No lock. A sign-in another session made is named before
        # anything else, and Google is not asked about it: this client's
        # answer would say nothing. Signing in replaces it.
        other = self.other_session(record)
        if other is not None:
            return _Link("reauthorization_needed", other, other)

        # 4. No lock. Nothing shows that a new sign-in is needed while
        # another process may be connecting one right now, while the check
        # failed before it could tell, or while a finished one is waiting.
        if checked == "busy":
            return _no_link("retry_later", texts.setup_check_busy)
        if checked == "error":
            return _no_link("retry_later", texts.setup_check_error)
        if self.sign_in_waiting():
            return _no_link("retry_later", texts.setup_waiting)

        # 5. No lock. Nothing is stored: the plain link.
        if record is None:
            return _Link()
        account = normalise(record.account)

        # 6. No lock. Ask Google once whether this session's stored sign-in
        # still works. The store is the judge, not what this process has in
        # service: a grant removed at Google after it was activated looks
        # healthy in memory and on disk.
        failure = self.probe(record)
        if failure is not None:
            kind, detail = failure
            if kind == "terminal":
                # Dead. Not removed here: its own session's recovery does
                # that, or the new sign-in replaces it.
                return _Link("reauthorization_needed", texts.setup_dead.format(detail=detail),
                             texts.setup_dead_no_link.format(detail=detail))
            if kind == "scope":
                # Google refused a scope and does not say which: only what
                # the recorded grant lacks is named.
                lacking = _permission_names(auth.missing_scopes(record.scopes))
                named = f" ({', '.join(lacking)})" if lacking else ""
                return _Link("permissions_update_needed",
                             texts.setup_scope_refused.format(detail=detail, named=named),
                             texts.setup_scope_refused_no_link.format(detail=detail, named=named),
                             lacking)
            if kind == "configuration":
                # The OAuth client was refused, not the grant: a new sign-in
                # would fail at its exchange for the same reason.
                return _no_link("configuration_error",
                                texts.setup_configuration.format(account=account, detail=detail),
                                account)
            if kind == "other_session":
                return _Link("reauthorization_needed", detail, detail)
            # Google could not be asked, its answer settles nothing, or
            # the failure has no name: the sign-in is presumed good, and
            # nothing is started.
            return _no_link("retry_later",
                            texts.setup_retryable.format(account=account, detail=detail), account)

        # 7. The sign-in works. `settle` takes the lock, reads the stored
        # record again and, if it is still this one, brings it into service:
        # "connected" must be true of what the tools use.
        settled = self.settle(record, live=True)
        if settled.result is Settle.BUSY:
            return _no_link("retry_later", texts.busy)
        if settled.result is Settle.CHANGED:
            return _Restart(settled.record)
        if settled.result is Settle.ERROR:
            return _no_link("unavailable",
                            texts.setup_not_in_service.format(account=account,
                                                              detail=settled.detail), account)
        lacking = _permission_names(auth.missing_scopes(record.scopes))
        if not lacking:
            return _no_link("already_connected",
                            texts.setup_already_connected.format(account=account), account)
        # In service, and granted without every permission the plugin
        # needs: one link for a new consent. The record is not touched.
        names = ", ".join(lacking)
        return _Link("permissions_update_needed", texts.setup_permissions.format(names=names),
                     texts.setup_permissions_no_link.format(names=names), lacking)

    def _mint_if_unchanged(self, record: Credential | None):
        """Step 8 of setup. The decision to hand over a link was taken from
        `record`, read without the lock; another process may have completed
        a sign-in since. Under the lock: read the stored sign-in and the
        stage once more and make the link only if the record is the same
        and no finished sign-in is waiting, so no link is ever made over a
        sign-in the decision did not know.

        The record is compared whole, as `settle` does. The link's epoch is
        read under this same lock, so no erase falls between the reading
        and the link. Returns `_Minted`, `_Restart` with what is stored
        now, or an answer without a link.
        """
        texts = self.auth.config.texts
        with collect_lock(self.auth.store.dir, wait=RECOVERY_WAIT_S) as held:
            if not held:
                return _no_link("retry_later", texts.busy)
            current = self.stored()
            if current != record:
                return _Restart(current)
            if self.sign_in_waiting():
                # The record is the one the decision was taken from, and a
                # finished sign-in of this session is waiting. Starting over
                # would read the same again, also where the stored sign-in
                # is another session's and the decision never asks what is
                # waiting: this is the answer, and it is not "changed".
                return _no_link("retry_later", texts.setup_waiting)
            try:
                made = start(self.auth, self.cb)
            except CallbackUnavailable as exc:
                return _no_link("unavailable", texts.setup_callback_closed.format(detail=exc))
        return _Minted(made["auth_url"], made["redirect_uri"], made["instructions"])

    # ── The collect tool ─────────────────────────────────────────────────────

    def collect(self) -> dict:
        """The collect tool's result: the check first, so a stage a stopped
        process left is settled and its sentence queued, then one collect
        pass, which reads everything it acts on under the sign-in lock."""
        self.check()
        return collect_pass(self.auth, self.cb)
