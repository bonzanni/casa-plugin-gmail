"""The stand-ins every sign-in test runs on: Casa's side of the callback
spool, and the test world's own tools.

A test of the sign-in is only as good as what stands in for Casa and for a
process stop. These pin the stand-ins to the behaviour the real things have:
Casa's file moves for mint, collect and ack, what `claimed` means, and that
a simulated stop is not something the code under test can catch and carry on
from. (What stands in for Google's account side is pinned in
`test_signin_auth.py`, next to the classification it feeds.)

The long run through every sign-in path is a tool too: the tests that wrap
it rely on each of its steps having gone the way it is named. The last
section breaks one step at a time and checks the run fails there.
"""
import contextlib
import json
from types import SimpleNamespace

import pytest

from casa_google_signin import SignIn, auth_flow, casa_broker, durable
from casa_google_signin.auth import AUTH_URI, GoogleAuth
from casa_google_signin.casa_broker import DepositFailed
from casa_google_signin.errors import CallbackUnavailable, NotConnected, SignInUnreadable
from casa_google_signin.locks import collect_lock
from casa_google_signin.service import Service
from casa_google_signin.testing import scenario
from casa_google_signin.testing.example import EXAMPLE_CONFIG
from casa_google_signin.testing.fake_casa import FIRST_MINT_TS, MINT_STEP_S, state_hash
from casa_google_signin.testing.fixtures import ProcessStopped
from casa_google_signin.testing.scenario import every_sign_in_path
from casa_google_signin.token_store import ACTIVE_NAME, STAGED_NAME

META = {"kind": "example-oauth", "v": 2, "epoch": 0,
        "owner": {"address": "operator@example.com", "client": "client-example"}}


# ── Casa ─────────────────────────────────────────────────────────────────────

def test_a_flow_is_named_by_the_hash_of_its_state(signin_world):
    h = state_hash("some-state")
    assert len(h) == 64 and h == h.lower() and h != state_hash("another-state")
    assert signin_world.casa.attempt("some-state", META) == h


def test_a_minted_link_awaits_its_redirect_with_a_mint_time(signin_world):
    casa = signin_world.casa
    signin_world.cb.mint("state-1", META)
    signin_world.cb.mint("state-2", META)
    first, second = casa.record(state_hash("state-1")), casa.record(state_hash("state-2"))
    assert first["status"] == "awaiting_redirect" and first["claimed"] is False
    assert first["meta"] == META and first["outcome"] is None
    assert first["minted_ts"] == FIRST_MINT_TS and type(first["minted_ts"]) is float
    assert second["minted_ts"] == FIRST_MINT_TS + MINT_STEP_S
    assert casa.mints == [("state-1", META), ("state-2", META)] and casa.minted == [META, META]
    # The real callback client lists them newest first.
    assert casa.waiting() == [state_hash("state-2"), state_hash("state-1")]


def test_a_redirect_publishes_the_result_as_ordered_pairs(signin_world):
    casa = signin_world.casa
    h = casa.attempt("state-1", META, query=[["code", "c1"], ["scope", "a b"], ["code", "c2"]])
    assert casa.record(h)["status"] == "result_ready"
    result = signin_world.cb.collect(h)
    assert result["query"] == [["code", "c1"], ["scope", "a b"], ["code", "c2"]]     # duplicates kept
    assert casa.collected == [h]


def test_a_result_is_collected_once_and_held_until_the_ack(signin_world):
    """Casa moves nothing itself: the collector renames the result, and
    the renamed file is the journal a later collector resumes from."""
    world, casa = signin_world, signin_world.casa
    h = casa.attempt("state-1", META, query=[["code", "c1"]])
    world.cb.collect(h)
    with pytest.raises(FileNotFoundError):
        world.cb.collect(h)
    assert casa.record(h)["claimed"] is False            # until Casa notices
    assert casa.claim(h)["claimed"] is True
    assert world.cb.held(h)["query"] == [["code", "c1"]]
    world.cb.ack(h)
    assert casa.acked == [h] and casa.waiting() == []
    assert casa.record(h)["claimed"] is True             # the attempt as it was when acked


def test_casa_cannot_notice_a_pickup_that_did_not_happen(signin_world):
    h = signin_world.casa.attempt("state-1", META, query=[["code", "c1"]])
    with pytest.raises(AssertionError, match="never collected"):
        signin_world.casa.claim(h)


def test_an_ack_of_a_flow_casa_no_longer_lists_is_settled_already(signin_world):
    world = signin_world
    h = world.casa.attempt("state-1", META)
    world.cb.ack(h)
    world.cb.ack(h)
    assert world.casa.acked == [h, h] and world.casa.waiting() == []


def test_an_attempt_casa_ended_carries_its_outcome(signin_world):
    h = signin_world.casa.attempt("state-1", META, outcome="expired")
    record = signin_world.casa.record(h)
    assert (record["status"], record["outcome"]) == ("done", "expired")
    assert signin_world.casa.waiting() == [h]


def test_a_link_can_be_one_casa_has_no_mint_time_for(signin_world):
    h = signin_world.casa.attempt("state-1", META, minted_ts=None, query=[["code", "c1"]])
    listed, = signin_world.cb.attempts()
    assert listed["state_hash"] == h and listed["minted_ts"] is None


def test_a_closed_route_makes_every_use_unavailable(signin_world):
    world = signin_world
    assert world.cb.resolve().redirect_uri == world.casa.redirect_uri
    world.casa.close_route()
    with pytest.raises(CallbackUnavailable):
        world.cb.resolve()
    world.casa.open_route()
    assert world.cb.resolve().redirect_uri == world.casa.redirect_uri


def test_the_broker_records_a_deposit_or_refuses_it(signin_world):
    broker = signin_world.casa.broker
    reference = broker("sign-in", "https://accounts.google.com/x", label="Sign in", caption="Open it")
    assert reference.startswith("casa-cap-")
    assert broker.deposits == [("sign-in", "https://accounts.google.com/x", "Sign in", "Open it")]
    broker.refuse = "slot_taken"
    with pytest.raises(DepositFailed):
        broker("sign-in", "https://accounts.google.com/y", label="Sign in", caption="Open it")
    assert len(broker.deposits) == 1


def test_a_link_handed_to_casa_in_a_world_reaches_the_stand_in_broker(signin_world):
    """The library hands a link over through `casa_broker.deposit_link`,
    looked up when it is called: in a world that is the stand-in, so no
    test needs Casa's socket."""
    world = signin_world
    reference = casa_broker.deposit_link("auth_url", "https://accounts.google.com/x",
                                         label="Sign in", caption="Open it")
    assert reference == "casa-cap-%032x" % 1
    assert world.casa.broker.deposits == [
        ("auth_url", "https://accounts.google.com/x", "Sign in", "Open it")]
    world.casa.broker.refuse = "slot_taken"
    with pytest.raises(DepositFailed) as refused:
        casa_broker.deposit_link("auth_url", "https://accounts.google.com/y", label="Sign in",
                                 caption="Open it")
    assert refused.value.code == "slot_taken" and len(world.casa.broker.deposits) == 1


# ── The world ────────────────────────────────────────────────────────────────

def test_a_new_world_has_no_data_directory_and_one_configured_session(signin_world):
    world = signin_world
    assert not world.dir.exists() and world.files() == {} and world.held() == ""
    assert world.auth.subject_email == "operator@example.com" == world.operator
    assert world.auth.client_id == "client-example" == world.client
    assert not world.auth.in_service and world.casa.waiting() == []


def test_configure_starts_another_session_and_leaves_the_earlier_one_as_it_was(signin_world):
    world = signin_world
    first = world.auth
    second = world.configure("jo@example.org", "client-new")
    assert world.auth is second and second.owner != first.owner
    assert first.subject_email == "operator@example.com" and first.client_id == "client-example"
    assert first.store.dir == second.store.dir
    third = world.restart()
    assert third is not second and third.owner == second.owner and not third.in_service


def test_every_session_of_a_world_is_a_sign_in_as_a_plugin_builds_it(signin_world):
    """A session is named by its `auth`; its `SignIn` and its `Service` are
    the ones a plugin's server would hold."""
    world = signin_world
    first = world.auth
    session = world.signin()
    assert isinstance(session, SignIn) and session.config is world.config
    assert session.auth is first and session.service is world.service()
    assert session.store.dir == world.dir
    second = world.configure("jo@example.org", "client-new")
    assert world.signin() is not session and world.signin().auth is second
    assert world.signin(first) is session and world.service(first) is session.service
    # One callback client for all of them: a replaced call is replaced for each.
    assert session.cb is world.cb and world.signin().cb is world.cb
    assert session.service.cb is world.cb
    with pytest.raises(ValueError):
        world.signin(object())


def test_a_plugins_hooks_run_for_the_session_its_server_holds_and_no_other(make_signin_world):
    """A plugin's hooks build and drop the runtime of one process: the one
    whose `SignIn` its server holds, the world's first session. Another
    session is another process. Its coming into service and its leaving
    run none of them, while the world lists every session that left."""
    events = []
    world = make_signin_world(EXAMPLE_CONFIG, on_activate=lambda: events.append("activated"),
                              on_leave=lambda: events.append("left"))
    world.active("rt-1")
    session = world.signin()
    other = world.restart()

    world.signin(other).require()                        # the other process comes into service
    assert events == [] and not session.auth.in_service
    session.require()
    assert events == ["activated"] and world.leaves == []

    assert world.erase(auth=other)["erasure"] == "complete"
    assert events == ["activated"] and world.leaves == [other]      # the erasing process left
    assert session.auth.in_service                       # until its own next call
    with pytest.raises(NotConnected):
        session.require()
    assert events == ["activated", "left"]
    assert world.leaves == [other, session.auth]


def test_another_session_is_given_its_own_hooks(signin_world):
    """A test that restarts the plugin's server gives the new session the
    hooks, as the new process would."""
    world = signin_world
    world.active("rt-1")
    mine, theirs = [], []
    first = world.restart(on_activate=lambda: mine.append("activated"),
                          on_leave=lambda: mine.append("left"))
    second = world.configure("operator@example.com", "client-example",
                             on_activate=lambda: theirs.append("activated"),
                             on_leave=lambda: theirs.append("left"))
    world.signin(first).require()
    assert (mine, theirs) == (["activated"], [])
    world.signin(second).require()
    assert (mine, theirs) == (["activated"], ["activated"])
    assert world.erase(auth=second)["erasure"] == "complete"
    assert (mine, theirs) == (["activated"], ["activated", "left"])
    assert world.leaves == [second]


def test_a_stop_is_not_an_error_the_code_under_test_can_handle(signin_world):
    """A kill does not run `except Exception` handlers: the recovery, which
    turns every ordinary failure into "error", must not swallow it."""
    world = signin_world
    assert not issubclass(ProcessStopped, Exception)
    world.stage("rt-1")
    with world.stop_at(world.cb, "ack"), pytest.raises(ProcessStopped):
        world.recover()
    assert world.cb.ack.__name__ == "ack"                # the real one is back
    assert ACTIVE_NAME in world.files() and STAGED_NAME not in world.files()     # promoted,
    assert world.casa.acked == []                                                # and not acked


def test_a_stop_after_a_call_lets_the_call_finish_first(signin_world):
    world = signin_world
    world.recover()
    with world.stop_at(world.store, "bump_epoch", after=True), pytest.raises(ProcessStopped):
        with collect_lock(world.dir):
            world.store.bump_epoch()
    assert world.store.epoch() == 1


def test_a_stop_can_be_narrowed_to_one_call(signin_world):
    world = signin_world
    first = world.stage("rt-1", account="jo@example.org")
    with world.stop_at(world.cb, "ack", when=lambda h: h != first):
        assert world.recover() == "settled"              # this ack is not the one to stop at
    assert world.casa.acked == [first]


def test_unreadable_fails_the_read_and_leaves_the_file(signin_world):
    world = signin_world
    world.active("rt-1")
    before = world.files()
    with world.unreadable("active"):
        with pytest.raises(SignInUnreadable):
            world.store.load_active()
        assert world.files() == before                   # the world's own view still reads it
        assert world.raw("active")["refresh_token"] == "rt-1"
    assert world.store.load_active().refresh_token == "rt-1"


def test_the_write_spy_sees_each_write_with_whether_the_lock_was_held(signin_world):
    world = signin_world
    with world.writes() as seen:
        world.active("rt-1")                             # written under the lock
        world.store.remove_active()                      # and removed without it
    assert [(write.kind, write.name, write.held) for write in seen] == [
        ("write", ACTIVE_NAME, True), ("unlink", ACTIVE_NAME, False)]
    assert json.loads(json.dumps(seen[0].payload))["refresh_token"] == "rt-1" and seen[1].payload is None


def test_the_write_spy_sees_what_an_erase_deletes(signin_world):
    world = signin_world
    world.active("rt-1")
    (world.dir / "items.db").write_text("x")
    with world.writes() as seen:
        assert world.erase()["erasure"] == "complete"
    assert ("unlink", ACTIVE_NAME, True) in [(w.kind, w.name, w.held) for w in seen]
    assert ("unlink", "items.db", True) in [(w.kind, w.name, w.held) for w in seen]


def test_a_used_link_exchanges_for_the_token_it_was_made_for(signin_world):
    world = signin_world
    flow = world.attempt("rt-1")
    record = world.casa.record(flow)
    assert record["status"] == "result_ready" and record["meta"]["owner"] == {
        "address": "operator@example.com", "client": "client-example"}
    assert world.collect()["promoted"] and world.raw("active")["refresh_token"] == "rt-1"
    assert world.google.exchanges == [(f"code-{flow}", "client-example")]
    assert world.google.grants["rt-1"].account == "operator@example.com"


def test_the_user_signs_in_through_the_newest_link_handed_to_casa(signin_world):
    """The user opens the link setup handed to Casa and Google sends them
    back with a code: the result is ready, and a collect connects it."""
    world = signin_world
    assert world.service().setup()["auth_url"] == "casa-cap-%032x" % 1
    flow = world.user_signs_in("rt-1")
    (state, _meta), = world.casa.mints
    assert flow == state_hash(state) and world.casa.record(flow)["status"] == "result_ready"
    assert world.collect() == {"status": "ok", "messages": [EXAMPLE_CONFIG.texts.connected.format(
        account="operator@example.com")], "promoted": True}
    assert world.raw("active")["refresh_token"] == "rt-1" and world.casa.acked == [flow]
    assert world.google.grants["rt-1"].account == "operator@example.com"
    assert set(world.raw("active")["scopes"]) == set(EXAMPLE_CONFIG.scopes)


def test_the_user_who_signs_in_and_what_they_grant_are_the_tests_to_choose(signin_world):
    world = signin_world
    world.service().setup()
    granted = EXAMPLE_CONFIG.scopes[:-1]
    world.user_signs_in("rt-1", account="b@example.com", scopes=granted)
    world.collect()                                       # exchanged: Google issued the grant
    assert world.google.grants["rt-1"].account == "b@example.com"
    assert world.google.grants["rt-1"].scopes == tuple(granted)


def test_an_empty_account_or_no_scopes_are_what_the_user_signs_in_with(signin_world):
    """Only an account left out is the configured one: an empty address is
    passed to Google as given, and so is an empty grant."""
    world = signin_world
    world.service().setup()
    world.user_signs_in("rt-1", account="")
    answer = world.collect()
    assert world.google.grants["rt-1"].account == ""
    assert answer == {"status": "ok", "messages": [EXAMPLE_CONFIG.texts.no_account],
                      "promoted": False}
    assert world.store.load_active() is None

    world.service().setup()
    world.user_signs_in("rt-2", scopes=())
    world.collect()
    assert world.google.grants["rt-2"].scopes == ()
    assert world.store.load_active() is None


def test_the_user_signs_in_only_through_a_link_casa_still_waits_on(signin_world):
    """No link handed over, or the newest one already settled: there is
    nothing to open, and the step says so instead of making a result."""
    world = signin_world
    with pytest.raises(AssertionError, match="no link was handed to Casa"):
        world.user_signs_in("rt-1")
    world.casa.broker.refuse = "slot_taken"
    assert world.service().setup()["status"] == "link_not_handed_over"
    with pytest.raises(AssertionError, match="no link was handed to Casa"):
        world.user_signs_in("rt-1")
    world.casa.broker.refuse = None
    world.service().setup()
    flow = world.user_signs_in("rt-1")
    world.collect()
    with pytest.raises(AssertionError, match="no longer waits"):
        world.user_signs_in("rt-2")
    assert world.casa.record(flow)["status"] == "result_ready" and flow in world.casa.acked


def test_the_link_the_user_opens_is_the_one_casa_posted_not_one_made_after_it(signin_world):
    """A link made and refused by Casa never reached the user: the newest
    link they can open is the last one handed over."""
    world = signin_world
    world.service().setup()
    (posted, _meta), = world.casa.mints
    world.casa.broker.refuse = "slot_taken"
    assert world.service().setup()["status"] == "link_not_handed_over"
    assert len(world.casa.mints) == 2
    assert world.user_signs_in("rt-1") == state_hash(posted)


def test_of_two_links_handed_to_casa_the_user_opens_the_newer(signin_world):
    """Setup ran twice and Casa took both links: the user opens the one
    posted last."""
    world = signin_world
    assert world.service().setup()["auth_url"] == "casa-cap-%032x" % 1
    assert world.service().setup()["auth_url"] == "casa-cap-%032x" % 2
    (first, _), (second, _) = world.casa.mints
    assert world.casa.awaits_redirect(state_hash(first))
    assert world.user_signs_in("rt-1") == state_hash(second) != state_hash(first)
    assert world.casa.awaits_redirect(state_hash(first))


def test_the_broker_records_the_call_being_served_at_each_hand_over(signin_world):
    """A plugin checks that its tool wrapper enters `SignIn.serving` by
    calling its setup tool as Claude Code does and reading the id the link
    was handed over under."""
    world = signin_world
    signin = world.signin()
    signin.startup()
    ctx = SimpleNamespace(request_context=SimpleNamespace(meta={"claudecode/toolUseId": "toolu_1"}))
    with signin.serving(ctx):
        assert signin.setup()["auth_url"] == "casa-cap-%032x" % 1
    assert signin.setup()["auth_url"] == "casa-cap-%032x" % 2
    assert world.casa.broker.call_ids == ["toolu_1", None]
    assert len(world.casa.broker.deposits) == 2

    world.casa.broker.refuse = "slot_taken"                # a refused one is not handed over
    with signin.serving(ctx):
        assert signin.setup()["status"] == "link_not_handed_over"
    assert world.casa.broker.call_ids == ["toolu_1", None]


# ── The long run ─────────────────────────────────────────────────────────────

def _the_run_stops_at(world, step: str) -> None:
    """`every_sign_in_path` fails, at the step named."""
    with pytest.raises(AssertionError) as failed:
        every_sign_in_path(world)
    assert str(failed.value).startswith(f"the step {step!r} did not go as it is named")


@pytest.mark.parametrize("link", ["empty", "another-state", "another-address"])
def test_the_run_fails_on_a_link_that_does_not_carry_the_state_it_minted(signin_world, monkeypatch, link):
    """Minting a state at Casa is not a link: the URL handed out has to go
    to Google's authorization endpoint and carry that state."""
    def start(auth, cb):
        made = auth_flow.start(auth, cb)
        url = made["auth_url"]
        assert url.startswith(AUTH_URI + "?")
        broken = {"empty": "", "another-state": url + "x",
                  "another-address": "https://accounts.example.com/o/oauth2/auth" + url[len(AUTH_URI):]}
        return dict(made, auth_url=broken[link])
    monkeypatch.setattr(scenario, "start", start)
    _the_run_stops_at(signin_world, "a link is made")


def test_the_run_fails_on_a_probe_that_writes_the_same_bytes_again(signin_world, monkeypatch):
    """A probe that rewrites the stored sign-in leaves every file as it was,
    and still wrote."""
    world = signin_world
    probe = GoogleAuth.probe_refresh

    def probe_then_rewrite(auth, *args, **kwargs):
        probe(auth, *args, **kwargs)
        path = world.dir / ACTIVE_NAME
        with collect_lock(world.dir):
            durable.durable_write(path, json.loads(path.read_bytes()))
    monkeypatch.setattr(GoogleAuth, "probe_refresh", probe_then_rewrite)
    _the_run_stops_at(world, "a probe refreshes without writing")


@pytest.mark.parametrize("first_recovery", ["never-runs", "is-not-stopped", "fails-at-the-ack"])
def test_the_run_fails_when_no_decision_was_interrupted(signin_world, monkeypatch, first_recovery):
    """Without a recovery stopped after its verdict, nothing was interrupted:
    the pass after the restart makes the decision itself, or finds it made,
    or finishes one a failed ack left behind in a process that went on."""
    world = signin_world

    def staged_token():
        return world.raw("staged")["refresh_token"] if (world.dir / STAGED_NAME).exists() else None

    def casa_is_away(*args, **kwargs):
        raise CallbackUnavailable("Casa is restarting")

    if first_recovery == "never-runs":
        recover = world.recover

        def skipping(*args, **kwargs):
            return "none" if staged_token() == "rt-interrupted" else recover(*args, **kwargs)
        monkeypatch.setattr(world, "recover", skipping)
    else:
        stop_at = world.stop_at
        instead = (contextlib.nullcontext if first_recovery == "is-not-stopped"
                   else lambda: world.patched(world.cb, "ack", casa_is_away))

        def not_stopping(*args, **kwargs):
            return instead() if staged_token() == "rt-interrupted" else stop_at(*args, **kwargs)
        monkeypatch.setattr(world, "stop_at", not_stopping)
    _the_run_stops_at(world, "a decision interrupted by a stop is finished later")


def _a_running_server_broken(world, how: str) -> dict:
    """What to replace on `Service` so that one step of a running server
    goes another way than it is named, with every answer's status and every
    other step as they were."""
    texts = world.config.texts
    probe, setup = Service.probe, Service.setup

    def probe_twice(service, cred):
        probe(service, cred)
        return probe(service, cred)

    def leave_without_the_hook(service):
        service.auth.deactivate()

    def setup_changed(service):
        out = setup(service)
        if how == "the-answer-carries-the-url" and out["auth_url"]:
            return dict(out, auth_url=world.casa.broker.deposits[-1][1])
        if how == "busy-is-said-as-waiting" and out["instructions"] == texts.setup_check_busy:
            return dict(out, instructions=texts.setup_waiting)
        if how == "a-link-over-a-working-sign-in" and out.get("status") == "already_connected":
            auth_flow.start(service.auth, service.cb)
        return out

    return {"the-probe-asks-twice": {"probe": probe_twice},
            "leaving-runs-no-hook": {"leave": leave_without_the_hook}}.get(how, {"setup": setup_changed})


A_RUNNING_SERVER_BROKEN = [
    ("the-probe-asks-twice", "a probe asks Google once and decides nothing"),
    ("leaving-runs-no-hook", "a dead replacement is removed and the process leaves service"),
    ("the-answer-carries-the-url", "setup names another session's sign-in and hands over a link"),
    ("busy-is-said-as-waiting", "setup makes no link while the lock is held elsewhere"),
    ("a-link-over-a-working-sign-in", "setup's check connects the waiting sign-in and setup says so"),
]


@pytest.mark.parametrize("how, step", A_RUNNING_SERVER_BROKEN,
                         ids=[how for how, _step in A_RUNNING_SERVER_BROKEN])
def test_the_run_fails_on_a_step_of_a_running_server_that_went_another_way(signin_world, monkeypatch,
                                                                         how, step):
    """The steps of the check, the probe and the setup tool are held to what
    they name, not to a status alone: how often Google was asked, that the
    plugin's own runtime was dropped, the sentence said, and which link was
    made and handed over."""
    for name, replacement in _a_running_server_broken(signin_world, how).items():
        monkeypatch.setattr(Service, name, replacement)
    _the_run_stops_at(signin_world, step)
