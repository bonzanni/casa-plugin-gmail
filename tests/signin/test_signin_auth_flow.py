"""The order of a sign-in: a link, its result, the stage, the stored sign-in,
and what the collect answers.

Everything runs the real `GoogleAuth`, `TokenStore` and `CasaCallback` in the
`signin_world` fixture; only Google's account side and Casa's own half of the
spool are stood in for. A process stop is simulated by `world.stop_at`, which
raises at the named call; the test then goes on with a new session on the
same data directory, as a restarted process would.

What the rules here protect, and why a wrong one is silent:

- A record that is not this session's (a link, a stage, a stored sign-in, a
  notice) is left alone. Acting on one deletes or replaces another session's
  sign-in, and the call that did it still succeeds.
- Nothing made before an erase connects after it.
- A sign-in is never staged without the mint time of its link: the mint
  time is what orders two sign-ins, so without it an older link could
  replace a newer sign-in.
- A collect answer says "connected" only for the sign-in that is stored and
  in service when the pass ends.
"""
import dataclasses
import json
import time
import urllib.parse
from unittest.mock import MagicMock

import pytest

from casa_google_signin import auth as auth_module
from casa_google_signin import auth_flow, records
from casa_google_signin.auth_flow import (STAGE_VERIFY_LIMIT_S, collect_pass, parse_callback_query,
                                          reconcile_stage, recover, start)
from casa_google_signin.errors import (CallbackUnavailable, ExchangeConfigError,
                                       MalformedCallback, SignInUnreadable)
from casa_google_signin.locks import collect_lock, held
from casa_google_signin.records import Owner
from casa_google_signin.testing.example import EXAMPLE_CONFIG
from casa_google_signin.testing.fake_casa import state_hash
from casa_google_signin.testing.fixtures import ProcessStopped
from casa_google_signin.token_store import (ACTIVE_NAME, EPOCH_NAME, NOTICE_NAME, NOTICE_OFFER_LIMIT,
                                            STAGED_NAME)

OP = "operator@example.com"
JO = "jo@example.org"
CLIENT = "client-example"
SCOPES = EXAMPLE_CONFIG.scopes
T = EXAMPLE_CONFIG.texts
CONNECTED = T.connected.format(account=OP)


def codes(world) -> list[str]:
    """The codes Google's token endpoint was asked to exchange, in order."""
    return [code for code, _client in world.google.exchanges]


def refreshed(world) -> list[str]:
    """The refresh tokens Google was asked to refresh, in order."""
    return [token for token, _client in world.google.refreshes]


def reconcile(world, auth=None, notify=False):
    """`reconcile_stage` as its callers run it: under the sign-in lock."""
    with collect_lock(world.dir):
        return reconcile_stage(auth or world.auth, world.cb, notify)


def returned_state(out: dict) -> str:
    """The OAuth state the link `start` returned carries, as the browser
    sends it to Google."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(out["auth_url"]).query, strict_parsing=True)
    state, = query["state"]
    return state


def notices(world) -> list[dict]:
    return world.raw("notices")["notices"] if NOTICE_NAME in world.files() else []


# ── Casa's relayed query ─────────────────────────────────────────────────────

def test_parse_returns_the_code():
    assert parse_callback_query([["code", "c1"], ["scope", "openid"]]) == ("c1", None)


def test_parse_returns_the_error():
    assert parse_callback_query([["error", "access_denied"]]) == (None, "access_denied")


@pytest.mark.parametrize("pairs", [
    [["code", "c1"], ["code", "c2"]],
    [["error", "e1"], ["error", "e2"]],
    [["code", "c1"], ["error", "access_denied"]],
    [["scope", "openid"]],
    [],
    [["code", ""]], [["error", ""]], [["code", None]], [["code", 5]], [["error", ["x"]]],
    "code=c1", None, {"code": "c1"},
], ids=["two-codes", "two-errors", "code-and-error", "neither", "empty", "empty-code", "empty-error",
        "null-code", "code-not-text", "error-not-text", "a-string", "nothing", "a-mapping"])
def test_parse_refuses_what_is_not_one_code_or_one_error(pairs):
    with pytest.raises(MalformedCallback):
        parse_callback_query(pairs)


def test_parse_skips_entries_that_are_not_pairs():
    assert parse_callback_query([["code", "c1"], ["stray"], "x", ["a", "b", "c"]]) == ("c1", None)


# ── Starting a sign-in ───────────────────────────────────────────────────────

def test_start_mints_a_state_at_casa_and_returns_the_link(signin_world):
    world = signin_world
    out = start(world.auth, world.cb)
    (state, meta), = world.casa.mints
    assert len(state) >= 32 and returned_state(out) == state
    assert out["auth_url"].startswith("https://accounts.google.com/o/oauth2/auth?")
    assert out["redirect_uri"] == world.casa.redirect_uri          # read from Casa, never derived
    assert out["instructions"] == T.link_instructions
    assert set(out) == {"auth_url", "redirect_uri", "instructions"}
    assert meta == {"kind": "example-oauth", "v": 2, "epoch": 0,
                    "owner": {"address": OP, "client": CLIENT}}


def test_the_link_carries_no_secret(signin_world):
    """The meta is kept at Casa as long as the attempt is."""
    world = signin_world
    world.active("rt-1")
    start(world.auth, world.cb)
    kept = json.dumps(world.casa.minted)
    assert "rt-1" not in kept and world.SECRET not in kept


def test_start_stamps_the_epoch_in_force_and_takes_no_lock(signin_world):
    world = signin_world
    with collect_lock(world.dir) as taken:
        world.store.bump_epoch()
        out = start(world.auth, world.cb)                # works while the lock is held
    assert taken and "auth_url" in out
    assert world.casa.minted[0]["epoch"] == 1


def test_start_makes_a_fresh_state_each_time(signin_world):
    world = signin_world
    start(world.auth, world.cb)
    start(world.auth, world.cb)
    first, second = (state for state, _meta in world.casa.mints)
    assert first != second


def test_the_instructions_warn_against_the_chat_apps_browser(signin_world):
    """Google refuses the sign-in inside an embedded browser, and then no
    callback ever arrives: the warning travels with the link."""
    text = start(signin_world.auth, signin_world.cb)["instructions"]
    assert "Telegram" in text and "real browser" in text and ("copy" in text or "Open in" in text)


def test_start_mints_nothing_when_the_callback_route_is_closed(signin_world):
    world = signin_world
    world.casa.close_route()
    with pytest.raises(CallbackUnavailable):
        start(world.auth, world.cb)
    assert world.casa.mints == []


def test_start_mints_nothing_when_the_epoch_cannot_be_read(signin_world):
    world = signin_world
    with collect_lock(world.dir):
        world.store.bump_epoch()
    with world.unreadable("epoch"), pytest.raises(SignInUnreadable):
        start(world.auth, world.cb)
    assert world.casa.mints == []


def test_a_started_link_that_is_used_connects(signin_world):
    """The whole path on the real pieces: a link made by `start`, the
    browser coming back, the collect."""
    world = signin_world
    out = start(world.auth, world.cb)
    (state, _meta), = world.casa.mints
    assert returned_state(out) == state
    # The browser comes back with the state the link carries: its hash is
    # the name Casa files the result under.
    flow = state_hash(returned_state(out))
    assert world.casa.waiting() == [flow]
    world.google.code("code-1", "rt-1", OP, SCOPES)
    world.casa.redirect(flow, [["code", "code-1"], ["scope", " ".join(SCOPES)]])
    out = world.collect()
    assert out == {"status": "ok", "messages": [CONNECTED], "promoted": True}
    stored = world.store.load_active()
    assert stored.refresh_token == "rt-1" and stored.flow == flow
    assert stored.generation == world.casa.record(flow)["minted_ts"]
    assert world.casa.acked == [flow] and world.casa.waiting() == []


# ── The stage ────────────────────────────────────────────────────────────────

def test_no_stage_is_nothing_to_do(signin_world):
    assert reconcile(signin_world) == ("none", "")
    assert signin_world.casa.acked == [] and signin_world.google.refreshes == []


def test_a_verified_stage_is_promoted(signin_world):
    world = signin_world
    flow = world.stage("rt-new")
    assert reconcile(world) == ("promoted", CONNECTED)
    stored = world.store.load_active()
    assert stored.refresh_token == "rt-new" and stored.account == OP and stored.flow == flow
    assert STAGED_NAME not in world.files() and world.casa.acked == [flow]
    assert world.auth.in_service and world.auth.active_refresh_token == "rt-new"


def test_the_sign_in_is_stored_before_its_flow_is_acked(signin_world, monkeypatch):
    """Casa's ack tears the attempt down: acked first, a stop would lose the
    grant for good."""
    world = signin_world
    world.stage("rt-new")
    seen = {}
    real = world.cb.ack
    monkeypatch.setattr(world.cb, "ack", lambda h: (seen.update(world.files()), real(h))[1])
    reconcile(world)
    assert json.loads(seen[ACTIVE_NAME])["refresh_token"] == "rt-new"


@pytest.mark.parametrize("failure", ["refresh", "identity"])
def test_a_stage_google_cannot_verify_yet_is_kept(signin_world, failure):
    """Never destroy a grant on ambiguity: a retryable refresh failure and an
    identity request that failed both keep the stage and ack nothing."""
    world = signin_world
    world.stage("rt-new")
    if failure == "refresh":
        world.google.unreachable("rt-new")
    else:
        world.google.identity_down = True
    before = world.files()
    assert reconcile(world) == ("retain", T.stage_retry)
    assert world.files() == before and world.casa.acked == []


def test_a_failed_activation_leaves_the_flow_unacked(signin_world):
    """The sign-in is promoted on disk, so the next pass can bring it into
    service; the ack waits for that."""
    world = signin_world
    world.stage("rt-new")

    def hook():
        raise RuntimeError("runtime not rebuilt")
    world.auth.on_activate = hook
    outcome, message = reconcile(world)
    assert outcome == "retain" and message == T.activation_failed.format(detail="the on_activate hook raised RuntimeError")
    assert world.casa.acked == [] and not world.auth.in_service
    assert world.store.load_active().refresh_token == "rt-new"


def test_a_dead_stage_is_settled_and_acked_before_it_is_discarded(signin_world, monkeypatch):
    """Left in place it would end every later pass here. The ack comes
    first, so a successor never finds a collected result with no decision."""
    world = signin_world
    flow = world.stage("rt-dead")
    world.google.kill("rt-dead")
    seen = {}
    real = world.cb.ack
    monkeypatch.setattr(world.cb, "ack", lambda h: (seen.update(world.files()), real(h))[1])
    outcome, message = reconcile(world)
    assert outcome == "settled" and message.startswith("The pending Example authorization is no longer valid")
    assert message.endswith(" Run setup_example to check the connection: it says whether another "
                            "sign-in is needed.")
    assert STAGED_NAME in seen and STAGED_NAME not in world.files() and world.casa.acked == [flow]
    assert "rt-dead" not in world.held()


def test_another_accounts_grant_is_never_promoted_and_the_stored_sign_in_stays(signin_world):
    world = signin_world
    world.active("rt-old")
    before = world.files()[ACTIVE_NAME]
    flow = world.stage("rt-jo", account=JO)
    outcome, message = reconcile(world)
    assert outcome == "settled" and message == T.wrong_account.format(account=JO, configured=OP)
    assert world.files()[ACTIVE_NAME] == before and STAGED_NAME not in world.files()
    assert not world.auth.in_service                  # nothing was activated either
    assert "rt-jo" not in world.held() and world.google.works("rt-jo")     # deleted here, still valid at Google
    assert world.casa.acked == [flow]


def test_a_stage_left_over_from_a_promotion_is_discarded_without_asking_google(signin_world):
    """Stopped between writing the active record and removing the stage."""
    world = signin_world
    flow = world.stage("rt-new")
    with world.stop_at(world.store, "discard_staged"), pytest.raises(ProcessStopped):
        reconcile(world)
    assert STAGED_NAME in world.files() and world.raw("active")["flow"] == flow
    again = world.restart()
    asked = len(world.google.refreshes)
    assert reconcile(world, again) == ("none", "")
    assert STAGED_NAME not in world.files() and len(world.google.refreshes) == asked


@pytest.mark.parametrize("other", [Owner(JO, CLIENT), Owner(OP, "client-new")], ids=["address", "client"])
def test_another_sessions_stage_is_left_alone(signin_world, other):
    """Not verified, not acked, not dropped, however old it is, and it does
    not end this session's pass."""
    world = signin_world
    theirs = world.configure(other.address, other.client)
    flow = world.stage("rt-theirs", age=STAGE_VERIFY_LIMIT_S + 60)
    mine = world.configure(OP)
    before = world.files()
    outcome, message = reconcile(world, mine)
    assert outcome == "none" and message == mine.other_session_text(other)
    assert world.files() == before and world.google.refreshes == [] and world.casa.acked == []
    assert world.collect(mine)["status"] == "ok" and world.files()[STAGED_NAME] == before[STAGED_NAME]
    assert world.recover(theirs) == "promoted" and theirs.active_refresh_token == "rt-theirs"
    assert world.casa.acked == [flow]


@pytest.mark.parametrize("case", ["missing_scopes", "terminal", "no_account", "wrong_account"])
def test_a_stage_that_is_not_connected_is_deleted_as_its_verdict_says(signin_world, case):
    world = signin_world
    flow = world.stage("rt-staged", scopes=SCOPES[:-1] if case == "missing_scopes" else SCOPES,
                       account=JO if case == "wrong_account" else OP)
    if case == "terminal":
        world.google.kill("rt-staged")
    world.google.withholds_account = case == "no_account"
    out = world.collect()
    assert out["promoted"] is False and out["status"] == "ok"
    assert STAGED_NAME not in world.files() and ACTIVE_NAME not in world.files()
    assert "rt-staged" not in world.held() and world.casa.acked == [flow]
    expected = {"missing_scopes": T.missing_scopes_drop.format(names="example"),
                "no_account": T.no_account,
                "wrong_account": T.wrong_account.format(account=JO, configured=OP)}
    if case in expected:
        assert out["messages"] == [expected[case]]
    else:
        assert len(out["messages"]) == 1 and "no longer valid" in out["messages"][0]


def test_a_grant_that_lacks_a_permission_is_dropped_without_a_refresh(signin_world):
    world = signin_world
    world.stage("rt-staged", scopes=SCOPES[:1])
    outcome, message = reconcile(world)
    assert outcome == "settled" and "(missing: userinfo.email, example)" in message
    assert world.google.refreshes == []


def test_a_verdict_is_recorded_before_anything_is_done_about_it(signin_world, monkeypatch):
    """Verdict, notice, ack, discard. A stop anywhere after the first leaves
    the decision on the stage for the next pass."""
    world = signin_world
    world.stage("rt-staged")
    world.google.withholds_account = True
    events = []
    for target, name in [(world.store, "record_verdict"), (world.store, "queue_notice"),
                         (world.cb, "ack"), (world.store, "discard_staged")]:
        real = getattr(target, name)
        monkeypatch.setattr(target, name, lambda *a, _real=real, _name=name, **k: (
            events.append((_name, world.raw("staged")["verdict"] is not None)), _real(*a, **k))[1])
    assert world.recover() == "settled"
    assert events == [("record_verdict", False), ("queue_notice", True), ("ack", True),
                      ("discard_staged", True)]


@pytest.mark.parametrize("stop", ["queue_notice", "ack", "discard_staged"])
def test_a_decision_interrupted_by_a_stop_is_finished_without_asking_google_again(signin_world, monkeypatch,
                                                                                   stop):
    """The recovery decided "no account" and stopped part-way. Google would
    now name the configured account: the next pass must not ask, and must
    finish the decision already written."""
    world = signin_world
    flow = world.stage("rt-staged")
    world.google.withholds_account = True
    target = world.cb if stop == "ack" else world.store
    with world.stop_at(target, stop), pytest.raises(ProcessStopped):
        world.recover()
    verdict = world.raw("staged")["verdict"]
    assert verdict == {"disposition": "no_account", "message": T.no_account, "account": None}

    world.google.withholds_account = False
    again = world.restart()
    monkeypatch.setattr(again.store, "record_verdict", _no_second_verdict)
    asked = len(world.google.refreshes)
    out = world.collect(again)
    assert len(world.google.refreshes) == asked and world.google.identity_calls == ["rt-staged"]
    assert out["messages"] == [T.no_account] and out["promoted"] is False
    assert STAGED_NAME not in world.files() and ACTIVE_NAME not in world.files()
    assert "rt-staged" not in world.held() and world.casa.acked[-1] == flow


def _no_second_verdict(*_args, **_kwargs):
    pytest.fail("a verdict already recorded on the stage was written again")


def test_a_recorded_verdict_is_finished_and_the_sign_in_waiting_behind_it_connects(signin_world,
                                                                                  monkeypatch):
    """Stopped right after the verdict was written: the next session of the
    same owner acks the refused flow without writing the verdict again, then
    stores the sign-in that was waiting."""
    world = signin_world
    refused = world.stage("rt-other", account=JO)
    with world.stop_at(world.store, "record_verdict", after=True), pytest.raises(ProcessStopped):
        world.recover()
    assert world.raw("staged")["verdict"]["disposition"] == "wrong_account"
    waiting = world.attempt("rt-valid")
    again = world.restart()
    monkeypatch.setattr(again.store, "record_verdict", _no_second_verdict)
    out = world.collect(again)
    assert out == {"status": "ok", "promoted": True, "messages": [
        T.wrong_account.format(account=JO, configured=OP), CONNECTED]}
    assert world.casa.acked == [refused, waiting]
    assert world.store.load_active().flow == waiting and again.active_refresh_token == "rt-valid"
    assert STAGED_NAME not in world.files()


def test_a_wrong_account_verdict_names_the_account(signin_world):
    world = signin_world
    world.stage("rt-staged", account=JO)
    with world.stop_at(world.cb, "ack"), pytest.raises(ProcessStopped):
        world.recover()
    assert world.raw("staged")["verdict"] == {
        "disposition": "wrong_account", "account": JO,
        "message": T.wrong_account.format(account=JO, configured=OP)}


@pytest.mark.parametrize("age", [STAGE_VERIFY_LIMIT_S - 1, STAGE_VERIFY_LIMIT_S, STAGE_VERIFY_LIMIT_S + 1])
def test_a_stage_google_cannot_verify_is_dropped_after_the_limit(signin_world, monkeypatch, age):
    world = signin_world
    monkeypatch.setattr(time, "time", lambda: 1_800_000_500.0)           # the clock stands still
    flow = world.stage("rt-staged", age=age)
    world.google.unreachable("rt-staged")
    later = world.attempt("rt-B")
    out = world.collect()
    if age <= STAGE_VERIFY_LIMIT_S:
        assert out == {"status": "retry_later", "messages": [T.stage_retry], "promoted": False}
        assert codes(world) == [] and world.casa.acked == []
        assert world.store.load_staged().refresh_token == "rt-staged"
    else:                                    # dropped, and the later result goes ahead
        assert out["messages"] == [T.dropped, CONNECTED] and out["promoted"]
        assert "rt-staged" not in world.held() and world.casa.acked == [flow, later]
        assert codes(world) == [f"code-{later}"] and world.store.load_active().refresh_token == "rt-B"


def test_a_grant_without_a_verified_address_is_dropped_at_once(signin_world):
    """Not kept for the five minutes: nothing can ever show whose it is."""
    world = signin_world
    flow = world.stage("rt-staged", age=0)
    world.google.withholds_account = True
    assert reconcile(world) == ("settled", T.no_account)
    assert STAGED_NAME not in world.files() and world.casa.acked == [flow]


def test_a_stage_that_changed_under_the_pass_is_kept(signin_world, monkeypatch):
    world = signin_world
    world.stage("rt-staged")
    real = world.auth.refresh_and_verify

    def verify_while_the_slot_is_replaced(token):
        account = real(token)
        world.store.stage("rt-other", "ee" * 32, 1800009999.0, SCOPES, world.auth.owner)
        return account
    monkeypatch.setattr(world.auth, "refresh_and_verify", verify_while_the_slot_is_replaced)
    outcome, message = reconcile(world)
    assert outcome == "retain" and message.startswith("Pending authorization changed under us")
    assert ACTIVE_NAME not in world.files() and world.casa.acked == []


# ── Recovery ─────────────────────────────────────────────────────────────────

def test_recovery_does_nothing_while_the_lock_is_held_elsewhere(signin_world):
    world = signin_world
    world.active("rt-1")
    world.stage("rt-S")
    with collect_lock(world.dir):
        assert world.recover() == "busy"
    assert world.google.refreshes == [] and not world.auth.in_service


def test_recovery_waits_for_the_lock_when_asked_to(signin_world):
    import threading
    world = signin_world
    world.active("rt-1")
    taken = threading.Event()

    def hold():
        with collect_lock(world.dir):
            taken.set()
            time.sleep(0.3)
    worker = threading.Thread(target=hold)
    worker.start()
    taken.wait()
    assert world.recover(wait=5.0) == "none" and world.auth.in_service
    worker.join()


def test_recovery_brings_the_stored_sign_in_into_service_before_it_finishes_a_stage(signin_world):
    """A failure to verify a stage must never leave the process out of
    service while a good sign-in is stored."""
    world = signin_world
    world.active("rt-A")
    world.stage("rt-S")
    world.google.unreachable("rt-S")
    assert world.recover() == "retain"
    assert refreshed(world) == ["rt-A", "rt-S"]
    assert world.auth.in_service and world.auth.active_refresh_token == "rt-A"


def test_recovery_holds_the_lock_from_the_stored_sign_in_to_the_end_of_the_stage(signin_world):
    world = signin_world
    seen = []

    def identity(credentials):
        seen.append(held(world.dir))
        seen.append(recover(world.auth, world.cb))            # a second recovery meanwhile
        return world.google.identity(credentials)
    world.config = dataclasses.replace(EXAMPLE_CONFIG, identity=identity)
    world.configure(OP)
    world.stage("rt-S")
    assert world.recover() == "promoted" and seen == [True, "busy"]
    assert not held(world.dir)


def test_recovery_does_not_read_the_configuration_again(signin_world, monkeypatch):
    """A session keeps the address and client it was started with, whatever
    the environment says later: it is read once, at start-up."""
    world = signin_world
    world.active("rt-1")
    session = world.auth
    monkeypatch.setenv("EXAMPLE_USER_EMAIL", JO)
    monkeypatch.setenv("EXAMPLE_CLIENT_ID", "client-new")
    assert world.recover(session) == "none"
    assert session.owner == Owner(OP, CLIENT) and session.active_refresh_token == "rt-1"


def test_a_failure_while_finishing_a_stage_is_reported_as_an_error_and_logged(signin_world, monkeypatch, capsys):
    world = signin_world
    world.stage("rt-S")
    world.google.kill("rt-S")
    monkeypatch.setattr(world.cb, "ack", MagicMock(side_effect=RuntimeError("casa unreachable")))
    assert world.recover() == "error"
    assert "Example plugin: sign-in recovery failed (casa unreachable)." in capsys.readouterr().err
    assert STAGED_NAME in world.files()                  # a failed ack keeps the stage


def test_recovery_does_not_swallow_a_process_exit(signin_world, monkeypatch):
    world = signin_world
    monkeypatch.setattr(world.auth, "load_active", MagicMock(side_effect=SystemExit(1)))
    with pytest.raises(SystemExit):
        world.recover()


@pytest.mark.parametrize("slot", ["active", "staged", "epoch", "epoch_negative", "notices"])
@pytest.mark.parametrize("step", ["recover", "collect"])
def test_an_unreadable_file_stops_every_writer(signin_world, slot, step):
    """A file that is there and cannot be read is never treated as absent:
    the step stops, nothing is written, Google is not asked, nothing is
    acked."""
    world = signin_world
    with collect_lock(world.dir):
        world.store.bump_epoch()
    world.active("rt-A")
    world.stage("rt-S", account=JO)                      # its finishing would queue a notice
    with collect_lock(world.dir):
        world.store.queue_notice(records.notice_key("ab" * 32, "no_account"), T.no_account,
                                 world.auth.owner)
    world.attempt("rt-B")
    if slot == "epoch_negative":
        (world.dir / EPOCH_NAME).write_text("-1")
    before = world.files()
    run = world.recover if step == "recover" else world.collect
    if slot == "epoch_negative":
        with pytest.raises(SignInUnreadable) as caught:
            run()
    else:
        with world.unreadable(slot), pytest.raises(SignInUnreadable) as caught:
            run()
    assert str(caught.value) == T.read_fault
    assert world.casa.acked == [] and codes(world) == []
    after = world.files()
    if (slot, step) == ("notices", "recover"):
        # The recovery decided about the stage before it reached the notice
        # file: the decision is on the stage, and nothing went further.
        assert world.raw("staged")["verdict"]["disposition"] == "wrong_account"
        del after[STAGED_NAME], before[STAGED_NAME]
    assert after == before
    if slot in ("active", "epoch", "epoch_negative"):
        assert world.google.refreshes == []


# What a recovery settles has nobody listening: Casa's page in the browser is
# the same for success, denial and a replayed link, and the ack tears the
# attempt down. The next collect must still say what happened.

def test_a_sign_in_connected_by_a_recovery_is_reported_by_the_next_collect(signin_world):
    world = signin_world
    flow = world.stage("rt-new")
    assert world.recover() == "promoted"
    assert notices(world) == [{"key": f"{flow}:connected", "message": CONNECTED, "offered": 0,
                               "epoch": 0, "owner": {"address": OP, "client": CLIENT}}]
    out = world.collect()
    assert out == {"status": "ok", "messages": [CONNECTED], "promoted": False}
    assert notices(world)[0]["offered"] == 1


def test_a_wrong_account_found_by_a_recovery_is_reported_by_the_next_collect(signin_world):
    world = signin_world
    world.stage("rt-new", account=JO)
    assert world.recover() == "settled"
    assert world.collect()["messages"] == [T.wrong_account.format(account=JO, configured=OP)]


def test_a_dead_stage_found_by_a_recovery_is_reported_by_the_next_collect(signin_world):
    world = signin_world
    world.stage("rt-new")
    world.google.kill("rt-new")
    assert world.recover() == "settled"
    message, = world.collect()["messages"]
    assert "no longer valid" in message


def test_a_missing_permission_found_by_a_recovery_is_reported_by_the_next_collect(signin_world):
    world = signin_world
    world.stage("rt-new", scopes=SCOPES[:-1])
    assert world.recover() == "settled"
    assert world.collect()["messages"] == [T.missing_scopes_drop.format(names="example")]


def test_the_notice_is_written_before_the_ack(signin_world, monkeypatch):
    world = signin_world
    world.stage("rt-new")
    world.google.kill("rt-new")
    seen = []
    real = world.cb.ack
    monkeypatch.setattr(world.cb, "ack", lambda h: (seen.append(notices(world)), real(h))[1])
    world.recover()
    assert len(seen) == 1 and len(seen[0]) == 1 and "no longer valid" in seen[0][0]["message"]


def test_a_failed_ack_does_not_queue_the_notice_twice(signin_world, monkeypatch):
    world = signin_world
    world.stage("rt-new")
    world.google.kill("rt-new")
    with monkeypatch.context() as patch:
        patch.setattr(world.cb, "ack", MagicMock(side_effect=RuntimeError("casa unreachable")))
        assert world.recover() == "error"
    assert world.recover() == "settled"
    assert len(notices(world)) == 1 and len(world.collect()["messages"]) == 1


def _wrong_account_notice(world) -> str:
    world.stage("rt-new", account=JO)
    assert world.recover() == "settled"
    return T.wrong_account.format(account=JO, configured=OP)


def test_a_notice_survives_a_pass_that_fails_after_reading_it(signin_world, monkeypatch):
    world = signin_world
    notice = _wrong_account_notice(world)
    with monkeypatch.context() as patch:
        patch.setattr(world.cb, "attempts", MagicMock(side_effect=RuntimeError("index unreadable")))
        for _ in range(3):
            with pytest.raises(RuntimeError):
                world.collect()
    assert notices(world)[0]["offered"] == 0             # a failed pass used up no offer
    assert world.collect()["messages"] == [notice]


def test_a_notice_is_offered_a_limited_number_of_times_across_restarts(signin_world):
    """Returning a sentence is no proof that anybody read it, so it is
    offered again; the count is on disk, so a restart neither resets it nor
    exempts anything."""
    world = signin_world
    notice = _wrong_account_notice(world)
    offers = sum(notice in world.collect(world.restart())["messages"]
                 for _ in range(NOTICE_OFFER_LIMIT + 4))
    assert offers == NOTICE_OFFER_LIMIT and NOTICE_NAME not in world.files()
    assert world.collect()["messages"] == [T.empty_pass]


def test_a_sentence_a_collect_relays_itself_is_not_queued_as_well(signin_world):
    world = signin_world
    out = world.connect("rt-1")
    assert out["messages"] == [CONNECTED] and NOTICE_NAME not in world.files()
    assert world.collect()["messages"] == [T.empty_pass]


@pytest.mark.parametrize("settled", ["connected", "dropped"])
def test_a_notice_reaches_only_the_session_it_is_for(signin_world, settled):
    """The new client's session settled its stage in a recovery. A session
    still on the old client neither receives the sentence nor uses up its
    offers, and its passes leave the notice as it is."""
    world = signin_world
    old = world.auth
    new = world.configure(OP, client="client-new")
    world.stage("rt-N")
    world.google.withholds_account = settled == "dropped"
    world.recover(new)
    notice = CONNECTED if settled == "connected" else T.no_account
    before = world.files()[NOTICE_NAME]
    for _ in range(NOTICE_OFFER_LIMIT + 1):
        assert notice not in world.collect(old)["messages"]
    assert world.files()[NOTICE_NAME] == before
    assert notice in world.collect(new)["messages"]


# ── The collect pass: the lock and the stage ─────────────────────────────────

def test_a_collect_does_nothing_while_the_lock_is_held_elsewhere(signin_world, monkeypatch):
    world = signin_world
    world.attempt("rt-1")
    _wrong_account_notice_free = MagicMock(side_effect=AssertionError("nothing may be read"))
    monkeypatch.setattr(world.cb, "attempts", _wrong_account_notice_free)
    monkeypatch.setattr(world.store, "peek_notices", _wrong_account_notice_free)
    with collect_lock(world.dir):
        assert world.collect() == {"status": "busy", "messages": [], "promoted": False}


def test_the_whole_pass_runs_under_the_lock(signin_world, monkeypatch):
    world = signin_world
    world.attempt("rt-1")
    with world.writes() as seen:
        world.collect()
    assert seen and all(write.held for write in seen)
    assert not held(world.dir)


def test_a_kept_stage_ends_the_pass_before_any_attempt(signin_world):
    """No link is exchanged while a stage is undecided: the exchange would
    overwrite it."""
    world = signin_world
    world.stage("rt-S")
    world.google.unreachable("rt-S")
    world.attempt("rt-B")
    out = world.collect()
    assert out == {"status": "retry_later", "messages": [T.stage_retry], "promoted": False}
    assert codes(world) == [] and world.casa.collected == [] and world.casa.acked == []


def test_a_settled_dead_stage_lets_a_later_sign_in_succeed(signin_world):
    world = signin_world
    world.stage("rt-dead")
    world.google.kill("rt-dead")
    world.attempt("rt-new")
    out = world.collect()
    assert out["promoted"] and world.store.load_active().refresh_token == "rt-new"
    assert len(out["messages"]) == 2 and out["messages"][1] == CONNECTED


def test_an_empty_pass_says_plainly_that_nothing_was_waiting(signin_world):
    """`ok` with no sentence would read as a success, and a stale or
    replayed link produces exactly that."""
    out = signin_world.collect()
    assert out == {"status": "ok", "messages": [T.empty_pass], "promoted": False}
    assert "does NOT confirm" in out["messages"][0]


# ── The collect pass: each attempt, in the order the branches are tried ──────

NOT_A_SIGN_IN_LINK = [
    None, {}, "example-oauth", {"kind": "example-oauth", "v": 1, "epoch": 0,
                                 "owner": {"address": OP, "client": CLIENT}},
    {"kind": "example-oauth", "v": 2, "epoch": 0},
    {"kind": "example-oauth", "v": 2, "owner": {"address": OP, "client": CLIENT}},
    {"kind": "example-oauth", "v": 2, "epoch": 0, "owner": {"address": OP}},
    {"kind": "example-oauth", "v": 2, "epoch": -1, "owner": {"address": OP, "client": CLIENT}},
    {"kind": "other-oauth", "v": 2, "epoch": 0, "owner": {"address": OP, "client": CLIENT}},
    {"v": 2, "epoch": 0, "owner": {"address": OP, "client": CLIENT}},
]


@pytest.mark.parametrize("meta", NOT_A_SIGN_IN_LINK, ids=[
    "no-meta", "empty", "not-an-object", "an-older-version", "no-owner", "no-epoch", "owner-without-client",
    "negative-epoch", "another-plugins-kind", "no-kind"])
@pytest.mark.parametrize("state", ["result_ready", "awaiting_redirect", "done"])
def test_a_link_that_is_not_a_sign_in_link_of_this_plugin_is_skipped(signin_world, meta, state):
    """Not collected, not exchanged, not acked: whatever it is, it is not
    this plugin's to settle."""
    world = signin_world
    flow = world.attempt("rt-1", meta=meta, awaiting=state == "awaiting_redirect",
                         outcome="expired" if state == "done" else None)
    out = world.collect()
    assert out == {"status": "ok", "messages": [T.empty_pass], "promoted": False}
    assert world.casa.collected == [] and codes(world) == [] and world.casa.acked == []
    assert world.casa.waiting() == [flow] and set(world.files()) == {"collect.lock"}


@pytest.mark.parametrize("other", [Owner(JO, CLIENT), Owner(OP, "client-new")], ids=["address", "client"])
def test_another_sessions_link_is_left_alone(signin_world, other):
    """Neither collected, exchanged nor acked here: its own session finishes
    it. This session says whose it is, once the link has been used."""
    world = signin_world
    mine = world.auth
    theirs = world.configure(other.address, other.client)
    flow = world.attempt("rt-theirs", owner=other, account=other.address)
    out = world.collect(mine)
    assert out == {"status": "ok", "messages": [mine.other_session_text(other)], "promoted": False}
    assert world.casa.collected == [] and codes(world) == [] and world.casa.acked == []
    assert (world.casa.spool / "results" / f"{flow}.json").exists()
    out = world.collect(theirs)
    assert out["promoted"] and codes(world) == [f"code-{flow}"] and world.casa.acked == [flow]
    assert world.store.load_active().owner == other


def test_another_sessions_unused_link_is_left_alone_without_a_word(signin_world):
    world = signin_world
    flow = world.attempt(owner=Owner(JO, CLIENT), awaiting=True)
    assert world.collect()["messages"] == [T.empty_pass]
    assert world.casa.acked == [] and world.casa.waiting() == [flow]


@pytest.mark.parametrize("minted_ts", [None, 0.0, -5.0, 1800000010, float("nan")],
                         ids=["none", "zero", "negative", "an-integer", "nan"])
def test_an_attempt_without_a_mint_time_is_never_staged(signin_world, minted_ts):
    """An owned, current, used link that Casa has no mint time for. Its code
    is never exchanged: staged without the mint time, the sign-in could later
    be replaced by an older link. Both slots stay byte for byte."""
    world = signin_world
    world.connect("rt-A")
    world.stage("rt-hidden", flow="cd" * 32)                 # a stage from before an erase,
    with collect_lock(world.dir):                            # so that both slot files exist
        world.store.bump_epoch()
    hidden = world.files()
    asked = len(world.google.refreshes)
    flow = world.attempt("rt-B", minted_ts=minted_ts)
    out = world.collect()
    assert out == {"status": "ok", "messages": [T.no_mint_time], "promoted": False}
    assert T.no_mint_time.endswith("Run setup_example to check the connection: it says whether "
                                   "another sign-in is needed.")
    assert codes(world)[1:] == [] and world.casa.collected[1:] == []
    assert world.casa.acked[-1] == flow and len(world.google.refreshes) == asked
    assert world.files() == hidden


def test_an_older_link_never_replaces_a_newer_sign_in(signin_world):
    """Two sessions, mint times 30 s apart. A's link was made first and is
    ready; B's, made later, is connected first. A's collect comes last: its
    link is older than the stored sign-in and is discarded, not exchanged."""
    world = signin_world
    a = world.auth
    flow_a = world.attempt("rt-A", minted_ts=1800000010.0)
    b = world.configure(JO)
    flow_b = world.attempt("rt-B", minted_ts=1800000040.0)
    assert world.collect(b)["promoted"]
    assert world.raw("active")["generation"] == 1800000040.0
    assert type(world.raw("active")["generation"]) is float
    stored = world.files()[ACTIVE_NAME]

    out = world.collect(a)
    assert out == {"status": "ok", "messages": [T.superseded], "promoted": False}
    assert codes(world) == [f"code-{flow_b}"] and world.casa.acked == [flow_b, flow_a]
    assert world.files()[ACTIVE_NAME] == stored and world.store.load_active().refresh_token == "rt-B"
    assert not a.in_service


@pytest.mark.parametrize("stored", ["the-higher-flow", "the-lower-flow"])
def test_two_links_minted_at_the_same_instant_are_ordered_by_their_flows(signin_world, stored):
    """Casa's mint time is a file's modification time, so two links can
    carry the same one. The flow then decides, the same way in every
    process: the link whose flow sorts lower is the older one, whichever was
    connected first. It is discarded like any older link, never exchanged."""
    world = signin_world
    low, high = sorted(["state-one", "state-two"], key=state_hash)
    first, second = (high, low) if stored == "the-higher-flow" else (low, high)
    minted = 1800000100.0
    assert world.connect("rt-first", minted_ts=minted, state=first)["promoted"]
    exchanged = codes(world)
    flow = world.attempt("rt-second", minted_ts=minted, state=second)

    out = world.collect()
    assert world.casa.acked[-1] == flow
    if stored == "the-higher-flow":
        assert out == {"status": "ok", "messages": [T.superseded], "promoted": False}
        assert codes(world) == exchanged
        assert world.store.load_active().refresh_token == "rt-first"
        assert world.auth.active_refresh_token == "rt-first"
    else:
        assert out == {"status": "ok", "messages": [CONNECTED], "promoted": True}
        assert world.store.load_active().refresh_token == "rt-second"
        assert world.raw("active")["generation"] == minted


def test_a_newer_link_of_this_session_replaces_another_sessions_sign_in(signin_world):
    """The one way a session's record ends another's, and it is deliberate:
    a newer completed sign-in of its own."""
    world = signin_world
    world.connect("rt-A")
    jo = world.configure(JO)
    out = world.connect("rt-B")
    assert out["promoted"] and world.store.load_active().refresh_token == "rt-B"
    assert world.store.load_active().owner == jo.owner and "rt-A" not in world.held()


@pytest.mark.parametrize("state", ["result_ready", "claimed", "awaiting_redirect"])
def test_a_link_older_than_the_stored_sign_in_is_discarded_unread(signin_world, state):
    world = signin_world
    old = world.attempt("rt-old", awaiting=state == "awaiting_redirect", claimed=state == "claimed")
    world.connect("rt-new")                                  # a newer link, connected in this pass:
    # the older one is measured against the record that pass just stored
    assert world.casa.acked == [world.store.load_active().flow, old]
    assert codes(world) == [f"code-{world.store.load_active().flow}"]
    assert world.store.load_active().refresh_token == "rt-new"


def test_a_superseded_link_is_reported_once_however_many_there_are(signin_world):
    world = signin_world
    world.attempt("rt-1")
    world.attempt("rt-2")
    out = world.connect("rt-3")
    assert out["messages"] == [CONNECTED, T.superseded] and len(world.casa.acked) == 3


def test_a_claimed_older_link_is_discarded_without_reading_its_journal(signin_world, monkeypatch):
    world = signin_world
    old = world.attempt("rt-old", claimed=True)
    world.active("rt-good")
    monkeypatch.setattr(world.cb, "held", MagicMock(side_effect=AssertionError("not to be read")))
    assert world.collect()["messages"] == [T.superseded]
    assert world.casa.acked == [old] and codes(world) == []


@pytest.mark.parametrize("outcome, text", [
    ("expired", T.done_expired), ("expired_unread", T.done_expired_unread),
    ("publish_failed", T.done_publish_failed), ("evicted", T.done_evicted),
    ("collected", T.done_collected), ("something_new", T.done_other)])
def test_an_attempt_casa_ended_is_acked_with_its_reason(signin_world, outcome, text):
    world = signin_world
    flow = world.attempt(outcome=outcome)
    out = world.collect()
    assert out == {"status": "ok", "messages": [text], "promoted": False}
    assert world.casa.acked == [flow] and world.casa.collected == []


@pytest.mark.parametrize("state", ["result_ready", "collected"])
@pytest.mark.parametrize("erases", [1, 2], ids=["the-first-erase", "a-later-one"])
def test_a_link_from_before_an_erase_is_acked_not_exchanged(signin_world, state, erases):
    """Also when a collector picked the result up before the erase and the
    code sits, still usable, in Casa's journal."""
    world = signin_world
    world.recover()                                          # any sign-in step takes the lock: the directory exists
    for _ in range(erases - 1):
        world.erase()
    flow = world.attempt("rt-old", claimed=state == "collected")
    assert world.erase()["erasure"] == "complete"
    out = world.collect()
    assert out == {"status": "ok", "messages": [T.old_sign_in], "promoted": False}
    assert codes(world) == [] and world.casa.acked == [flow]
    assert set(world.files()) == {"collect.lock", EPOCH_NAME}
    if state == "result_ready":
        assert (world.casa.spool / "results" / f"{flow}.json").exists()    # never collected


def test_an_unused_link_from_before_an_erase_is_acked(signin_world):
    """A link nobody opened yet is still a link from before the erase: left
    alone, it would connect the moment someone used it."""
    world = signin_world
    world.recover()                                          # any sign-in step takes the lock: the directory exists
    start(world.auth, world.cb)
    flow, = world.casa.waiting()
    assert world.erase()["erasure"] == "complete"
    out = world.collect()
    assert out == {"status": "ok", "messages": [T.old_sign_in], "promoted": False}
    assert world.casa.acked == [flow] and world.casa.waiting() == []
    start(world.auth, world.cb)                              # a new link is of the new epoch
    assert world.casa.minted[-1]["epoch"] == 1
    assert world.collect()["messages"] == [T.empty_pass] and len(world.casa.waiting()) == 1


def test_a_link_of_a_later_epoch_than_the_store_is_not_current_either(signin_world):
    world = signin_world
    flow = world.attempt("rt-1", epoch=3)
    assert world.collect()["messages"] == [T.old_sign_in]
    assert codes(world) == [] and world.casa.acked == [flow]


def test_the_collector_asks_the_one_epoch_function_about_a_link(signin_world, monkeypatch):
    """A link is judged by `is_current` and by nothing else, as every other
    kind of record is: with the function answering no, a ready link of the
    epoch in force is acked unexchanged, and it was asked with the epoch
    the link's meta carries."""
    world = signin_world
    world.recover()                                          # any sign-in step takes the lock: the directory exists
    world.erase()
    world.erase()
    flow = world.attempt("rt-1")
    assert world.casa.record(flow)["meta"]["epoch"] == world.store.epoch() == 2
    asked = []
    monkeypatch.setattr(world.store, "is_current", lambda epoch: asked.append(epoch) or False)
    out = world.collect()
    assert out == {"status": "ok", "messages": [T.old_sign_in], "promoted": False}
    assert codes(world) == [] and world.casa.acked == [flow]
    assert world.store.load_active() is None and STAGED_NAME not in world.files()
    assert asked == [2]


def test_an_unused_link_of_the_current_epoch_is_left_alone(signin_world):
    world = signin_world
    flow = world.attempt(awaiting=True)
    assert world.collect() == {"status": "ok", "messages": [T.empty_pass], "promoted": False}
    assert world.casa.acked == [] and world.casa.collected == [] and world.casa.waiting() == [flow]


def test_a_link_from_after_an_erase_connects(signin_world):
    world = signin_world
    world.recover()                                          # any sign-in step takes the lock: the directory exists
    world.erase()
    out = world.connect("rt-B")
    assert out["promoted"] and world.store.load_active().refresh_token == "rt-B"
    assert world.raw("active")["epoch"] == 1


def test_a_ready_result_is_exchanged_staged_and_promoted(signin_world):
    world = signin_world
    flow = world.attempt("rt-new", minted_ts=1800000123.5)
    out = world.collect()
    assert out == {"status": "ok", "messages": [CONNECTED], "promoted": True}
    raw = world.raw("active")
    assert raw["refresh_token"] == "rt-new" and raw["flow"] == flow and raw["generation"] == 1800000123.5
    assert raw["scopes"] == list(SCOPES) and raw["account"] == OP and raw["epoch"] == 0
    assert raw["owner"] == {"address": OP, "client": CLIENT}
    assert codes(world) == [f"code-{flow}"] and world.casa.acked == [flow]
    assert world.auth.in_service and world.auth.active_refresh_token == "rt-new"
    assert STAGED_NAME not in world.files()


def test_a_denied_sign_in_is_reported_and_acked(signin_world):
    world = signin_world
    world.active("rt-1")
    before = world.files()
    flow = world.attempt(query=[["error", "access_denied"]])
    out = world.collect()
    assert out == {"status": "ok", "messages": [T.not_granted.format(error="access_denied")],
                   "promoted": False}
    assert codes(world) == [] and world.casa.acked == [flow] and world.files() == before


def test_an_unusable_answer_is_reported_and_acked_without_an_exchange(signin_world):
    world = signin_world
    flow = world.attempt(query=[["code", "c1"], ["code", "c2"]])
    out = world.collect()
    assert out["messages"] == [T.callback_unusable.format(
        detail="callback query carries a duplicated code or error")]
    assert codes(world) == [] and world.casa.acked == [flow]


def test_a_result_not_published_yet_is_tried_again_later(signin_world, monkeypatch):
    """Casa lists the attempt a moment before the result lands: not found is
    "not yet", never a reason to ack."""
    world = signin_world
    monkeypatch.setattr(auth_flow, "_COLLECT_BACKOFF_S", 0.0)
    flow = world.attempt("rt-1")
    (world.casa.spool / "results" / f"{flow}.json").unlink()
    out = world.collect()
    assert out == {"status": "retry_later", "messages": [], "promoted": False}
    assert world.casa.collected == [flow] * 3 and world.casa.acked == []


def test_a_newer_result_not_published_yet_does_not_hold_up_an_older_one(signin_world, monkeypatch):
    """The pass goes on to the next attempt: an older ready sign-in is
    stored now, and the newer one once Casa has published it."""
    world = signin_world
    monkeypatch.setattr(auth_flow, "_COLLECT_BACKOFF_S", 0.0)
    older = world.attempt("rt-older")
    newer = world.attempt("rt-newer")
    (world.casa.spool / "results" / f"{newer}.json").unlink()
    out = world.collect()
    assert out == {"status": "retry_later", "messages": [CONNECTED], "promoted": True}
    assert world.store.load_active().flow == older and world.auth.active_refresh_token == "rt-older"
    assert codes(world) == [f"code-{older}"] and world.casa.acked == [older]
    assert world.casa.waiting() == [newer]
    world.casa.redirect(newer, [["code", f"code-{newer}"]])              # Casa publishes it
    assert world.collect() == {"status": "ok", "messages": [CONNECTED], "promoted": True}
    assert world.store.load_active().flow == newer and world.auth.active_refresh_token == "rt-newer"
    assert codes(world) == [f"code-{older}", f"code-{newer}"] and world.casa.acked == [older, newer]
    assert world.casa.waiting() == []


def test_a_sign_in_promoted_before_a_stop_is_activated_then_acked(signin_world):
    """The pass that promoted it stopped before its ack. The next one finds
    the result picked up and the flow already stored: no second exchange."""
    world = signin_world
    flow = world.attempt("rt-A")
    with world.stop_at(world.cb, "ack"), pytest.raises(ProcessStopped):
        world.collect()
    world.casa.claim(flow)
    again = world.restart()
    out = world.collect(again)
    assert out == {"status": "ok", "messages": [T.collect_already_connected], "promoted": True}
    assert again.in_service and again.active_refresh_token == "rt-A"
    assert codes(world) == [f"code-{flow}"] and world.casa.acked == [flow]


def test_a_stored_sign_in_whose_activation_fails_is_not_acked(signin_world):
    world = signin_world
    flow = world.attempt("rt-A")
    with world.stop_at(world.cb, "ack"), pytest.raises(ProcessStopped):
        world.collect()
    world.casa.claim(flow)
    other = world.attempt("rt-older", minted_ts=1700000000.0, awaiting=True)
    again = world.restart()

    def hook():
        raise RuntimeError("runtime not rebuilt")
    again.on_activate = hook
    out = world.collect(again)
    assert out == {"status": "retry_later", "promoted": False,
                   "messages": [T.activation_failed.format(detail="the on_activate hook raised RuntimeError")]}
    assert world.casa.acked == [] and not again.in_service
    assert world.casa.waiting() == [flow, other]             # the pass ended there


def test_a_result_picked_up_before_a_stop_is_resumed_from_casas_journal(signin_world):
    """Stopped between picking the result up and the exchange: the code is
    still in the journal Casa keeps until the ack."""
    world = signin_world
    flow = world.attempt("rt-A")
    with world.stop_at(world.auth, "exchange_code"), pytest.raises(ProcessStopped):
        world.collect()
    world.casa.claim(flow)
    again = world.restart()
    out = world.collect(again)
    assert out["promoted"] and codes(world) == [f"code-{flow}"]
    assert world.store.load_active().refresh_token == "rt-A" and world.casa.acked == [flow]


def test_a_result_that_was_picked_up_and_lost_is_reported_and_acked(signin_world):
    world = signin_world
    flow = world.attempt("rt-A", claimed=True)
    (world.casa.spool / "results" / f".collect-{flow}-deadbeef").unlink()
    out = world.collect()
    assert out == {"status": "ok", "messages": [T.result_lost], "promoted": False}
    assert world.casa.acked == [flow] and codes(world) == []


# An exchange that fails: a dead code is acked and the pass goes on; a
# refused client is not acked and ends the pass; a retryable failure ends the
# pass without touching the stage.

def test_a_dead_code_is_acked_and_the_next_attempt_is_tried(signin_world):
    world = signin_world
    older = world.attempt("rt-older")
    newer = world.attempt("rt-newer")
    world.google.spend(f"code-{newer}")                      # that code was used up already
    out = world.collect()
    assert codes(world) == [f"code-{newer}", f"code-{older}"]
    assert world.casa.acked == [newer, older] and out["status"] == "ok" and out["promoted"]
    assert len(out["messages"]) == 2 and out["messages"][1] == CONNECTED
    assert out["messages"][0].startswith("That authorization could not be completed (")
    assert world.store.load_active().refresh_token == "rt-older"


def test_a_refused_client_neither_acks_the_attempt_nor_tries_the_next(signin_world):
    """The code is still good: an ack would tear the attempt down over a
    misconfiguration, and every other attempt would be refused the same way."""
    world = signin_world
    world.attempt("rt-older")
    newer = world.attempt("rt-newer")
    world.google.refused_clients.add(CLIENT)
    out = world.collect()
    assert out["status"] == "configuration_error" and out["promoted"] is False
    assert codes(world) == [f"code-{newer}"] and world.casa.acked == []
    assert set(world.files()) == {"collect.lock"}
    message, = out["messages"]
    assert "OAuth client configuration" in message and "invalid_client" in message
    assert "EXAMPLE_CLIENT_ID" in message and "EXAMPLE_CLIENT_SECRET" in message
    assert "new session" in message and "restart" in message

    world.google.refused_clients.clear()                     # the configuration is put right
    world.casa.claim(newer)                                  # Casa saw the result picked up
    assert world.collect()["promoted"]
    assert world.store.load_active().refresh_token == "rt-newer"      # the kept code still works


def test_a_retryable_exchange_ends_the_pass_and_leaves_the_stage_alone(signin_world):
    world = signin_world
    hidden = world.stage("rt-hidden")
    world.erase(keep_sign_in=True)                           # the stage file stays...
    with collect_lock(world.dir):
        world.store.bump_epoch()                             # ...and an epoch change hides it
    before = world.files()[STAGED_NAME]
    world.attempt("rt-older")
    newer = world.attempt("rt-newer")
    world.google.exchange_down = True
    out = world.collect()
    assert out["status"] == "retry_later" and len(out["messages"]) == 1
    assert out["messages"][0].startswith("Temporary problem completing authorization (")
    assert codes(world) == [f"code-{newer}"] and world.casa.acked == []
    assert world.files()[STAGED_NAME] == before and hidden in before.decode()


@pytest.mark.parametrize("answer", [
    (200, b'["invalid_grant"]'), (200, b"<html>invalid_grant</html>"), (204, b""),
    (302, b'{"error": "invalid_grant"}'), (400, b"{}"), (404, b"<html>invalid_grant</html>"),
    (502, b'{"error": "invalid_grant"}'), None,
], ids=["200-json-list", "200-html", "204", "302-invalid_grant", "400-no-code", "404-html",
        "502-invalid_grant", "no-answer"])
def test_an_exchange_answer_that_settles_nothing_keeps_the_attempt_and_promotes_nothing(
        signin_world, serve, monkeypatch, answer):
    """The newer sign-in's code may still be good, so the attempt is not
    acked, and the older sign-in is not connected in its place: the pass
    ends there, as it does for every attempt it cannot decide yet. The kept
    code exchanges on a later pass."""
    world = signin_world
    older = world.attempt("rt-older")
    newer = world.attempt("rt-newer")
    endpoint, asked = serve(answer)
    with monkeypatch.context() as patch:
        patch.setattr(auth_module, "TOKEN_URI", endpoint)
        out = world.collect()
    assert out["status"] == "retry_later" and out["promoted"] is False
    assert len(out["messages"]) == 1
    assert out["messages"][0].startswith("Temporary problem completing authorization (")
    assert [form["code"] for _method, _path, form in asked] == [f"code-{newer}"]
    assert world.casa.acked == [] and set(world.files()) == {"collect.lock"}
    assert not world.auth.in_service and codes(world) == []

    world.casa.claim(newer)                                  # Casa saw the result picked up
    out = world.collect()                                    # Google's token endpoint answers again
    assert out["promoted"] and out["messages"] == [CONNECTED, T.superseded]
    assert world.store.load_active().refresh_token == "rt-newer"
    assert codes(world) == [f"code-{newer}"] and world.casa.acked == [newer, older]


def test_of_two_finished_sign_ins_only_the_newer_is_exchanged(signin_world):
    world = signin_world
    older = world.attempt("rt-old")
    newer = world.attempt("rt-new")
    world.google.exchange_down = False
    out = world.collect()
    assert codes(world) == [f"code-{newer}"] and world.casa.acked == [newer, older]
    assert out["messages"] == [CONNECTED, T.superseded]
    assert world.store.load_active().refresh_token == "rt-new"


def test_a_newer_sign_in_google_cannot_verify_yet_ends_the_pass_there(signin_world):
    world = signin_world
    older = world.attempt("rt-old")
    newer = world.attempt("rt-new")
    world.google.identity_down = True
    out = world.collect()
    assert out == {"status": "retry_later", "messages": [T.stage_retry], "promoted": False}
    assert codes(world) == [f"code-{newer}"] and world.casa.acked == []
    world.google.identity_down = False
    out = world.collect()
    assert out["promoted"] and codes(world) == [f"code-{newer}"]        # exchanged once, in the first pass
    assert world.casa.acked == [newer, older]


# What Google granted. The user can untick a permission on the consent
# screen; only a grant with every configured scope replaces the stored one.

def test_a_partial_consent_keeps_the_stored_sign_in(signin_world):
    world = signin_world
    world.connect("rt-old")
    before = world.files()
    flow = world.attempt("rt-new", scopes=SCOPES[:-1])
    out = world.collect()
    assert out == {"status": "ok", "promoted": False,
                   "messages": [T.missing_scopes_drop.format(names="example")]}
    assert world.files() == before and world.casa.acked[-1] == flow
    assert world.auth.active_refresh_token == "rt-old"


def test_an_answer_without_a_scope_field_grants_nothing(signin_world):
    """Never promoted on the assumption that everything was granted."""
    world = signin_world
    world.attempt("rt-new", scopes=None)
    out = world.collect()
    assert out["promoted"] is False and set(world.files()) == {"collect.lock"}
    assert "(missing: openid, userinfo.email, example)" in out["messages"][0]


def test_another_accounts_sign_in_is_not_connected(signin_world):
    world = signin_world
    world.connect("rt-A")
    world.attempt("rt-B", account=JO)
    out = world.collect()
    assert out == {"status": "ok", "promoted": False,
                   "messages": [T.wrong_account.format(account=JO, configured=OP)]}
    assert world.store.load_active().refresh_token == "rt-A" and world.auth.active_refresh_token == "rt-A"
    assert "rt-B" not in world.held() and world.google.works("rt-B")


def test_a_new_configured_account_replaces_the_old_ones_sign_in(signin_world):
    world = signin_world
    world.connect("rt-A")
    world.configure(JO)
    out = world.connect("rt-B")
    assert out["promoted"] and world.store.load_active().account == JO and "rt-A" not in world.held()


def test_a_denied_sign_in_leaves_a_stage_from_before_an_erase_alone(signin_world):
    world = signin_world
    world.stage("rt-S")
    with collect_lock(world.dir):
        world.store.bump_epoch()
    before = world.files()[STAGED_NAME]
    world.attempt(query=[["error", "access_denied"]])
    out = world.collect()
    assert out["messages"] == [T.not_granted.format(error="access_denied")]
    assert world.files()[STAGED_NAME] == before and world.google.refreshes == []


# ── Records of another session, across a recovery and a collect ──────────────

@pytest.mark.parametrize("other", [Owner(JO, CLIENT), Owner(OP, "client-new")], ids=["address", "client"])
def test_another_sessions_sign_in_is_left_alone(signin_world, other):
    world = signin_world
    world.active("rt-theirs", owner=other)
    before = world.files()
    assert world.recover() == "none"
    world.collect()
    assert world.files() == before and world.google.refreshes == [] and not world.auth.in_service


@pytest.mark.parametrize("other", [Owner(JO, CLIENT), Owner(OP, "client-new")], ids=["address", "client"])
def test_another_sessions_notice_is_left_alone(signin_world, other):
    """One that holds: this session neither relays it nor counts an offer
    against it."""
    world = signin_world
    mine = world.auth
    theirs = world.configure(other.address, other.client)
    world.stage("rt-theirs")
    assert world.recover(theirs) == "promoted"
    before = world.files()
    for _ in range(NOTICE_OFFER_LIMIT + 1):
        assert world.collect(mine)["messages"] == [T.empty_pass]
    assert world.files() == before
    assert world.collect(theirs)["messages"] == [T.connected.format(account=other.address)]


def test_another_sessions_stage_holds_back_only_its_own_link(signin_world):
    """Beside the other session's kept stage, this session's own ready link
    is still this session's to finish."""
    world = signin_world
    old = world.auth
    new = world.configure(OP, client="client-new")
    theirs = world.attempt("rt-N")
    world.google.identity_down = True
    assert world.collect(new)["status"] == "retry_later"     # exchanged, staged, not verified yet
    world.casa.claim(theirs)
    world.google.identity_down = False
    mine = world.attempt("rt-O", owner=old.owner)
    out = world.collect(old)
    assert out["promoted"] and old.active_refresh_token == "rt-O"
    assert codes(world) == [f"code-{theirs}", f"code-{mine}"] and world.casa.acked == [mine]
    assert theirs in world.casa.waiting()


def test_a_sign_in_stored_by_another_session_is_neither_activated_nor_acked(signin_world):
    """The other session promoted it and stopped before its ack. A link
    whose meta names this session cannot point at that record through the
    library's own writers; a record edited by hand could, and is left."""
    world = signin_world
    flow = world.attempt("rt-N", claimed=True)
    world.active("rt-N", owner=Owner(OP, "client-new"), flow=flow,
                 generation=world.casa.record(flow)["minted_ts"])
    out = world.collect()
    assert out == {"status": "ok", "promoted": False,
                   "messages": [world.auth.other_session_text(Owner(OP, "client-new"))]}
    assert world.casa.acked == [] and not world.auth.in_service and world.google.refreshes == []


# ── What the answer carries (decided once, at the end of the pass) ───────────

def _connected_by_a_recovery(world) -> str:
    """A's sign-in, connected by a recovery, so its "connected" notice is
    queued. Returns its flow."""
    flow = world.stage("rt-A")
    assert world.recover() == "promoted"
    assert [n["key"] for n in notices(world)] == [f"{flow}:connected"]
    return flow


@pytest.mark.parametrize("sequence", ["still_active", "erase_stopped_after_bump", "notice_unlink_fails",
                                      "replaced_by_another_owner_same_epoch", "removed_after_invalid_grant"])
def test_a_connected_notice_is_relayed_only_while_its_record_is_active(signin_world, monkeypatch, sequence):
    """A's recovery connected A and queued "connected". Then something
    happens to the record, and A collects. Only when the record is still the
    stored one does the answer say "connected"; in every other case it does
    not, and the notice is gone from the file after the pass."""
    world = signin_world
    a = world.auth
    _connected_by_a_recovery(world)

    if sequence == "erase_stopped_after_bump":
        with world.stop_at(world.store, "bump_epoch", after=True), pytest.raises(ProcessStopped):
            world.erase()
        assert world.store.epoch() == 1 and ACTIVE_NAME in world.files()
    elif sequence == "notice_unlink_fails":
        real = erasure_remove()

        def refuse_the_notices(path):
            if path.name == NOTICE_NAME:
                raise PermissionError(13, "Permission denied")
            real(path)
        with monkeypatch.context() as patch:
            patch.setattr("casa_google_signin.erasure._remove", refuse_the_notices)
            assert world.erase()["erasure"] == "incomplete"
        assert NOTICE_NAME in world.files() and ACTIVE_NAME not in world.files()
    elif sequence == "replaced_by_another_owner_same_epoch":
        b = world.configure(JO)
        with world.stop_at(world.store, "record_notices_offered"), pytest.raises(ProcessStopped):
            world.connect("rt-B")                            # B's pass stopped before its own rewrite
        assert world.raw("active")["owner"]["address"] == JO and world.store.epoch() == 0
        assert len(notices(world)) == 1                      # A's notice is still in the file
    elif sequence == "removed_after_invalid_grant":
        world.google.kill("rt-A")
        a = world.restart()
        assert world.recover(a) == "none" and ACTIVE_NAME not in world.files()

    out = world.collect(a)
    if sequence == "still_active":
        assert out == {"status": "ok", "messages": [CONNECTED], "promoted": False}
        assert [n["offered"] for n in notices(world)] == [1]
    else:
        assert CONNECTED not in out["messages"] and out["promoted"] is False
        assert NOTICE_NAME not in world.files()


def erasure_remove():
    from casa_google_signin import erasure
    return erasure._remove


@pytest.mark.parametrize("activation", ["raises", "succeeds"])
def test_no_connected_sentence_is_made_untrue_later_in_the_same_pass(signin_world, activation):
    """A's recovery queued "connected". B, a newer sign-in of the same
    session, is ready. One pass promotes B. If B's activation fails, the
    answer carries no "connected" at all, neither A's (its record was just
    replaced) nor B's (not in service); and A's notice is gone either way."""
    world = signin_world
    flow_a = _connected_by_a_recovery(world)
    flow_b = world.attempt("rt-B")
    if activation == "raises":
        def hook():
            raise RuntimeError("runtime not rebuilt")
        world.auth.on_activate = hook
    out = world.collect()
    assert world.raw("active")["flow"] == flow_b != flow_a
    assert NOTICE_NAME not in world.files()
    if activation == "raises":
        assert out == {"status": "retry_later", "promoted": False,
                       "messages": [T.activation_failed.format(detail="the on_activate hook raised RuntimeError")]}
        assert not world.auth.in_service and world.casa.acked[-1] != flow_b
    else:
        assert out == {"status": "ok", "messages": [CONNECTED], "promoted": True}
        assert world.auth.active_refresh_token == "rt-B"


def test_a_connected_sentence_of_this_pass_is_dropped_when_a_later_sign_in_is_not_in_service(signin_world):
    """A stage is promoted and brought into service early in the pass; a
    newer link is then promoted and its activation raises. When the pass
    ends neither is connected: the first was replaced, the second is not in
    service. The first "connected" was true when it was made, and is not in
    the answer."""
    world = signin_world
    first = world.stage("rt-first")
    second = world.attempt("rt-second")
    activated = []

    def hook():
        activated.append(world.auth.active_refresh_token)
        if len(activated) == 2:
            raise RuntimeError("runtime not rebuilt")
    world.auth.on_activate = hook
    out = world.collect()
    assert activated == ["rt-first", "rt-second"]
    assert world.raw("active")["flow"] == second and not world.auth.in_service
    assert out == {"status": "retry_later", "promoted": False,
                   "messages": [T.activation_failed.format(detail="the on_activate hook raised RuntimeError")]}
    assert world.casa.acked == [first]


def test_a_connected_notice_is_withheld_from_a_process_that_is_not_in_service_and_keeps_its_count(signin_world):
    """The record is the stored one, so the notice holds; but this process
    does not serve it, so "connected" would not be true of it."""
    world = signin_world
    _connected_by_a_recovery(world)
    before = world.files()
    cold = world.restart()
    out = world.collect(cold)
    assert out == {"status": "ok", "messages": [T.empty_pass], "promoted": False}
    assert world.files() == before
    assert world.recover(cold) == "none" and cold.in_service
    assert world.collect(cold)["messages"] == [CONNECTED]


def test_a_connected_notice_is_withheld_from_a_process_that_serves_an_older_sign_in(signin_world):
    """Two processes of one session. The first serves the sign-in it
    connected. The second finishes a newer one in a recovery, which queues
    "connected". The notice holds and the first process is in service, but
    on the older sign-in: "connected" is not true of what it serves, so it
    says nothing, and the notice keeps its count for the process it is true
    of."""
    world = signin_world
    first = world.auth
    assert world.connect("rt-old")["promoted"]
    second = world.restart()
    flow = world.stage("rt-new")
    assert world.recover(second) == "promoted"
    assert [(n["key"], n["offered"]) for n in notices(world)] == [(f"{flow}:connected", 0)]
    before = world.files()

    assert first.in_service and first.active_refresh_token == "rt-old"
    out = world.collect(first)
    assert out == {"status": "ok", "messages": [T.empty_pass], "promoted": False}
    assert world.files() == before

    assert second.active_refresh_token == "rt-new"
    assert world.collect(second)["messages"] == [CONNECTED]
    assert [n["offered"] for n in notices(world)] == [1]


def test_a_notice_and_the_same_sentence_of_this_pass_appear_once(signin_world):
    """A recovery queued the sentence and stopped before the ack; the pass
    finishes the stage and would say the same thing again."""
    world = signin_world
    world.stage("rt-staged")
    world.google.withholds_account = True
    with world.stop_at(world.cb, "ack"), pytest.raises(ProcessStopped):
        world.recover()
    out = world.collect(world.restart())
    assert out["messages"] == [T.no_account]
    assert [n["offered"] for n in notices(world)] == [1]


def test_queued_notices_come_first_in_the_order_they_were_queued(signin_world):
    world = signin_world
    first = _wrong_account_notice(world)
    world.stage("rt-2")
    world.google.withholds_account = True
    assert world.recover() == "settled"
    world.google.withholds_account = False
    world.attempt("rt-B")
    out = world.collect()
    assert out["messages"] == [first, T.no_account, CONNECTED] and out["promoted"]
    assert [n["offered"] for n in notices(world)] == [1, 1]


def test_a_notice_from_before_an_erase_is_not_relayed_and_is_retired(signin_world):
    """A rejection notice, so only the epoch decides."""
    world = signin_world
    _wrong_account_notice(world)
    with collect_lock(world.dir):
        world.store.bump_epoch()
    assert world.collect()["messages"] == [T.empty_pass]
    assert NOTICE_NAME not in world.files()


def test_only_a_relayed_notice_is_counted_and_the_file_is_rewritten_last(signin_world, monkeypatch):
    world = signin_world
    _wrong_account_notice(world)
    world.attempt("rt-B")
    order = []
    real_offer, real_ack = world.store.record_notices_offered, world.cb.ack
    monkeypatch.setattr(world.store, "record_notices_offered",
                        lambda *a, **k: (order.append("rewrite"), real_offer(*a, **k))[1])
    monkeypatch.setattr(world.cb, "ack", lambda h: (order.append("ack"), real_ack(h))[1])
    world.collect()
    assert order == ["ack", "rewrite"] and [n["offered"] for n in notices(world)] == [1]


def test_a_pass_that_fails_gives_no_answer_and_rewrites_nothing(signin_world, monkeypatch):
    world = signin_world
    _connected_by_a_recovery(world)
    world.attempt("rt-B")
    monkeypatch.setattr(world.auth, "exchange_code", MagicMock(side_effect=RuntimeError("boom")))
    before = world.files()
    with pytest.raises(RuntimeError, match="boom"):
        world.collect()
    assert world.files() == before and not held(world.dir)


# ── Nothing made before an erase is used after it ────────────────────────────

def test_a_pre_erase_record_left_by_a_failed_delete_is_never_refreshed(signin_world, monkeypatch):
    """The erase raised the epoch and could not delete the files. They are
    still on disk, complete and valid at Google, and must stay unused: by a
    recovery, a collect and a grant for a call, in this process and a new
    one."""
    world = signin_world
    world.connect("rt-old")
    world.stage("rt-old-stage")
    real = erasure_remove()

    def refuse_the_sign_in(path):
        if path.name in (ACTIVE_NAME, STAGED_NAME):
            raise PermissionError(13, "Permission denied")
        real(path)
    monkeypatch.setattr("casa_google_signin.erasure._remove", refuse_the_sign_in)
    asked = len(world.google.refreshes)
    assert world.erase()["erasure"] == "incomplete"
    left = world.files()
    assert ACTIVE_NAME in left and STAGED_NAME in left

    for auth in (world.auth, world.restart()):
        assert world.recover(auth) == "none"
        assert world.collect(auth)["messages"] == [T.empty_pass]
        with pytest.raises(Exception):
            auth.google_grant()
        assert not auth.in_service
    assert len(world.google.refreshes) == asked and world.files() == left
    assert world.casa.acked == [world.casa.acked[0]]


# ── A file or link that is not in the current format is not a sign-in ────────

FLOW = "ab" * 32
GOOD = {
    "active": {"v": 4, "refresh_token": "rt-stored", "flow": FLOW, "generation": 1800000010.0,
               "account": OP, "scopes": list(SCOPES), "epoch": 0,
               "owner": {"address": OP, "client": CLIENT}, "committed_ts": 1800000011.0},
    "staged": {"v": 4, "refresh_token": "rt-stored", "flow": FLOW, "generation": 1800000010.0,
               "scopes": list(SCOPES), "staged_ts": 1800000010.5, "epoch": 0, "verdict": None,
               "owner": {"address": OP, "client": CLIENT}},
    "notices": {"v": 4, "notices": [{"key": f"{FLOW}:no_account", "message": T.no_account, "offered": 0,
                                     "epoch": 0, "owner": {"address": OP, "client": CLIENT}}]},
    "link_meta": {"kind": "example-oauth", "v": 2, "epoch": 0,
                  "owner": {"address": OP, "client": CLIENT}},
}
_GONE = object()
_BROKEN = {
    "active": [("v", 3), ("v", _GONE), ("refresh_token", _GONE), ("flow", _GONE), ("generation", _GONE),
               ("account", _GONE), ("scopes", _GONE), ("epoch", _GONE), ("owner", _GONE),
               ("committed_ts", _GONE), ("generation", "1800000010.0"), ("generation", 0.0),
               ("epoch", -1), ("scopes", []), ("owner", {"address": OP})],
    "staged": [("v", 3), ("v", _GONE), ("refresh_token", _GONE), ("flow", _GONE), ("generation", _GONE),
               ("scopes", _GONE), ("staged_ts", _GONE), ("epoch", _GONE), ("verdict", _GONE),
               ("owner", _GONE), ("generation", 1800000010), ("generation", 0.0), ("epoch", -1),
               ("verdict", {"disposition": "no_account"})],
    "notices": [("v", 3), ("v", _GONE), ("notices", _GONE), ("notices", {}), ("notice.key", _GONE),
                ("notice.message", _GONE), ("notice.offered", _GONE), ("notice.epoch", _GONE),
                ("notice.owner", _GONE), ("notice.offered", "0"), ("notice.epoch", -1),
                ("notice.key", FLOW)],
    "link_meta": [("v", 1), ("v", _GONE), ("kind", _GONE), ("epoch", _GONE), ("owner", _GONE),
                  ("epoch", "0"), ("epoch", -1), ("kind", "other-oauth"), ("owner", {"client": CLIENT})],
}


def _broken(kind, key, value):
    raw = json.loads(json.dumps(GOOD[kind]))
    target = raw
    if key.startswith("notice."):
        target, key = raw["notices"][0], key.split(".", 1)[1]
    if value is _GONE:
        del target[key]
    else:
        target[key] = value
    return raw


def _format_cases():
    for kind, cases in _BROKEN.items():
        for key, value in cases:
            label = "missing" if value is _GONE else repr(value)
            yield pytest.param(kind, key, value, id=f"{kind}-{key}-{label}"[:60])


def _put_in_place(world, kind, raw) -> str | None:
    """The record `raw` where a sign-in of its kind would be; for a link,
    a used one whose code would exchange. Returns the link's flow."""
    world.google.issue("rt-stored", OP, client=CLIENT, scopes=SCOPES)
    with collect_lock(world.dir):                            # the lock file is there from the start
        pass
    if kind == "link_meta":
        return world.attempt("rt-link", meta=raw)
    name = {"active": ACTIVE_NAME, "staged": STAGED_NAME, "notices": NOTICE_NAME}[kind]
    (world.dir / name).write_text(json.dumps(raw))
    return None


@pytest.mark.parametrize("kind", list(GOOD))
def test_the_complete_record_of_each_kind_is_acted_on(signin_world, kind):
    """The other half of the test below: each complete record does what a
    broken one must not."""
    world = signin_world
    flow = _put_in_place(world, kind, GOOD[kind])
    world.recover()
    out = world.collect()
    if kind == "active":
        assert refreshed(world) == ["rt-stored"] and world.auth.active_refresh_token == "rt-stored"
    elif kind == "staged":
        assert world.casa.acked == [FLOW] and world.auth.active_refresh_token == "rt-stored"
    elif kind == "notices":
        assert out["messages"] == [T.no_account]
    else:
        assert codes(world) == [f"code-{flow}"] and world.casa.acked == [flow]


@pytest.mark.parametrize("kind, key, value", _format_cases())
def test_a_record_not_in_the_current_format_is_not_a_sign_in(signin_world, kind, key, value):
    """One key missing, of the wrong type, or outside its shape: the record
    is absent. Nothing refreshes, exchanges, acks or relays it; a new link
    can be made; and once a sign-in completes, the file is a record of the
    current format."""
    world = signin_world
    flow = _put_in_place(world, kind, _broken(kind, key, value))
    before = world.files()

    assert world.recover() == "none"
    out = world.collect()
    assert out == {"status": "ok", "messages": [T.empty_pass], "promoted": False}
    assert world.google.refreshes == [] and codes(world) == [] and world.casa.acked == []
    assert world.casa.collected == [] and not world.auth.in_service
    assert world.files() == before
    if kind == "link_meta":
        assert world.casa.waiting() == [flow]
    else:
        assert world.store.load_active() is None and world.store.load_staged() is None
        assert world.store.peek_notices(world.auth.owner) == []

    assert "auth_url" in start(world.auth, world.cb)         # a new sign-in can begin

    world.stage("rt-next", account=JO)                       # a sign-in that queues a notice,
    assert world.recover() == "settled"
    assert world.connect("rt-new")["promoted"]               # then one that connects
    assert records.parse_active(world.raw("active")).refresh_token == "rt-new"
    assert STAGED_NAME not in world.files()
    assert len(records.parse_notices(world.raw("notices"))) == len(world.raw("notices")["notices"]) == 1
