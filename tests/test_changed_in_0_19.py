"""What 0.19.0 does differently from 0.18.2, one test for each change.

0.19.0 takes its sign-in from the shared library. Most of it works as
before; these are the places where the user or the agent sees something
else. Each test runs the server's own tools over the real sign-in code and
says, in its docstring, what 0.18.2 did in the same situation.

Sending is not among them: when a message is sent, how a send is confirmed
and recorded, and the one send per request_id are as they were, and their
tests are where they were (test_server_google_send.py,
test_send_two_processes.py, test_sent_log.py, test_erasure.py).
"""
import json
import threading

import pytest

import sent_log
import server
from casa_google_signin import NotConnected, SignInUnreadable
from casa_google_signin import erasure
from casa_google_signin import service as signin_service
from casa_google_signin.locks import collect_lock
from casa_google_signin.records import Owner, notice_key
from casa_google_signin.testing.fake_casa import state_hash
from helpers import OP, call, call_error
from signin_config import CONFIG
from test_server_signin import GMAIL_CALLS

T = CONFIG.texts
NOTE = CONFIG.erase.report_note
JO = "jo@example.org"
OTHER = "b@example.com"
NEW_CLIENT = "client-new"
ALIASES = [{"send_as_email": OP}]
LOCK_WAIT_S = signin_service.RECOVERY_WAIT_S          # read before any test shortens it
CHECK_WITH_SETUP = ("Run setup_gmail to check the connection: it says whether another "
                    "sign-in is needed.")


@pytest.fixture
def world(server_world):
    """The sign-in world the server runs in (see conftest's `ServerWorld`).
    The Gmail API client answers `list_send_as`, the call these tests make
    when any Gmail call will do."""
    server_world.rest.list_send_as.return_value = ALIASES
    return server_world.world


@pytest.fixture
def short_wait(monkeypatch):
    """A lock held elsewhere is given up on at once, not after 20 seconds."""
    monkeypatch.setattr(signin_service, "RECOVERY_WAIT_S", 0.05)


def _setup() -> dict:
    return json.loads(server.setup_gmail())


def _collect() -> dict:
    return json.loads(server.gmail_auth_collect())


def _served() -> bool:
    """One Gmail call, served."""
    return json.loads(server.list_send_as()) == ALIASES


def _nothing_made(world) -> bool:
    """No link was made at Casa, and none reached the user's chat."""
    return world.casa.mints == [] and world.casa.broker.deposits == []


def _refreshed(world) -> list[str]:
    return [token for token, _client in world.google.refreshes]


def _the_user_signs_in(world, token: str, link: int = -1, account: str = OP) -> None:
    """The user opens a link handed to Casa (the newest unless `link` says
    which) and grants access: Google gives Casa's callback a code for
    `token`."""
    state, _meta = world.casa.mints[link]
    world.google.code(f"code-{token}", token, account, CONFIG.scopes)
    world.casa.redirect(state_hash(state), [["code", f"code-{token}"]])


# ── What another session made is left alone ──────────────────────────────────
#
# Two sessions can be configured differently for a while: the OAuth client
# was changed and one session started before the change. 0.18.2 knew whose a
# link or a waiting sign-in was by its address only, and a stored sign-in or
# a queued message by nothing.

def test_a_link_another_client_made_is_left_for_its_session(server_world, world):
    """A session on a new OAuth client hands over a link, and the user
    finishes it. A session still on the old client collects. 0.18.2 told
    links apart by their address only, so it exchanged the code itself,
    with the old client, which is not the client the code was made for. Now
    the code is not exchanged and the link is not settled, and the collect
    says whose it is."""
    server_world.other_process(client=NEW_CLIENT)
    world.attempt("rt-theirs")

    out = _collect()

    assert out == {"status": "ok", "promoted": False, "messages": [T.other_session_client]}
    assert world.google.exchanges == [] and world.casa.acked == []
    # Its own session completes it.
    assert world.collect()["promoted"]
    assert world.raw("active")["refresh_token"] == "rt-theirs"


def test_a_sign_in_waiting_for_another_clients_session_is_left_waiting(server_world, world):
    """A sign-in of the new client's session is waiting to be confirmed.
    0.18.2 on the old client asked Google about it with the old client, was
    told `invalid_grant`, and deleted it. Now it is neither asked about nor
    touched."""
    server_world.other_process(client=NEW_CLIENT)
    world.stage("rt-theirs")
    before = world.files()

    assert _collect()["promoted"] is False
    with pytest.raises(NotConnected) as refused:
        server.list_send_as()

    assert str(refused.value) == T.require_not_connected
    assert world.files() == before and _refreshed(world) == []
    assert world.google.identity_calls == [] and world.casa.acked == []


def test_a_sign_in_another_client_stored_is_never_deleted(server_world, world):
    """The stored sign-in was made with the new client. 0.18.2 on the old
    client refreshed it, was told `invalid_grant` (the grant is the new
    client's) and deleted it. Now it is not refreshed, it stays, and the
    call says whose it is."""
    world.active("rt-theirs", owner=Owner(OP, NEW_CLIENT))
    before = world.files()

    with pytest.raises(NotConnected) as refused:
        server.list_send_as()

    assert str(refused.value) == T.other_session_client
    assert "GMAIL_CLIENT_ID" in str(refused.value) and "start a new session" in str(refused.value)
    assert world.files() == before and _refreshed(world) == []
    assert world.google.works("rt-theirs")


def test_a_message_queued_for_another_clients_session_is_not_relayed(server_world, world):
    """A sign-in outcome nobody was listening for is queued for the next
    collect. 0.18.2 gave it to whichever session collected next, which then
    counted it as told. Now it waits for the session it is for."""
    theirs = Owner(OP, NEW_CLIENT)
    world.dir.mkdir()
    with collect_lock(world.dir):
        world.store.queue_notice(notice_key("ab" * 32, "no_account"), T.no_account, theirs)
    before = world.raw("notices")

    out = _collect()

    assert T.no_account not in out["messages"] and out["messages"] == [T.empty_pass]
    assert world.raw("notices") == before


@pytest.mark.parametrize("tool", list(GMAIL_CALLS))
def test_every_gmail_tool_names_a_sign_in_made_for_another_address(server_world, world, tool):
    """The stored sign-in was made by a session configured for another
    address. 0.18.2 said "not authenticated" and sent the agent to sign in;
    now every tool says whose sign-in it is and what to do."""
    world.active("rt-theirs", owner=Owner(OTHER, world.client))
    said = T.other_session_address.format(address=OTHER, configured=OP)
    assert call_error(tool, GMAIL_CALLS[tool]) == f"Error executing tool {tool}: {said}"
    assert OTHER in said and "not authenticated" not in said
    assert server_world.rest.method_calls == [] and _refreshed(world) == []


@pytest.mark.parametrize("differs", ["address", "client"])
def test_setup_names_another_sessions_sign_in_before_its_link(server_world, world, differs):
    """For a sign-in made with another client, 0.18.2's setup asked Google
    about it with its own client and reported the refusal as a connection
    that "is no longer valid". For one made for another address it went on
    to a link as if nothing were stored. Now the answer is
    `reauthorization_needed` for both, with the sentence that names the
    other session's sign-in first, and Google is not asked about it."""
    theirs = {"address": Owner(OTHER, world.client), "client": Owner(OP, NEW_CLIENT)}[differs]
    said = {"address": T.other_session_address.format(address=OTHER, configured=OP),
            "client": T.other_session_client}[differs]
    world.active("rt-theirs", owner=theirs)

    result = _setup()

    assert result == {"auth_url": "casa-cap-%032x" % 1, "redirect_uri": world.casa.redirect_uri,
                      "status": "reauthorization_needed",
                      "instructions": f"{said} {T.link_instructions}"}
    assert _refreshed(world) == [] and world.raw("active")["refresh_token"] == "rt-theirs"


# ── An erased sign-in stays erased ───────────────────────────────────────────

@pytest.mark.parametrize("left", ["oauth_token.json", "oauth_token.staged.json"])
def test_a_sign_in_file_an_erase_could_not_delete_is_never_used_again(
        server_world, world, monkeypatch, left):
    """Erase everything cannot delete one sign-in file and reports the
    erase incomplete. 0.18.2's files carried no erase count, so the next
    session put the stored sign-in back into service, or confirmed the
    waiting one. Now each file records the count it was written under, the
    erase raises it first, and the file is never read as a sign-in again."""
    server_world.warm()
    world.stage("rt-waiting")
    real = erasure._remove

    def cannot_delete(path):
        if path.name == left:
            raise PermissionError(13, "Permission denied")
        real(path)
    monkeypatch.setattr(erasure, "_remove", cannot_delete)

    out = json.loads(server.erase_gmail())

    assert out == {"erasure": "incomplete",
                   "report": f"{T.erase_incomplete.format(items=left + ' (Permission denied)')} {NOTE}"}
    assert (world.dir / left).exists() and world.store.epoch() == 1
    asked = len(world.google.refreshes)
    server_world.restart()                          # the next session
    with pytest.raises(NotConnected) as refused:
        server.list_send_as()
    assert str(refused.value) == T.require_not_connected
    assert _collect()["promoted"] is False
    assert len(world.google.refreshes) == asked and not server_world.auth.in_service
    assert server_world.rest.method_calls == []


@pytest.mark.parametrize("tool", ["erase_gmail", "erase_gmail_data"])
def test_an_erase_waits_for_a_sign_in_step_in_another_session(server_world, world, tool):
    """Another session is in the middle of a sign-in step (it holds the
    sign-in lock for the time of a Google answer). 0.18.2's erase tried the
    lock once, erased nothing and reported the erase incomplete. Now it
    waits up to 5 seconds, and here the step ends within that."""
    assert erasure.ERASE_LOCK_WAIT_S == 5.0
    server_world.warm()
    (world.dir / "saved" / "invoice.pdf").write_bytes(b"%PDF")      # a saved attachment
    held, let_go = threading.Event(), threading.Event()

    def a_sign_in_step():
        with collect_lock(world.dir) as mine:
            assert mine
            held.set()
            let_go.wait(10)
    other = threading.Thread(target=a_sign_in_step, daemon=True)
    other.start()
    assert held.wait(10)
    threading.Timer(0.3, let_go.set).start()

    out = json.loads(getattr(server, tool)())
    other.join(10)

    assert out["erasure"] == "complete", out["report"]
    assert not (world.dir / "saved").exists()


def test_an_erase_that_outwaits_nothing_reports_what_is_in_the_way(server_world, world,
                                                                   monkeypatch):
    """The step in the other session lasts longer than the erase waits:
    nothing is erased, and the report says a sign-in step is running."""
    monkeypatch.setattr(erasure, "ERASE_LOCK_WAIT_S", 0.1)
    server_world.warm()
    before = world.files()
    with collect_lock(world.dir) as held:
        out = json.loads(server.erase_gmail())
    assert held and out == {"erasure": "incomplete", "report": T.erase_busy}
    assert {name: data for name, data in world.files().items()
            if name != sent_log.SENDS_LOCK_NAME} == before
    assert world.store.epoch() == 0 and _served()


def test_an_erase_that_cannot_raise_the_erase_count_says_what_that_means(
        server_world, world, monkeypatch):
    """The first step of Erase everything is to raise the erase count, and
    here the disk refuses the write. 0.18.2 said "Nothing was deleted" and
    no more. That count may have been written before the error was raised,
    and a raised count already ends the sign-in, so the report now says
    both: no file was deleted, and the sign-in may have stopped working."""
    server_world.warm()
    before = world.files()

    def disk_full():
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(world.store, "bump_epoch", disk_full)

    out = json.loads(server.erase_gmail())

    assert out == {"erasure": "incomplete", "report": T.erase_epoch_failed}
    assert ("no file was deleted, but the current sign-in may already have stopped "
            "working here") in out["report"]
    assert {name: data for name, data in world.files().items()
            if name != sent_log.SENDS_LOCK_NAME} == before


@pytest.mark.parametrize("tool", ["erase_gmail", "erase_gmail_data"])
def test_the_report_of_an_erase_no_longer_lists_the_deleted_files(server_world, world, tool):
    """0.18.2 reported "Deleted attachments, saved, sent_log.json ...". The
    report now says what was done, and names a file only when it could not
    be deleted."""
    server_world.warm()
    (world.dir / "saved" / "invoice.pdf").write_bytes(b"%PDF")      # a saved attachment
    (world.dir / "sent_log.json").write_text("{}")

    out = json.loads(getattr(server, tool)())

    done = {"erase_gmail": T.erase_done, "erase_gmail_data": T.erase_data_done}[tool]
    assert out == {"erasure": "complete", "report": f"{done} {NOTE}"}
    assert "Deleted" not in out["report"]
    for name in ("saved/", "sent_log.json", "invoice.pdf"):
        assert name not in out["report"]
    assert not (world.dir / "saved").exists() and not (world.dir / "sent_log.json").exists()


# ── A sign-in replaced while this session runs ───────────────────────────────

@pytest.mark.parametrize("differs", ["address", "client"])
def test_a_session_whose_sign_in_was_replaced_by_another_sessions_stops_serving(
        server_world, world, differs):
    """The server is serving. A session configured for another account, or
    for another OAuth client, signs in, which replaces the stored sign-in.
    0.18.2 tried to take the new sign-in over, could not, and went on
    answering with the grant it had in memory, which was no longer the
    stored one. Now the server leaves service at its next call and names
    the other session's sign-in."""
    server_world.warm()
    if differs == "address":
        server_world.other_process(address=OTHER)
        said = T.other_session_address.format(address=OTHER, configured=OP)
    else:
        server_world.other_process(client=NEW_CLIENT)
        said = T.other_session_client
    assert world.connect("rt-theirs")["promoted"]

    with pytest.raises(NotConnected) as refused:
        server.list_send_as()

    assert str(refused.value) == said
    assert server_world.left == 1 and server._client is None
    assert server_world.rest.method_calls == []
    assert world.raw("active")["refresh_token"] == "rt-theirs"


def test_a_new_consent_made_in_another_session_is_taken_over_in_place(server_world, world):
    """The other side of the test above, and as 0.18.2 had it: the user
    signs in again from another session of the same configuration, and the
    server moves to the new sign-in where it stands. It never leaves
    service, and only the Gmail API client, which carries the grant, is
    built again."""
    server_world.warm()
    kept = (server._att, server._log, server._google)
    server_world.other_process()
    assert world.connect("rt-2")["promoted"]

    assert _served()

    assert server_world.auth.active_refresh_token == "rt-2"
    assert server_world.left == 0 and len(server_world.rest_builds) == 2
    assert (server._att, server._log, server._google) == kept


# ── A sign-in file that cannot be read for a moment ──────────────────────────

@pytest.mark.parametrize("step", ["setup_gmail", "gmail_auth_collect", "list_send_as"])
def test_a_sign_in_file_that_cannot_be_read_stops_the_step_and_names_the_erase(
        server_world, world, step):
    """The stored sign-in is there and cannot be read. 0.18.2 read that as
    "no sign-in": setup handed over a link over a sign-in that was fine, and
    a tool said "not authenticated". Now setup, collect and the first call
    of a session stop, and the message names what to do if it stays so."""
    world.active("rt-1")
    with world.unreadable("active"):
        with pytest.raises(SignInUnreadable) as fault:
            getattr(server, step)()
        assert call_error(step, {}) == f"Error executing tool {step}: {T.read_fault}"

    assert str(fault.value) == T.read_fault and "erase_gmail" in T.read_fault
    assert _nothing_made(world) and _refreshed(world) == []
    assert world.raw("active")["refresh_token"] == "rt-1"
    assert _served()                                # readable again: nothing was lost


def test_a_read_fault_on_the_stored_sign_in_does_not_stop_a_server_in_service(server_world,
                                                                              world):
    """The other side of the test above, and as 0.18.2 had it: a server in
    service has just seen that its erase count is the stored one, so it
    goes on serving while `oauth_token.json` cannot be read."""
    server_world.warm()
    with world.unreadable("active"):
        assert _served()
    assert server_world.left == 0 and _refreshed(world) == ["rt-1"]


def test_a_read_fault_on_the_erase_count_fails_that_call_only(server_world, world):
    """The erase count is what an erase raises, so a call that cannot read
    it is not served: it could be on an erased grant. 0.18.2 dropped its
    grant at such a call and brought the stored sign-in into service again
    at the next one, with a refresh. Now the grant stays in memory, and the
    next call, which can read the count, is served without a refresh."""
    server_world.warm()
    with world.unreadable("epoch"):
        with pytest.raises(SignInUnreadable) as fault:
            server.list_send_as()
    assert str(fault.value) == T.read_fault and server_world.rest.method_calls == []
    assert server_world.auth.in_service and server_world.left == 0

    assert _served()
    assert _refreshed(world) == ["rt-1"] and world.casa.mints == []


# ── A finished sign-in Google cannot verify ──────────────────────────────────

def test_a_sign_in_google_cannot_verify_is_dropped_after_five_minutes(server_world, world):
    """The user finished a sign-in, and Gmail cannot say whose it is.
    0.18.2 kept it waiting for good, and setup answered `retry_later` every
    time. Now it is kept for five minutes; after that the collect says it
    was dropped, and setup hands over a link."""
    world.google.identity_down = True
    world.stage("rt-waiting", age=299)
    assert _collect() == {"status": "retry_later", "promoted": False,
                          "messages": [T.stage_retry]}
    assert _setup() == {"auth_url": None, "status": "retry_later",
                        "instructions": T.setup_waiting}
    assert "rt-waiting" in world.held() and _nothing_made(world)

    world.stage("rt-waiting", age=301)
    out = _collect()

    assert T.dropped in out["messages"] and out["promoted"] is False
    assert "within five minutes" in T.dropped and T.dropped.endswith(CHECK_WITH_SETUP)
    assert "rt-waiting" not in world.held()
    assert _setup()["auth_url"] == "casa-cap-%032x" % 1


def test_a_sign_in_google_names_no_account_for_is_dropped_at_once(server_world, world):
    """Gmail answers, and names no address. 0.18.2 kept such a sign-in
    waiting like one it could not reach Google for. It is a sign-in for
    nobody, so it is dropped at the first collect."""
    world.google.withholds_account = True
    world.stage("rt-waiting")

    out = _collect()

    assert out == {"status": "ok", "promoted": False, "messages": [T.no_account]}
    assert "rt-waiting" not in world.held() and not server_world.auth.in_service


# ── Links ────────────────────────────────────────────────────────────────────

def test_every_setup_that_needs_a_link_makes_a_fresh_one(server_world, world):
    """Setup is run twice with no sign-in stored (Casa may run it more than
    once, and the user may ask again). 0.18.2 answered the second with
    `already_pending` and no link, for the 30 minutes the first link lived,
    also when that link had never reached the user. Now each run hands over
    a link."""
    first, second = _setup(), _setup()

    assert first == {"auth_url": "casa-cap-%032x" % 1, "redirect_uri": world.casa.redirect_uri,
                     "instructions": T.link_instructions}
    assert second == {"auth_url": "casa-cap-%032x" % 2, "redirect_uri": world.casa.redirect_uri,
                      "instructions": T.link_instructions}
    assert len(world.casa.mints) == 2 and len(world.casa.broker.deposits) == 2
    assert world.casa.mints[0][0] != world.casa.mints[1][0]
    assert "already_pending" not in json.dumps([first, second])


def test_of_two_links_the_newer_sign_in_is_the_one_kept(server_world, world):
    """Two links are out, and the user signs in through both, the older one
    first. The sign-in made through the newer link is the one connected;
    the older link is discarded without its code being exchanged, and the
    collect says so."""
    _setup(), _setup()
    _the_user_signs_in(world, "rt-older", link=0)
    _the_user_signs_in(world, "rt-newer", link=1)

    out = _collect()

    assert out == {"status": "ok", "promoted": True,
                   "messages": [T.connected.format(account=OP), T.superseded]}
    assert world.raw("active")["refresh_token"] == "rt-newer"
    assert [code for code, _client in world.google.exchanges] == ["code-rt-newer"]
    assert "rt-older" not in world.held() and _served()
    assert server_world.auth.active_refresh_token == "rt-newer"


def test_a_link_left_unused_is_discarded_once_a_newer_one_has_connected(server_world, world):
    """Two links are out and the user opens the newer one. The older link
    is settled at Casa with it, so it cannot replace the sign-in later."""
    _setup(), _setup()
    older = state_hash(world.casa.mints[0][0])
    _the_user_signs_in(world, "rt-newer")

    out = _collect()

    assert out["promoted"] and out["messages"] == [T.connected.format(account=OP), T.superseded]
    assert older in world.casa.acked


def test_setup_makes_no_link_over_a_sign_in_another_session_completed_meanwhile(server_world,
                                                                                world):
    """Setup reads that nothing is stored and decides on a link. Before it
    has the lock, another session completes a sign-in. 0.18.2 made the link
    all the same: a second sign-in for the user to complete, over a working
    one. Now setup reads again under the lock and answers for what is there."""
    server_world.other_process()                    # from here on `world.connect` is its doing
    # The server's second try for the lock is the one before the link (the
    # first is its check's recovery).
    with world.interleave("lock", lambda: world.connect("rt-theirs"), nth=2):
        result = _setup()

    assert result == {"auth_url": None, "status": "already_connected", "account": OP,
                      "instructions": T.setup_already_connected.format(account=OP)}
    assert _nothing_made(world)
    assert server_world.auth.active_refresh_token == "rt-theirs" and _served()


def test_setup_answers_retry_later_while_another_session_holds_the_lock_before_the_link(
        server_world, world, short_wait):
    """The other side of the test above. A link is made under the sign-in
    lock, so when another session holds that lock for the whole wait (20
    seconds) no link is made, and the answer says to try again."""
    assert LOCK_WAIT_S == 20.0
    server_world.warm()
    world.google.kill("rt-1")
    with collect_lock(world.dir) as held:
        result = _setup()

    assert held and result == {"auth_url": None, "status": "retry_later", "instructions": T.busy}
    assert _nothing_made(world)


# ── The configured address ───────────────────────────────────────────────────

def test_an_address_configured_with_spaces_and_capitals_signs_in(server_world, world):
    """`GMAIL_USER_EMAIL` is set with spaces around it and in capitals.
    0.18.2 compared it, spaces and all, with the address Google verified,
    so the sign-in was refused as made by the wrong account. Now the
    configured address is stripped and lower-cased before anything is
    compared, and that is the address stored and reported."""
    server_world.restart(address="  Operator@Example.COM ")
    assert server_world.auth.subject_email == OP

    assert _setup()["auth_url"] == "casa-cap-%032x" % 1
    _the_user_signs_in(world, "rt-new")
    out = _collect()

    assert out == {"status": "ok", "promoted": True,
                   "messages": ["Gmail connected as operator@example.com."]}
    assert world.raw("active")["account"] == OP and world.raw("active")["owner"]["address"] == OP
    assert _served()
    assert _setup()["account"] == OP


# ── What a collect says ──────────────────────────────────────────────────────

def test_a_rejected_sign_in_says_why_and_points_at_setup_to_check_the_connection(server_world,
                                                                                 world):
    """The user signed in with another Google account. 0.18.2 ended its
    sentence "Please retry with the right account", also when an earlier
    sign-in was still working. Now it says why this attempt was not
    connected and sends the agent to setup, which says whether another
    sign-in is needed at all."""
    server_world.warm()
    world.attempt("rt-jo", account=JO)

    out = _collect()

    assert out == {"status": "ok", "promoted": False,
                   "messages": [T.wrong_account.format(account=JO, configured=OP)]}
    assert out["messages"][0] == (
        f"That sign-in was made by {JO}, but this plugin was configured for {OP} when it was "
        f"checked, so it was not connected. {CHECK_WITH_SETUP}")
    assert "rt-jo" not in world.held() and world.google.works("rt-jo")      # deleted here, not revoked
    assert _served() and server_world.auth.active_refresh_token == "rt-1"


def test_a_link_casa_has_no_mint_time_for_is_not_connected(server_world, world):
    """0.18.2 stored such a sign-in as the oldest there could be, so any
    older link looked newer and could replace it. Now it is never stored:
    the link is settled at Casa and the collect says why. (Casa 0.397.0
    records the time for every link, which is why it is the minimum.)"""
    h = world.attempt("rt-undated", minted_ts=None)

    out = _collect()

    assert out == {"status": "ok", "promoted": False, "messages": [T.no_mint_time]}
    assert T.no_mint_time == ("That Gmail sign-in could not be completed: Casa did not record "
                              f"when its link was made. {CHECK_WITH_SETUP}")
    assert world.casa.acked == [h] and world.google.exchanges == []
    assert "rt-undated" not in world.held() and not server_world.auth.in_service


def test_the_gate_says_run_setup_and_what_setup_will_do(server_world, world):
    """The sentence every Gmail tool gives with no sign-in. 0.18.2: "Gmail
    is not authenticated. Call setup_gmail ...". The wording is the one the
    other Casa plugins for Google use."""
    assert call_error("list_send_as", {}) == (
        "Error executing tool list_send_as: Gmail is not authenticated. Run setup_gmail: it "
        "hands over a sign-in link, or says what is in the way. After access is granted I'll "
        "be notified and will finish with gmail_auth_collect.")
    assert call("setup_gmail", {})["instructions"] == T.link_instructions
