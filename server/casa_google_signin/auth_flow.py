"""The order of a sign-in through Casa's callback: start a link, finish a
stage, recover at the first call, and collect what is waiting.

`auth` owns the OAuth protocol, `token_store` the files, `casa_callback` the
spool; everything that decides order is here. Every step that reads or
writes a sign-in file runs under the sign-in lock.

What is accepted, and not handled here:

- No token is ever revoked at Google. A token the plugin lets go of is
  deleted, and stays valid at Google until the user removes the app's access.
- A process stopped between Google's answer to an exchange and the first
  write of the stage loses that token: the code is spent and nothing names
  the token.
- A sign-in Google cannot verify for five minutes is dropped, also when
  Google was only out of reach.
- A collection stopped between discarding a stage and answering loses that
  answer's sentence, unless a recovery had queued it.
"""
from __future__ import annotations

import secrets
import sys
import time
from dataclasses import dataclass

from . import records
from .casa_callback import CasaCallback
from .errors import (ExchangeConfigError, ExchangeRetryable, ExchangeTerminal, MalformedCallback,
                     RefreshTerminal, SignInUnreadable, StagedFlowMismatch)
from .locks import collect_lock
from .token_store import NOTICE_OFFER_LIMIT

# A stage Google cannot verify is kept this long after it was written, then
# dropped.
STAGE_VERIFY_LIMIT_S = 300.0

_COLLECT_RETRIES = 3
_COLLECT_BACKOFF_S = 0.2


def parse_callback_query(pairs) -> tuple[str | None, str | None]:
    """Exactly one `code` or one `error` from Casa's ordered pair list.

    Casa keeps duplicate keys and their order on purpose, so this is a list
    of [key, value] lists, not a mapping: a dict would let a duplicate shadow
    the real value.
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
        if not isinstance(codes[0], str) or not codes[0]:
            raise MalformedCallback("callback query carries an empty code")
        return codes[0], None
    if not isinstance(errors[0], str) or not errors[0]:
        raise MalformedCallback("callback query carries an empty error")
    return None, errors[0]


def start(auth, cb: CasaCallback) -> dict:
    """Mint a state at Casa and build the Google authorization URL.

    No local flow store: only a state this plugin minted can produce a
    result, and the result's name is that state's hash. The link carries the
    sign-in epoch it was minted in and the owner key of this session; a
    collect pass exchanges only a link of the current epoch, and only in the
    session it belongs to. Takes no lock itself.
    """
    route = cb.resolve()
    state = secrets.token_urlsafe(32)
    cb.mint(state, records.link_meta_payload(auth.config.slug, auth.store.epoch(), auth.owner))
    return {
        "auth_url": auth.build_auth_url(route.redirect_uri, state),
        "redirect_uri": route.redirect_uri,
        "instructions": auth.config.texts.link_instructions,
    }


# ── The stage ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _Staged:
    outcome: str            # none | promoted | settled | retain
    message: str
    flow: str | None = None    # the flow a promotion connected


def reconcile_stage(auth, cb: CasaCallback, notify: bool = False) -> tuple[str, str]:
    """Bring the one staged slot to a decision. The caller holds the sign-in
    lock.

    A stage does not only appear after a stop: a failed identity request
    leaves one behind in a healthy process. No link is exchanged while a
    stage exists, so every stage must reach a decision here.

    Returns (outcome, message), outcome one of none, promoted, settled,
    retain.

    A stage that is not connected is dropped in one fixed order: its verdict
    is written on it, the notice is queued, the flow is acked, the stage is
    discarded, its token with it. A process stopped anywhere in that order
    finds the verdict on its next pass and finishes the same decision without
    asking Google again, whose second answer could differ.

    `notify` says whether the message must outlive this call. A recovery has
    nobody listening, so every message that goes with an ack is queued as a
    notice before that ack, for a later collect to relay. A collect pass
    relays what this returns itself and leaves `notify` False.
    """
    result = _reconcile(auth, cb, notify)
    return result.outcome, result.message


def _reconcile(auth, cb: CasaCallback, notify: bool) -> _Staged:
    store, texts = auth.store, auth.config.texts
    staged = store.load_staged()
    if staged is None:
        return _Staged("none", "")
    if not auth.owns(staged):
        # Another session's sign-in, settled only there. "none", never
        # "retain", which would end every pass here for as long as the stage
        # exists; this session's own next exchange overwrites it.
        return _Staged("none", auth.other_session_text(staged.owner))

    active = store.load_active()
    if active is not None and active.flow == staged.flow:
        store.discard_staged()             # left over from a promotion that already happened
        return _Staged("none", "")

    def drop(disposition: str, message: str, account: str | None = None) -> _Staged:
        """Verdict, notice, ack, discard, in that order.

        The notice is keyed by flow and disposition: an ack that fails leaves
        the stage in place, so the next recovery reaches the same decision
        for the same flow and must not queue the sentence twice. The ack
        comes before the discard, so a successor never finds a collected
        result with no decision; the notice before the ack, so the sentence
        outlives the teardown.
        """
        if staged.verdict is None:
            store.record_verdict(staged.flow, disposition, message, account)
        if notify:
            store.queue_notice(records.notice_key(staged.flow, disposition), message, auth.owner)
        cb.ack(staged.flow)
        store.discard_staged()
        return _Staged("settled", message)

    if staged.verdict is not None:         # decided before a stop: finish it, ask nobody
        verdict = staged.verdict
        return drop(verdict["disposition"], verdict["message"], verdict["account"])

    missing = auth.missing_scopes(staged.scopes)
    if missing:
        # The user unticked a permission on Google's consent screen.
        # Promoting would replace a working sign-in with one that cannot do
        # the job. Decided from the recorded grant alone, without a refresh.
        names = ", ".join(scope.rsplit("/", 1)[-1] for scope in missing)
        return drop("missing_scopes", texts.missing_scopes_drop.format(names=names))

    try:
        account = auth.refresh_and_verify(staged.refresh_token)
    except RefreshTerminal as exc:
        return drop("terminal", texts.terminal_drop.format(detail=exc))
    except Exception:
        # A retryable failure, or anything unclassified: keep the stage and
        # the active record. Never destroy a grant on ambiguity, but never
        # keep one Google cannot verify past the limit either, or it would
        # end every later pass here.
        if time.time() - staged.staged_ts > STAGE_VERIFY_LIMIT_S:
            return drop("unverified", texts.dropped)
        return _Staged("retain", texts.stage_retry)

    if not account:
        # Google answered without a verified address: nothing shows the
        # sign-in is the configured account's.
        return drop("no_account", texts.no_account)
    if account != auth.subject_email:
        return drop("wrong_account", texts.wrong_account.format(
            account=account, configured=auth.subject_email), account)

    try:
        committed = store.promote(staged.flow, account)
    except StagedFlowMismatch as exc:
        return _Staged("retain", texts.stage_changed.format(detail=exc))
    try:
        auth.activate(committed)
    except SignInUnreadable:
        raise
    except Exception as exc:
        # No ack: the sign-in is promoted on disk, and the next pass brings
        # it into service through the attempt that is still there.
        return _Staged("retain", texts.activation_failed.format(detail=exc), committed.flow)
    message = texts.connected.format(account=account)
    if notify:
        # After the promotion, before the ack: the notice holds only while
        # its record is the stored one.
        store.queue_notice(records.notice_key(committed.flow, records.CONNECTED), message,
                           auth.owner)
    cb.ack(committed.flow)
    return _Staged("promoted", message, committed.flow)


def recover(auth, cb: CasaCallback, wait: float = 0.0) -> str:
    """Bring the stored sign-in into service, then finish any stage, under
    the sign-in lock as one unit. Returns "busy" when the lock is held
    elsewhere, otherwise the stage's outcome, or "error".

    Run when a call needs the sign-in and the process is not in service,
    never at start-up: start-up answers the MCP handshake without waiting on
    Google or on another process's lock. The session's configuration was read
    at start-up (`GoogleAuth.read_env`) and is not read again here.

    The active record first: a failure to verify a stage must never leave
    the process out of service while a good sign-in is on disk.

    A sign-in file that cannot be read is not folded into "error": the call
    stops with SignInUnreadable.
    """
    with collect_lock(auth.store.dir, wait) as held:
        if not held:
            return "busy"
        auth.load_active()
        try:
            # Whatever this decides is acked, and the ack tears the attempt
            # down, so the next collect would find nothing to report: the
            # notice carries the outcome into that call.
            return _reconcile(auth, cb, notify=True).outcome
        except SignInUnreadable:
            raise
        except Exception as exc:
            print(f"{auth.config.log_prefix}: sign-in recovery failed ({exc}).", file=sys.stderr)
            return "error"


# ── The collect pass ─────────────────────────────────────────────────────────

@dataclass
class _Sentence:
    """A sentence the pass may put into its answer. Nothing is put in before
    the end of the pass: only then is it known which sentences still hold."""
    text: str
    connected_flow: str | None = None    # the flow of the sign-in it announces as connected
    notice: dict | None = None           # the queued notice it came from


def _obtain_result(cb: CasaCallback, rec: dict, active):
    """(kind, payload). kind: "record" (a usable result), "committed" (this
    flow is already the active record), "unrecoverable" (picked up earlier,
    and nothing left to read), "retry" (not published yet)."""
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
    # Picked up before by a collector that stopped: the store decides.
    if active is not None and active.flow == h:
        return "committed", None
    held = cb.held(h)
    if held is None:
        return "unrecoverable", None
    return "record", held


def collect_pass(auth, cb: CasaCallback) -> dict:
    """Collect and settle every sign-in result waiting for this session.
    Safe to call again: Casa may nudge more than once.

    The whole pass runs under the sign-in lock, which is not waited for: a
    lock held elsewhere answers `busy` and nothing is read.

    The answer is decided once, at the end, against the record that is
    stored then. Until that point the pass only gathers sentences, so
    nothing a later step does (a second sign-in connected, an activation
    that fails) can leave an untrue "connected" in the answer. Anything
    raised ends the pass with no answer, and no queued notice is counted as
    offered.
    """
    with collect_lock(auth.store.dir) as held:
        if not held:
            return {"status": "busy", "messages": [], "promoted": False}
        status, sentences = _gather(auth, cb)
        return _answer(auth, status, sentences)


def _gather(auth, cb: CasaCallback) -> tuple[str, list[_Sentence]]:
    """Steps 1 to 3 of the pass: the queued notices, the stage, then each
    attempt. Returns the status and every sentence gathered, in order."""
    store, texts, config = auth.store, auth.config.texts, auth.config
    sentences: list[_Sentence] = []

    def say(text: str, connected_flow: str | None = None) -> None:
        sentences.append(_Sentence(text, connected_flow))

    # 1. What an earlier recovery settled with nobody listening. Read first,
    # so it reads in the order it happened.
    for notice in store.peek_notices(auth.owner):
        sentences.append(_Sentence(notice["message"], records.connected_flow(notice["key"]), notice))

    # 2. The stage.
    staged = _reconcile(auth, cb, notify=False)
    if staged.message:
        say(staged.message, staged.flow if staged.outcome == "promoted" else None)
    if staged.outcome == "retain":
        return "retry_later", sentences

    # A stage another session left here: its flow is that session's.
    theirs = store.load_staged()
    their_flow = theirs.flow if theirs is not None and not auth.owns(theirs) else None

    status = "ok"
    # 3. Each attempt, newest first; the first branch that fits decides.
    for rec in cb.attempts():
        h = rec["state_hash"]
        meta = records.parse_link_meta(rec.get("meta"), config.slug)
        if meta is None:
            continue                     # not a sign-in link of this plugin: nothing is done with it
        epoch, owner = meta
        if h == their_flow or not auth.owner.same(owner):
            # Left for the session that minted it: no collect, no exchange,
            # no ack. Casa expires it if that session never comes.
            if rec.get("status") == "result_ready":
                say(auth.other_session_text(owner if not auth.owner.same(owner) else theirs.owner))
            continue
        minted_ts = rec.get("minted_ts")
        if not records.is_mint_time(minted_ts):
            # Without a mint time the sign-in could not be ordered against
            # any other, so its code is never exchanged.
            cb.ack(h)
            say(texts.no_mint_time)
            continue
        active = store.load_active()
        if active is not None and (minted_ts, h) < (active.generation, active.flow):
            cb.ack(h)
            say(texts.superseded)
            continue
        if rec.get("status") == "done":
            say(_done_text(texts, rec.get("outcome")))
            cb.ack(h)
            continue
        if not store.is_current(epoch):
            # A link from before an erase. Its code is never exchanged, also
            # when a collector picked the result up before the erase and the
            # code sits, still usable, in Casa's journal; and it is acked
            # also while nobody has used it yet.
            cb.ack(h)
            say(texts.old_sign_in)
            continue
        if rec.get("status") == "awaiting_redirect":
            continue

        kind, payload = _obtain_result(cb, rec, active)
        if kind == "retry":
            status = "retry_later"
            continue
        if kind == "committed":
            if not auth.owns(active):
                say(auth.other_session_text(active.owner))    # neither activated nor acked here
                continue
            try:
                auth.activate(active)
            except SignInUnreadable:
                raise
            except Exception as exc:
                # Ack only after the activation. A failed one is
                # process-wide, so the other attempts would fail the same
                # way: end the pass and let the nudge fire again.
                say(texts.activation_failed.format(detail=exc))
                return "retry_later", sentences
            cb.ack(h)
            say(texts.collect_already_connected, h)
            continue
        if kind == "unrecoverable":
            say(texts.result_lost)
            cb.ack(h)
            continue

        try:
            code, error = parse_callback_query(payload.get("query"))
        except MalformedCallback as exc:
            say(texts.callback_unusable.format(detail=exc))
            cb.ack(h)
            continue
        if error:
            say(texts.not_granted.format(error=error))
            cb.ack(h)
            continue

        # The staged slot can still hold a file here: a stage an erase hid,
        # or another session's. The stage written below replaces it.
        redirect_uri = cb.resolve().redirect_uri
        try:
            token = auth.exchange_code(code, redirect_uri)
        except ExchangeTerminal as exc:
            say(texts.exchange_terminal.format(detail=exc))
            cb.ack(h)
            continue                     # a dead code: the next attempt may still work
        except ExchangeConfigError as exc:
            # Not acked: the code is still good, and the ack would tear the
            # attempt down over a misconfiguration. Not continued either:
            # every other attempt would be refused the same way.
            say(texts.exchange_config.format(detail=exc))
            return "configuration_error", sentences
        except ExchangeRetryable as exc:
            say(texts.exchange_retry.format(detail=exc))
            return "retry_later", sentences

        scopes = tuple(str(token.get("scope") or "").split())
        store.stage(token["refresh_token"], h, minted_ts, scopes, auth.owner)
        staged = _reconcile(auth, cb, notify=False)
        if staged.message:
            say(staged.message, staged.flow if staged.outcome == "promoted" else None)
        if staged.outcome == "retain":
            return "retry_later", sentences
        # promoted: the new active record is what the next attempt is
        # measured against. settled: the stage was dropped; try the next.

    return status, sentences


def _done_text(texts, outcome) -> str:
    return {
        "expired": texts.done_expired,
        "expired_unread": texts.done_expired_unread,
        "publish_failed": texts.done_publish_failed,
        "evicted": texts.done_evicted,
        "collected": texts.done_collected,
    }.get(outcome, texts.done_other)


def _answer(auth, status: str, sentences: list[_Sentence]) -> dict:
    """Steps 4 and 5 of the pass: decide which sentences the answer carries,
    against the record stored now, and rewrite the notice file to match.

    A sentence that announces a completed sign-in goes in only if that
    sign-in is the stored one and this process is in service on it. A
    queued notice goes in only while it holds. Every other sentence reports
    something that has already happened and goes in.
    """
    store = auth.store
    final = store.load_active()

    def in_service_on(flow: str) -> bool:
        return (final is not None and final.flow == flow and auth.owner.same(final.owner)
                and auth.in_service and auth.active_refresh_token == final.refresh_token)

    messages: list[str] = []
    relayed: list[str] = []
    promoted = False
    for sentence in sentences:
        notice = sentence.notice
        if notice is not None and (notice["offered"] >= NOTICE_OFFER_LIMIT
                                   or not store.notice_holds(notice)):
            continue
        if sentence.connected_flow is not None and not in_service_on(sentence.connected_flow):
            continue
        if notice is not None:
            relayed.append(notice["key"])
        elif sentence.connected_flow is not None:
            promoted = True              # this pass connected the sign-in now in service
        if sentence.text not in messages:
            messages.append(sentence.text)

    if status == "ok" and not messages and not promoted:
        # A pass that did nothing must not read as a success: a stale or
        # replayed link produces exactly this.
        messages.append(auth.config.texts.empty_pass)

    # Last, with the answer complete: one offer counted for each queued
    # notice the answer carries, and every notice that no longer holds gone.
    store.record_notices_offered(auth.owner, relayed=relayed)
    return {"status": status, "messages": messages, "promoted": promoted}
