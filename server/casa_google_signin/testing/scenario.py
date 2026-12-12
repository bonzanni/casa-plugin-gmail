"""One long run through every path of the sign-in, for the tests that must
hold on all of them at once: no request to a revoke endpoint, every write
under the lock, every written file a complete record.

`every_sign_in_path(world)` drives the real code in a `SignInWorld` through
each way a sign-in can go: connected, replaced, refused for each reason,
kept, dropped, settled by a recovery, left to another session, removed after
a dead answer, checked before a call, taken over in place, probed, settled,
answered by the setup tool in each of its statuses, erased both ways. It
asserts only that each step went the way it is named, so a test that wraps
it knows the path really ran; what a test checks about the whole run (the
guard, a spy) is the test's own.
"""
from __future__ import annotations

import re
import urllib.parse

from .. import auth_flow, erasure, locks
from .. import service as service_module
from ..auth import AUTH_URI
from ..auth_flow import STAGE_VERIFY_LIMIT_S, start
from ..errors import NotConnected, RefreshTerminal
from ..service import Settle
from ..token_store import ACTIVE_NAME, EPOCH_NAME, STAGED_NAME
from .fake_casa import state_hash
from .fixtures import ProcessStopped, SignInWorld

__all__ = ["every_sign_in_path"]

JO = "jo@example.org"


def _fits(text: str, template: str) -> bool:
    """Whether `text` is `template` with its placeholders filled in."""
    parts = re.split(r"\{[a-z_]+\}", template)
    return re.fullmatch(".+".join(map(re.escape, parts)), text, re.S) is not None


def every_sign_in_path(world: SignInWorld) -> list[str]:
    """Run every path; returns the names of the steps, in order."""
    done: list[str] = []
    config = world.config
    texts = config.texts
    scopes = config.scopes
    operator = world.auth

    def step(name: str, went_as_named: bool = True) -> None:
        assert went_as_named, f"the step {name!r} did not go as it is named"
        done.append(name)

    def says(out: dict, template: str, *, status: str = "ok", promoted: bool = False) -> bool:
        """The collect answered `status` and `promoted`, with a sentence of
        `template` among what it said."""
        return (out["status"] == status and out["promoted"] is promoted
                and any(_fits(message, template) for message in out["messages"]))

    def stored() -> str | None:
        """The refresh token of the stored sign-in of the epoch in force."""
        active = world.store.load_active()
        return None if active is None else active.refresh_token

    def acked(flow: str) -> bool:
        return flow in world.casa.acked

    def staged() -> bool:
        return (world.dir / STAGED_NAME).exists()

    def refused(flow: str, template: str, *, exchanged: bool = True) -> bool:
        """The attempt `flow` was acked with a sentence of `template`, and the
        stored sign-in and the staged slot are as they were."""
        held, before = stored(), len(world.google.exchanges)
        out = world.collect()
        return (says(out, template) and acked(flow) and stored() == held and not staged()
                and (len(world.google.exchanges) > before) is exchanged)

    # A link, and a first sign-in through it.
    link = urllib.parse.urlsplit(start(world.auth, world.cb)["auth_url"])
    carried = urllib.parse.parse_qs(link.query).get("state", [""])
    waiting = world.casa.waiting()
    step("a link is made",
         link._replace(query="").geturl() == AUTH_URI
         and len(waiting) == 1 and [state_hash(state) for state in carried] == waiting)
    step("an unused link is left alone",
         world.collect() == {"status": "ok", "messages": [texts.empty_pass], "promoted": False}
         and world.casa.waiting() == waiting)
    step("a sign-in connects",
         world.connect("rt-first")["promoted"] and stored() == "rt-first" and world.auth.in_service)
    served = world.auth.google_grant()[0]
    refreshed = world.auth.google_grant(force_refresh=True)[0]
    step("a grant is served, then refreshed again",
         bool(served) and bool(refreshed) and refreshed != served
         and world.google.refreshes[-1] == ("rt-first", world.client))
    files, asked = world.files(), len(world.google.refreshes)
    with world.writes() as written:
        world.auth.probe_refresh("rt-first", scopes)
    step("a probe refreshes without writing",
         world.google.refreshes[asked:] == [("rt-first", world.client)]
         and written == [] and world.files() == files)

    # Sign-ins that are not connected, each for its own reason.
    flow = world.attempt("rt-other-account", account=JO)
    step("another account's sign-in is dropped", refused(flow, texts.wrong_account))
    flow = world.attempt("rt-partial", scopes=scopes[:-1])
    step("a sign-in without every permission is dropped", refused(flow, texts.missing_scopes_drop))
    flow = world.attempt("rt-no-scope", scopes=None)
    step("a sign-in for which Google named no scope is dropped",
         refused(flow, texts.missing_scopes_drop))
    flow = world.attempt("rt-nobody")
    world.google.withholds_account = True
    step("a sign-in with no verified address is dropped", refused(flow, texts.no_account))
    world.google.withholds_account = False
    flow = world.attempt(query=[["error", "access_denied"]])
    step("a denied sign-in is acked", refused(flow, texts.not_granted, exchanged=False))
    flow = world.attempt(query=[["code", "one"], ["code", "two"]])
    step("an unusable answer is acked", refused(flow, texts.callback_unusable, exchanged=False))
    flow = world.attempt(outcome="expired")
    step("an attempt Casa ended is acked", refused(flow, texts.done_expired, exchanged=False))
    flow = world.attempt("rt-no-mint-time", minted_ts=None)
    step("a link without a mint time is never staged", refused(flow, texts.no_mint_time, exchanged=False))
    flow = world.attempt("rt-too-old", minted_ts=1700000000.0)
    step("a link older than the sign-in is discarded", refused(flow, texts.superseded, exchanged=False))
    lost = world.attempt("rt-lost", claimed=True)
    (world.casa.spool / "results" / f".collect-{lost}-deadbeef").unlink()
    step("a result that was lost is acked", refused(lost, texts.result_lost, exchanged=False))

    # The exchange, failing each way, then working.
    spent = world.attempt("rt-spent")
    world.google.spend(f"code-{spent}")
    step("a dead code is acked", refused(spent, texts.exchange_terminal))
    kept = world.attempt("rt-second")
    world.google.exchange_down = True
    step("a busy token endpoint ends the pass",
         says(world.collect(), texts.exchange_retry, status="retry_later")
         and not acked(kept) and stored() == "rt-first")
    world.google.exchange_down = False
    world.casa.claim(kept)
    world.google.refused_clients.add(world.client)
    step("a refused client ends the pass",
         says(world.collect(), texts.exchange_config, status="configuration_error")
         and not acked(kept) and stored() == "rt-first")
    world.google.refused_clients.clear()
    step("a newer sign-in replaces the stored one",
         world.collect()["promoted"] and acked(kept) and stored() == "rt-second")

    # A stage Google cannot verify: kept, connected by a recovery, or dropped.
    world.attempt("rt-third")
    world.google.identity_down = True
    step("a stage Google cannot verify yet is kept",
         says(world.collect(), texts.stage_retry, status="retry_later")
         and staged() and stored() == "rt-second")
    world.google.identity_down = False
    step("a recovery connects the kept stage",
         world.recover() == "promoted" and stored() == "rt-third" and not staged())
    step("its notice is relayed",
         says(world.collect(), texts.connected) and stored() == "rt-third")
    world.stage("rt-unverifiable", age=STAGE_VERIFY_LIMIT_S + 60)
    world.google.unreachable("rt-unverifiable")
    step("a stage past the limit is dropped",
         says(world.collect(), texts.dropped) and not staged() and stored() == "rt-third")
    world.stage("rt-dead-stage")
    world.google.kill("rt-dead-stage")
    step("a recovery settles a dead stage",
         world.recover() == "settled" and not staged() and stored() == "rt-third")
    step("and the next collect says so", says(world.collect(), texts.terminal_drop))
    interrupted = world.stage("rt-interrupted", account=JO)
    stopped = False
    try:
        with world.stop_at(world.cb, "ack"):
            world.recover()
    except ProcessStopped:
        stopped = True
    # The stop came after the verdict was written on the stage and before
    # the ack: that is the decision the restarted process has to finish.
    decided = (stopped and staged() and not acked(interrupted)
               and (world.raw("staged")["verdict"] or {}).get("disposition") == "wrong_account")
    step("a decision interrupted by a stop is finished later",
         decided and says(world.collect(world.restart()), texts.wrong_account)
         and acked(interrupted) and not staged() and stored() == "rt-third")

    # A restart, and a sign-in whose activation fails.
    step("a restarted process brings the sign-in into service",
         world.recover() == "none" and world.auth.in_service
         and world.auth.active_refresh_token == "rt-third")

    def failing():
        raise RuntimeError("runtime not rebuilt")
    world.auth.on_activate = failing
    flow = world.attempt("rt-fourth")
    step("a failed activation is not connected",
         says(world.collect(), texts.activation_failed, status="retry_later")
         and not acked(flow) and world.auth.active_refresh_token != "rt-fourth")
    world.auth.on_activate = None
    step("and connects once the activation works",
         world.recover() == "none" and world.auth.in_service
         and world.auth.active_refresh_token == "rt-fourth")

    # A grant that lacks a permission, and a newer complete one adopted.
    incomplete = world.restart()
    incomplete.activate(world.active("rt-incomplete", scopes=scopes[:-1]))
    world.active("rt-complete")
    step("a newer complete sign-in is adopted",
         bool(incomplete.google_grant()[0]) and incomplete.active_refresh_token == "rt-complete")

    # Another session: its link, its stage, its sign-in, its notice.
    other = world.configure(JO, "client-other")
    their_stage = world.stage("rt-theirs-stage")
    their_link = world.attempt("rt-theirs-link")
    mine = world.configure(operator.subject_email, operator.client_id)
    step("another session's link and stage are left alone",
         says(world.collect(mine), texts.other_session_address)
         and not acked(their_link) and their_link in world.casa.waiting()
         and world.raw("staged")["flow"] == their_stage and stored() == "rt-complete")
    step("and its own session finishes them",
         world.recover(other) == "promoted" and world.collect(other)["promoted"]
         and world.raw("active")["refresh_token"] == "rt-theirs-link"
         and world.raw("active")["owner"]["client"] == "client-other" and acked(their_link))
    step("another session's sign-in is not brought into service",
         world.recover(mine) == "none" and not mine.in_service
         and world.raw("active")["refresh_token"] == "rt-theirs-link")

    # A sign-in Google no longer honours.
    world.google.kill("rt-theirs-link")
    gone = world.configure(JO, "client-other")
    step("a dead sign-in is removed by its own session",
         world.recover(gone) == "none" and world.store.load_active() is None
         and not (world.dir / ACTIVE_NAME).exists())
    try:
        gone.google_grant()
    except RefreshTerminal:
        served = False
    else:
        served = True
    step("and nothing is served without one", not served)

    # The check before every call, the probe and settle.
    mine = world.configure(operator.subject_email, operator.client_id)
    service = world.service(mine)

    def serves(session, token: str) -> bool:
        """The process of `session` is in service on the grant `token`."""
        return session.in_service and session.auth.active_refresh_token == token

    def left(session, since: int) -> bool:
        """The process of `session` was taken out of service by its
        `Service`, once, and no other was, since `world.leaves` held `since`
        entries."""
        return (not session.in_service and len(world.leaves) == since + 1
                and world.leaves[-1] is session.auth)

    def asked_since(count: int) -> list[str]:
        """The refresh tokens Google was asked to refresh since `count`."""
        return [token for token, _client in world.google.refreshes[count:]]

    step("a sign-in for the calls that follow",
         world.connect("rt-served")["promoted"] and stored() == "rt-served"
         and serves(service, "rt-served"))
    asked, leaves = len(world.google.refreshes), len(world.leaves)
    step("a call is served by the sign-in in service",
         service.check() is None and asked_since(asked) == []      # the check asks Google nothing
         and world.call(mine) == "rt-served" and len(world.leaves) == leaves)
    earlier = service.stored()
    asked, files = len(world.google.refreshes), world.files()
    with world.writes() as written:
        probed = service.probe(earlier)
    step("a probe asks Google once and decides nothing",
         probed is None and asked_since(asked) == ["rt-served"]
         and written == [] and world.files() == files and serves(service, "rt-served"))
    asked = len(world.google.refreshes)
    settled = service.settle(earlier, live=True)
    step("settle confirms the record it was given",
         settled.result is Settle.OK and settled.record == earlier
         and asked_since(asked) == [] and serves(service, "rt-served"))
    world.active("rt-replacement")
    step("a replacement by the same session is taken over in place",
         service.check() is None and serves(service, "rt-replacement")
         and world.call(mine) == "rt-replacement" and asked_since(asked) == ["rt-replacement"]
         and len(world.leaves) == leaves)
    settled = service.settle(earlier, live=True)
    step("settle says a record read earlier is no longer the stored one",
         settled.result is Settle.CHANGED and settled.record == service.stored()
         and settled.record.refresh_token == "rt-replacement"
         and serves(service, "rt-replacement"))
    world.active("rt-dead-replacement")
    world.google.kill("rt-dead-replacement")
    step("a dead replacement is removed and the process leaves service",
         service.check() == "none" and left(service, leaves) and stored() is None
         and not (world.dir / ACTIVE_NAME).exists())
    world.active("rt-settled")
    fresh = world.service(world.restart())
    asked = len(world.google.refreshes)
    settled = fresh.settle(fresh.stored(), live=True)
    step("settle brings a confirmed record into service",
         settled.result is Settle.OK and serves(fresh, "rt-settled")
         and asked_since(asked) == [] and stored() == "rt-settled")
    flow = world.attempt("rt-collected")
    step("a collect recovers first, then connects the newer sign-in",
         service.collect()["promoted"] and asked_since(asked) == ["rt-settled", "rt-collected"]
         and acked(flow) and stored() == "rt-collected" and serves(service, "rt-collected"))
    with locks.collect_lock(world.dir):
        world.store.remove_active()
    leaves = len(world.leaves)
    step("a process whose sign-in is gone leaves service",
         fresh.check() == "none" and left(fresh, leaves) and stored() is None)
    world.active("rt-theirs", owner=other.owner)
    theirs = service.stored()
    asked = len(world.google.refreshes)
    probed = service.probe(theirs)
    step("another session's sign-in is named, and not probed",
         probed == ("other_session", service.other_session(theirs))
         and _fits(probed[1], texts.other_session_address) and asked_since(asked) == [])
    settled = service.settle(theirs, live=True)
    step("nor brought into service by settle",
         settled.result is Settle.ERROR and _fits(settled.detail, texts.other_session_address)
         and not serves(service, "rt-theirs") and world.raw("active")["refresh_token"] == "rt-theirs")
    try:
        world.call(mine)
        said = None
    except NotConnected as exc:
        said = str(exc)
    step("and a call over it is refused",
         said is not None and _fits(said, texts.other_session_address)
         and left(service, leaves + 1)
         and asked_since(asked) == [])

    # The setup tool, in each of its answers. `service` is the operator's
    # session; what is stored meanwhile is stored by another process of it.
    def setup_says(status: str | None, template: str, *, link: str = "none", session=None) -> bool:
        """Setup answered `status` (None: no status at all) in a sentence of
        `template`. `link` "none": no link was made. "handed over": one was
        made at Casa and handed to it, the newest attempt waiting there, and
        the answer carries Casa's reference to it, never the URL. "refused":
        one was made, and Casa did not take it."""
        made, handed = len(world.casa.mints), len(world.casa.broker.deposits)
        out = (session or service).setup()
        made, handed = len(world.casa.mints) - made, len(world.casa.broker.deposits) - handed
        slot = service_module.AUTH_SLOT
        if link == "handed over":
            template = f"{template} {texts.link_instructions}" if template else texts.link_instructions
            _slot, url, _label, _caption = world.casa.broker.deposits[-1]
            state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("state", [""])
            went = ((made, handed) == (1, 1) and url.startswith(AUTH_URI + "?")
                    and [state_hash(one) for one in state] == world.casa.waiting()[:1]
                    and isinstance(out[slot], str) and out[slot] not in ("", url)
                    and out["redirect_uri"] == world.casa.redirect_uri)
        else:
            went = (made, handed) == (1 if link == "refused" else 0, 0) and out[slot] is None
        return (out.get("status") == status and ("status" in out) is (status is not None)
                and _fits(out["instructions"], template) and went)

    def unchanged_by(answered: bool, files: dict) -> bool:
        return answered and world.files() == files

    asked, files = len(world.google.refreshes), world.files()
    step("setup names another session's sign-in and hands over a link",
         unchanged_by(setup_says("reauthorization_needed", texts.other_session_address,
                                 link="handed over"), files)
         and asked_since(asked) == [])
    world.casa.broker.refuse = "slot_taken"
    step("a link Casa refuses is not handed over",
         unchanged_by(setup_says("link_not_handed_over",
                                 f"{texts.setup_link_not_handed_over} {texts.other_session_address}",
                                 link="refused"), files))
    world.casa.broker.refuse = None
    with locks.collect_lock(world.dir):
        world.store.remove_active()
    step("with nothing stored setup hands over a plain link",
         setup_says(None, "", link="handed over") and stored() is None
         and asked_since(asked) == [])
    world.casa.close_route()
    step("a closed callback route makes no link",
         setup_says("unavailable", texts.setup_callback_closed))
    world.casa.open_route()
    with locks.collect_lock(world.dir), world.patched(service_module, "RECOVERY_WAIT_S", 0.05):
        files = world.files()
        step("setup makes no link while the lock is held elsewhere",
             unchanged_by(setup_says("retry_later", texts.setup_check_busy), files))
    world.stage("rt-waiting")
    world.google.identity_down = True
    step("nor while a finished sign-in is waiting",
         setup_says("retry_later", texts.setup_waiting) and staged() and stored() is None
         and not service.in_service)
    world.google.identity_down = False
    step("setup's check connects the waiting sign-in and setup says so",
         setup_says("already_connected", texts.setup_already_connected)
         and stored() == "rt-waiting" and not staged() and world.call(mine) == "rt-waiting")
    world.google.unreachable("rt-waiting")
    files = world.files()
    step("a sign-in Google cannot be asked about gets no link",
         unchanged_by(setup_says("retry_later", texts.setup_retryable), files)
         and serves(service, "rt-waiting"))
    world.google.unreachable("rt-waiting", down=False)
    world.google.refused_clients.add(mine.client_id)
    step("a refused client is a configuration error",
         unchanged_by(setup_says("configuration_error", texts.setup_configuration), files)
         and serves(service, "rt-waiting"))
    world.google.refused_clients.clear()
    world.google.grants["rt-waiting"].scopes = scopes[:-1]
    # The stored record names every permission, so the sentence names none.
    step("a refresh refused for its scopes gets a link for a new consent",
         unchanged_by(setup_says("permissions_update_needed",
                                 texts.setup_scope_refused.replace("{named}", ""),
                                 link="handed over"), files)
         and serves(service, "rt-waiting"))
    world.active("rt-short", scopes=scopes[:-1])
    step("a working sign-in that lacks a permission gets one too",
         setup_says("permissions_update_needed", texts.setup_permissions, link="handed over")
         and stored() == "rt-short" and world.call(mine) == "rt-short")
    world.active("rt-unbuilt")
    mine.on_activate = failing
    files = world.files()
    step("a sign-in that cannot be brought into service is unavailable",
         unchanged_by(setup_says("unavailable", texts.setup_not_in_service), files)
         and not service.in_service)
    mine.on_activate = None
    step("and is connected once it can",
         setup_says("already_connected", texts.setup_already_connected)
         and serves(service, "rt-unbuilt"))
    world.google.kill("rt-unbuilt")
    with world.interleave("lock", lambda: world.active("rt-meanwhile")):
        step("a sign-in stored while setup decided on a link gets no link over it",
             setup_says("already_connected", texts.setup_already_connected)
             and stored() == "rt-meanwhile" and world.call(mine) == "rt-meanwhile")
    world.google.kill("rt-meanwhile")
    files, leaves = world.files(), len(world.leaves)
    step("a sign-in Google calls dead gets a link and is kept",
         unchanged_by(setup_says("reauthorization_needed", texts.setup_dead, link="handed over"),
                      files)
         and stored() == "rt-meanwhile" and len(world.leaves) == leaves)

    # The erases.
    mine = world.configure(operator.subject_email, operator.client_id)
    step("a sign-in to erase", world.connect("rt-last")["promoted"] and stored() == "rt-last")
    world.stage("rt-last-stage")
    start(world.auth, world.cb)
    (world.dir / "items.db").write_text("the plugin's own data")
    step("the data-only erase keeps the sign-in",
         world.erase(keep_sign_in=True)["erasure"] == "complete" and stored() == "rt-last"
         and staged() and not (world.dir / "items.db").exists())
    with locks.collect_lock(world.dir), world.patched(erasure, "ERASE_LOCK_WAIT_S", 0.05):
        files = world.files()
        step("an erase that finds the lock held changes nothing",
             world.erase() == {"erasure": "incomplete", "report": texts.erase_busy}
             and world.files() == files)
    remove = erasure._remove

    def refuse_the_sign_in(path):
        if path.name == ACTIVE_NAME:
            raise PermissionError(13, "Permission denied")
        remove(path)
    with world.patched(erasure, "_remove", refuse_the_sign_in):
        result = world.erase()
        step("an erase that cannot delete a file is incomplete",
             result["erasure"] == "incomplete" and ACTIVE_NAME in result["report"]
             and (world.dir / ACTIVE_NAME).exists())
    restarted = world.restart()
    step("nothing from before the erase is used",
         world.recover(restarted) == "none" and not restarted.in_service and stored() is None
         and says(world.collect(), texts.old_sign_in) and world.casa.waiting() == [])
    only_kept = {locks.LOCK_NAME, EPOCH_NAME}
    step("the full erase completes",
         world.erase()["erasure"] == "complete" and set(world.files()) == only_kept)
    step("a sign-in after the erase connects",
         world.connect("rt-after")["promoted"] and stored() == "rt-after")
    serving = world.service()
    start(serving.auth, world.cb)       # a link of this epoch, unused when the next erase comes
    old_links, epoch = world.casa.waiting(), world.store.epoch()
    eraser, leaves = world.restart(), len(world.leaves)
    step("and is erased again by another process",
         len(old_links) == 1 and world.erase(auth=eraser)["erasure"] == "complete"
         and set(world.files()) == only_kept and world.store.epoch() == epoch + 1
         and world.leaves[leaves:] == [eraser] and serves(serving, "rt-after"))
    step("the process that was serving it leaves at its next call",
         serving.check() == "none" and left(serving, leaves + 1)
         and world.casa.waiting() == old_links)
    step("the links from before the erases are discarded",
         says(serving.collect(), texts.old_sign_in) and acked(old_links[0])
         and world.casa.waiting() == [] and stored() is None)
    step("setup after the erases hands over a link of the new epoch",
         setup_says(None, "", link="handed over", session=serving)
         and world.casa.minted[-1]["epoch"] == world.store.epoch() == epoch + 1
         and stored() is None and not serving.in_service)
    assert auth_flow.collect_pass(world.auth, world.cb)["promoted"] is False
    return done
