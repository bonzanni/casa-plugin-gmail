"""Orchestration for the casa-callback OAuth flow.

Holds the collect lock, parses casa's relayed query, starts a flow, and runs
the collect pass. Everything that decides ORDER lives here; `auth` owns the
OAuth protocol, `token_store` owns durability, `casa_callback` owns the spool.
"""
from __future__ import annotations

import errno
import fcntl
import os
import secrets
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from auth import (ExchangeConfigError, ExchangeRetryable, ExchangeTerminal,
                  RefreshRetryable, RefreshTerminal, missing_scopes)
from casa_callback import attempt_order
from token_store import StagedFlowMismatch

LOCK_NAME = "collect.lock"


class MalformedCallback(ValueError):
    """The provider's query is not a usable single code or single error."""


_LOCK_POLL_S = 0.05


@contextmanager
def collect_lock(data_dir, wait: float = 0.0):
    """Serialize the collect pass and credential recovery.

    Both touch the single staged slot, so they must not interleave. server's
    `_tool` runs every tool on the event-loop thread, so two tool calls cannot
    overlap in-process; this guards a second server process and any change to
    that.

    Yields True when held, False when another holder has it. Contention is a
    no-op for the caller — never a second held-journal recovery.

    `wait` > 0 keeps trying for that many seconds before giving up. A holder is
    another process's recovery or collect pass, which ends after a token
    refresh or two, so the caller that needs the credential can afford to wait
    it out rather than fail.
    """
    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
            if time.monotonic() >= deadline:
                break
            time.sleep(_LOCK_POLL_S)
        yield acquired
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def parse_callback_query(pairs) -> tuple[str | None, str | None]:
    """Extract exactly one `code` OR one `error` from casa's ordered pair list.

    Casa preserves duplicate keys and their order on purpose, so this is a list
    of [key, value] lists, NOT a mapping — a dict() would let a duplicate
    shadow the real value.
    """
    if not isinstance(pairs, list):
        raise MalformedCallback("callback query is not a list of pairs")
    codes, errors = [], []
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        key, value = pair[0], pair[1]
        if key == "code":
            codes.append(value)
        elif key == "error":
            errors.append(value)
    if len(codes) > 1 or len(errors) > 1:
        raise MalformedCallback("callback query carries a duplicated code or error")
    if codes and errors:
        raise MalformedCallback("callback query carries both a code and an error")
    if not codes and not errors:
        raise MalformedCallback("callback query carries neither a code nor an error")
    if codes:
        if not codes[0]:
            raise MalformedCallback("callback query carries an empty code")
        return codes[0], None
    if not errors[0]:
        raise MalformedCallback("callback query carries an empty error")
    return None, errors[0]


MINT_META = {"kind": "gmail-oauth", "v": 1}      # start() adds "epoch" and "address"

OLD_SIGN_IN_TEXT = ("A sign-in result that may date from before Gmail was erased was "
                    "discarded. Run setup_gmail to see whether anything is needed.")


def attempt_epoch(rec: dict) -> int:
    """The sign-in epoch a link was minted in: `rec["meta"]["epoch"]` when it
    is an int, else 0 (a link from 0.18.0 or earlier says nothing, and counts
    as minted before the first erase)."""
    meta = rec.get("meta")
    if isinstance(meta, dict) and type(meta.get("epoch")) is int:
        return meta["epoch"]
    return 0


def attempt_address(rec: dict) -> str | None:
    """The address a link was made for: `rec["meta"]["address"]`, or None
    (a link from 0.18.0 or earlier, which any process collects)."""
    meta = rec.get("meta")
    address = meta.get("address") if isinstance(meta, dict) else None
    return address if isinstance(address, str) else None


def for_another_address(auth, address: str | None) -> bool:
    """A link or stage made for an address other than this process's. Two
    Gmail processes with different addresses share the data directory while
    an old session outlives a change of GMAIL_USER_EMAIL; each leaves the
    other's sign-in alone."""
    return address is not None and address != auth.subject_email.lower()


def start(auth, cb) -> dict:
    """Mint a state into the spool and build the Google authorization URL.

    No local flow store: only a state we minted can produce a result, and the
    result's filename IS that state's hash, so CSRF protection is structural.
    The link carries the sign-in epoch it was minted in and the address it is
    for (Casa copies the meta into the attempt record); the collect pass
    exchanges only a link of the current epoch, in a process configured for
    that address. Takes no lock: an erase that raises the epoch after this
    read leaves the link a pre-erase one, and it is refused.
    """
    route = cb.resolve()
    state = secrets.token_urlsafe(32)
    cb.mint(state, {**MINT_META, "epoch": auth.store.epoch(),
                    "address": auth.subject_email.lower()})
    return {
        "auth_url": auth.build_auth_url(route.redirect_uri, state),
        "redirect_uri": route.redirect_uri,
        # Delivery-neutral: `setup_gmail` hands `auth_url` to Casa, which posts
        # it and alone can say whether it arrived. The browser warning still
        # travels with it. Its failure is the one this flow cannot see: Google
        # refuses OAuth inside an embedded browser, so no callback ever arrives
        # and there is nothing to collect or report.
        "instructions": (
            "An authorization link for the user was handed to Casa, which "
            "reports whether it reached their chat. It must be opened in a "
            "real browser — not Telegram's or another chat app's built-in "
            "browser, which Google refuses to run OAuth sign-in in; "
            "long-press the link and choose 'Open in Chrome'/'Open in "
            "Safari', or copy it across. Then grant access. When the browser "
            "shows 'Response received', the user is done — I'll be notified "
            "automatically and will finish the setup. If Google reports "
            "redirect_uri_mismatch, register the redirect_uri above with the "
            "OAuth client."
        ),
    }


def reconcile_stage(auth, cb, notify: bool = False) -> tuple[str, str]:
    """Step 0. Resolve the single staged slot before any attempt is considered.

    A stage does not only appear after a crash — a getProfile timeout leaves one
    behind in a perfectly healthy process. Since no flow may be exchanged while
    a stage exists, every stage must reach a decision here.

    Returns (outcome, message) with outcome in {none, promoted, settled, retain}.

    `notify` is the ROUTING decision for the message, and belongs here because
    ordering does: when the caller has no live channel to the user (credential
    recovery), every message that accompanies an ack is persisted BEFORE that
    ack, so a later collect can still say what happened. `collect_pass` relays
    its own return value, so it leaves notify False — that, and not any
    after-the-fact string comparison, is what makes a duplicate impossible.
    """
    def settle(disposition: str, message: str) -> str:
        """Persist the notice (if nobody is listening), THEN let the caller ack.

        Keyed by flow + disposition, and not by chance: an ack that fails
        leaves the stage in place, so the next recovery reaches this same
        disposition for this same flow and would otherwise queue the identical
        sentence a second time.
        """
        if notify:
            auth.store.queue_notice(f"{staged.flow}:{disposition}", message)
        return message

    staged = auth.store.load_staged()
    if staged is None or not staged.flow:
        return "none", ""
    if for_another_address(auth, staged.bound):
        # Not "retain": that would stop every pass here. This process's next
        # exchange replaces the stage, which costs that address one sign-in.
        return "none", (
            f"A Gmail sign-in for {staged.bound} is waiting for the Gmail process "
            f"configured for that address; this one is configured for "
            f"{auth.subject_email} and left it alone.")

    active = auth.store.load_active()
    if active is not None and active.flow == staged.flow:
        # Post-promote residue: the flow already committed.
        auth.store.discard_staged()
        return "none", ""

    missing = missing_scopes(staged.scopes)
    if missing:
        # The user unticked a permission on Google's consent screen. Promoting
        # would replace a working credential with one that cannot do the job,
        # so settle like a wrong-account grant: the active credential stays,
        # the stage goes. Decided from the recorded grant alone — no refresh.
        names = ", ".join(scope.rsplit("/", 1)[-1] for scope in missing)
        message = settle(
            "missing_scopes",
            f"That authorization did not grant every Gmail permission this "
            f"plugin needs (missing: {names}). Nothing was changed. Please "
            "authorize again and leave every permission ticked."
        )
        cb.ack(staged.flow)
        auth.store.discard_staged()
        return "settled", message

    try:
        account = auth.refresh_and_verify(staged.refresh_token)
    except RefreshRetryable as exc:
        # Keep the stage AND the active credential; the nudge will re-fire.
        return "retain", f"Could not verify the pending authorization yet ({exc})."
    except RefreshTerminal as exc:
        # Settle it, or it wedges the slot forever. Ack BEFORE unlink so a
        # successor never finds a journal with no disposition — and settle()
        # BEFORE the ack, so the sentence outlives the teardown.
        message = settle(
            "terminal",
            f"The pending Gmail authorization is no longer valid ({exc}). "
            "Please start authorization again."
        )
        cb.ack(staged.flow)
        auth.store.discard_staged()
        return "settled", message
    except Exception as exc:
        # refresh_and_verify is a refresh AND a getProfile; the second half
        # raises neither typed error (a plain ValueError for any HttpError, and
        # transport failures raw). Unclassified ⇒ retain, the same policy the
        # refresh itself uses: never destroy a credential on ambiguity, and
        # never let the stage wedge every future attempt at step 0.
        return "retain", f"Could not verify the pending authorization yet ({exc})."

    if not account:
        # getProfile answered without an emailAddress. That is a failed
        # verification, NOT a wrong-account verdict — settling it here would ack
        # and discard a stage that may be perfectly good.
        return "retain", (
            "Could not confirm which account the pending authorization belongs to."
        )

    if account.lower() != auth.subject_email.lower():
        message = settle(
            "wrong_account",
            f"That authorization was granted by {account}, but this plugin is "
            f"configured for {auth.subject_email}. Nothing was changed — the "
            "existing connection is untouched. Please retry with the right account."
        )
        cb.ack(staged.flow)
        auth.store.discard_staged()
        return "settled", message

    try:
        committed = auth.store.promote(staged.flow, account)
    except StagedFlowMismatch as exc:
        return "retain", f"Pending authorization changed under us ({exc})."

    try:
        auth.activate(committed)
    except Exception as exc:
        # Activation failure is retryable, and the ack must not happen: the
        # credential is already durably promoted, so the next pass recovers it
        # through the `claimed` / `active.flow == h` committed path.
        return "retain", (
            f"Gmail is authorized but I could not finish setting up ({exc}); "
            "I'll retry."
        )
    message = settle("connected", f"Gmail connected as {account}.")
    cb.ack(staged.flow)
    return "promoted", message


def recover(auth, cb, wait: float = 0.0) -> str:
    """Read env, load the active credential, then reconcile any stage — all
    under the lock, as ONE unit.

    Run by the server when a tool needs the credential and the process is not
    yet in service, never at start-up: start-up must answer the MCP handshake
    without waiting on Google or on another process's lock.

    Active FIRST: a transient failure verifying a stage must never leave the
    process unauthenticated when a good active credential is on disk.

    `validate_and_init` can itself mutate the store (it removes a terminally
    dead active token), so it must be inside the lock, not before it. This is
    the whole of the plugin's credential recovery — `server` must not call
    `validate_and_init` separately. A missing env var still exits the
    process: SystemExit is a BaseException and is not caught by the caller.

    The env read is hoisted OUT of the lock. It touches no store state, so the
    "env validation, active-token loading and staged recovery are one unit"
    rule is untouched — but a contended lock must not leave the process with no
    client id and no subject email, which would make setup_gmail emit
    `client_id=None` and gmail_auth_collect fail on the account comparison.
    """
    auth.read_env()
    with collect_lock(auth.store.dir, wait) as acquired:
        if not acquired:
            return "busy"
        auth.validate_and_init()
        try:
            # notify=True: there is no live channel here — the tool that
            # needed the credential does not relay these messages. Whatever this
            # resolves — a promote, a wrong-account rejection, a terminal
            # settle — is acked, and casa's ack tears the attempt down, so the
            # next collect_pass would find nothing left to report. The notice
            # is what carries the outcome into that call.
            outcome, _message = reconcile_stage(auth, cb, notify=True)
        except Exception as exc:
            print(
                f"Gmail plugin: credential recovery failed ({exc}).",
                file=sys.stderr,
            )
            return "error"
        return outcome


_COLLECT_RETRIES = 3
_COLLECT_BACKOFF_S = 0.2

_DONE_TEXT = {
    "expired": "that authorization link expired before it was used",
    "expired_unread": "that authorization completed but expired before I collected it",
    "publish_failed": "casa could not record that authorization result",
    "evicted": "that authorization was discarded by casa",
    "collected": "that authorization was already handled",
}


def _committed_generation(active):
    """(generation, flow) or None. A migrated legacy credential has neither and
    therefore supersedes nothing."""
    if active is None or active.flow is None or active.generation is None:
        return None
    return (active.generation, active.flow)


def _obtain_result(cb, rec, active):
    """Return (kind, payload).

    kind: "record" (usable result), "committed" (this flow already promoted),
    "unrecoverable" (claimed with no journal), "retry" (transient ENOENT).
    """
    h = rec["state_hash"]
    for attempt_no in range(_COLLECT_RETRIES):
        try:
            return "record", cb.collect(h)
        except FileNotFoundError:
            if rec.get("claimed"):
                break
            if attempt_no < _COLLECT_RETRIES - 1:
                time.sleep(_COLLECT_BACKOFF_S)
    if not rec.get("claimed"):
        return "retry", None
    # Claimed: our own store is the tiebreaker (casa's collect() contract).
    if active is not None and active.flow == h:
        return "committed", None
    held = cb.held(h)
    if held is None:
        return "unrecoverable", None
    return "record", held


def collect_pass(auth, cb) -> dict:
    """Collect and settle every callback result waiting for this plugin.

    Idempotent by contract — casa may nudge more than once.
    """
    with collect_lock(auth.store.dir) as acquired:
        if not acquired:
            return {"status": "busy", "messages": [], "promoted": False}
        out = _locked_pass(auth, cb)
        # Only here: the pass returned normally, so `out` really does carry
        # every notice the peek handed over, and this offer of it counts.
        # Counting at the peek instead would let any failure below — a raising
        # cb.attempts(), a crash mid-exchange — burn an offer nobody ever read.
        # A return is still not proof anyone READ it, which is why the offer is
        # counted rather than the notice retired; the durable count is what
        # bounds the repeats.
        auth.store.record_notices_offered()

    if out["status"] == "ok" and not out["messages"] and not out["promoted"]:
        # A pass that did nothing must not read as a success. This tool is
        # documented as safe to call repeatedly, so an empty pass is normal —
        # a stale or replayed link produces one — and `status: "ok"` with no
        # messages leaves the agent with nothing to relay but a green light it
        # has no basis for. Say plainly that nothing was found. Not an error:
        # nothing failed.
        out["messages"].append(
            "No authorization result was waiting — nothing was collected. This "
            "does NOT confirm that Gmail authorization succeeded. If you were "
            "expecting a result, open the link you were already given and "
            "complete it, but only if Gmail has not been erased since it was "
            "created; otherwise run setup_gmail. If that link is gone, run "
            "setup_gmail too — it reports already_pending until the "
            "outstanding link expires, and mints a fresh one after that."
        )
    return out


def _locked_pass(auth, cb) -> dict:
    """The pass proper, run under the collect lock.

    Every `return` here is a normal return whose `messages` carry the peeked
    notices; anything raised leaves the offer uncounted and them on disk.
    """
    out = {"status": "ok", "messages": [], "promoted": False}

    # Anything a previous credential recovery resolved with nobody listening.
    # Peeked FIRST so it reads in the order it happened, and peeked here rather
    # than at the end because every early return below must still carry it.
    # Peek, not drain: the durable copy outlives this pass, and collect_pass
    # counts this offer against it only once the pass has returned — the copy
    # is retired by exhausting its offer budget and by nothing else.
    # reconcile_stage runs with notify False from this point on, so nothing
    # this pass produces can also land in the notice file.
    out["messages"].extend(auth.store.peek_notices())

    outcome, message = reconcile_stage(auth, cb)
    if message:
        out["messages"].append(message)
    if outcome == "retain":
        out["status"] = "retry_later"
        return out
    if outcome == "promoted":
        out["promoted"] = True

    committed = _committed_generation(auth.store.load_active())
    epoch = auth.store.epoch()            # no erase can raise it during the pass: it holds the lock

    for rec in cb.attempts():
        h = rec["state_hash"]
        address = attempt_address(rec)
        if for_another_address(auth, address):
            # Not collected, not exchanged, not acked: the process configured
            # for that address collects it, or Casa expires it.
            if rec.get("status") == "result_ready":
                out["messages"].append(
                    f"A Gmail sign-in started for {address} was left for the Gmail "
                    f"process configured for that address; this one is configured "
                    f"for {auth.subject_email}. Start a new session so the changed "
                    "GMAIL_USER_EMAIL is read.")
            continue
        if committed is not None and attempt_order(rec) < committed:
            cb.ack(h)
            out["messages"].append("Discarded a superseded authorization link.")
            continue

        status = rec.get("status")
        if status == "awaiting_redirect":
            continue
        if status == "done":
            reason = _DONE_TEXT.get(rec.get("outcome"), "that authorization ended")
            out["messages"].append(f"Nothing to collect — {reason}.")
            cb.ack(h)
            continue
        if attempt_epoch(rec) != epoch:
            # Minted before a full erase: never exchanged, also when its code
            # already sits in Casa's journal.
            cb.ack(h)
            out["messages"].append(OLD_SIGN_IN_TEXT)
            continue

        active = auth.store.load_active()
        kind, payload = _obtain_result(cb, rec, active)
        if kind == "retry":
            out["status"] = "retry_later"
            continue
        if kind == "committed":
            if (active.account or "").lower() != auth.subject_email.lower():
                # The flow committed, but for another account: never put it
                # into service. The file stays (load_active refuses it too).
                cb.ack(h)
                out["messages"].append(
                    f"Gmail's stored sign-in is for {active.account}, but this plugin is "
                    f"configured for {auth.subject_email}, so it was not connected. Run "
                    f"setup_gmail and sign in as {auth.subject_email}.")
                continue
            try:
                auth.activate(active)
            except Exception as exc:
                # Ack only after activate() succeeds. A failed runtime
                # rebuild is process-wide, so the remaining attempts would
                # fail identically: end the pass, ack nothing, let the
                # nudge re-fire.
                out["status"] = "retry_later"
                out["messages"].append(
                    f"Gmail is authorized but I could not finish setting up "
                    f"({exc}); I'll retry.")
                return out
            cb.ack(h)
            out["promoted"] = True
            out["messages"].append("Gmail is already connected.")
            continue
        if kind == "unrecoverable":
            out["messages"].append(
                "An authorization result was lost before I could read it. "
                "Please start authorization again.")
            cb.ack(h)
            continue

        try:
            code, error = parse_callback_query(payload.get("query"))
        except MalformedCallback as exc:
            out["messages"].append(f"Unusable authorization response ({exc}).")
            cb.ack(h)
            continue
        if error:
            out["messages"].append(
                f"Authorization was not granted ({error}). Nothing has changed.")
            cb.ack(h)
            continue

        try:
            token = auth.exchange_code(code, cb.resolve().redirect_uri)
        except ExchangeTerminal as exc:
            out["messages"].append(f"That authorization could not be completed "
                                   f"({exc}). Please start again.")
            cb.ack(h)
            continue                      # terminal: fall through is safe
        except ExchangeConfigError as exc:
            # Neither of the other two dispositions. NOT an ack: the
            # authorization code is still good, and casa's ack tears the
            # attempt down, so acking here would destroy something usable over
            # a misconfiguration. NOT a fall-through either: every remaining
            # attempt would be exchanged against the same rejected client and
            # fail identically, burning them all. So end the pass, as the
            # retryable branch does — but say the opposite thing, because
            # waiting will not fix this and neither will re-authorizing.
            out["messages"].append(
                f"That authorization could not be completed: Google refused "
                f"the token exchange in a way that points at this plugin's "
                f"OAuth client configuration rather than at the authorization "
                f"itself ({exc}). The authorization is still good and nothing "
                "has been discarded, so do NOT start another one — it would be "
                "exchanged against the same rejected client and fail at "
                "exactly this point. Check that GMAIL_CLIENT_ID and "
                "GMAIL_CLIENT_SECRET in casa's plugin environment still match "
                "the Google OAuth client. Correcting them is not enough on its "
                "own: I read them once when this session started, so a new "
                "session (or a plugin restart) has to pick up the corrected "
                "values before this authorization can be completed.")
            out["status"] = "configuration_error"
            return out                    # never fall through, and never ack
        except ExchangeRetryable as exc:
            out["messages"].append(f"Temporary problem completing authorization "
                                   f"({exc}); I'll retry.")
            out["status"] = "retry_later"
            return out                    # never fall through: it would
                                          # overwrite the staged slot

        auth.store.stage(token["refresh_token"], h, rec.get("minted_ts"),
                         tuple(str(token.get("scope") or "").split()), address)
        stage_outcome, stage_message = reconcile_stage(auth, cb)
        if stage_message:
            out["messages"].append(stage_message)
        if stage_outcome == "promoted":
            out["promoted"] = True
            committed = _committed_generation(auth.store.load_active())
            continue
        if stage_outcome == "retain":
            out["status"] = "retry_later"
            return out
        # "settled" — dead or wrong-account; try the next attempt.

    return out
