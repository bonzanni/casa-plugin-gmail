"""What the setup tool answers, and when it hands over a sign-in link.

Setup decides from what is stored: nothing, a sign-in of this session
(working, lacking a permission, dead, or one Google cannot be asked about),
or a sign-in another session made. Any other process can change what is
stored while setup decides, and a link handed over on a decision that is no
longer true is a second sign-in for the user to complete, over one that
works. So setup reads the stored sign-in again under the sign-in lock
immediately before it makes a link, makes the link under that same lock,
and starts over from what it read when anything changed.

Every test asserts the whole answer, how many links were made and handed to
Casa, and what Google was asked. Where the order of two processes' steps
matters the test states it: `world.interleave(point, run)` runs another
process's whole operation when setup reaches the named point.
"""
import contextlib
import json
import urllib.parse
from pathlib import Path

import pytest

from casa_google_signin import service as service_module
from casa_google_signin.auth import AUTH_URI
from casa_google_signin.errors import CallbackUnavailable, NotConnected, SignInUnreadable
from casa_google_signin.locks import collect_lock, held
from casa_google_signin.records import Owner
from casa_google_signin.service import RECOVERY_WAIT_S
from casa_google_signin.testing.example import EXAMPLE_CONFIG
from casa_google_signin.testing.fake_casa import state_hash
from casa_google_signin.token_store import ACTIVE_NAME, EPOCH_NAME, STAGED_NAME

OP = "operator@example.com"
JO = "jo@example.org"
CLIENT = "client-example"
SCOPES = EXAMPLE_CONFIG.scopes
T = EXAMPLE_CONFIG.texts

# Another session's owner key, by what differs from this one's.
THEIRS = {"address": Owner(JO, CLIENT), "client": Owner(OP, "client-other")}
THEIR_TEXT = {"address": T.other_session_address.format(address=JO, configured=OP),
              "client": T.other_session_client}


def google_says(status: int, error: str, description: str) -> str:
    """What the token endpoint answered a refresh, as it reaches a sentence."""
    return f"the token endpoint answered {status}: {error} — {description}"


DEAD = google_says(400, "invalid_grant", "Bad Request")
OUT_OF_REACH = "no answer from the token endpoint (Google's token endpoint could not be reached)"
REFUSED_CLIENT = google_says(401, "invalid_client", "Unauthorized")
REFUSED_SCOPE = google_says(400, "invalid_scope", "Bad Request")


@pytest.fixture
def world(signin_world):
    return signin_world


@pytest.fixture
def short_wait(monkeypatch):
    """A lock held elsewhere is given up on at once, not after 20 seconds."""
    monkeypatch.setattr(service_module, "RECOVERY_WAIT_S", 0.05)


# ── What an answer is ────────────────────────────────────────────────────────

def no_link(status: str, instructions: str, **more) -> dict:
    """An answer that hands over no link."""
    return {"auth_url": None, "status": status, **more, "instructions": instructions}


def link(world, said: str = "", *, n: int = 1, **more) -> dict:
    """An answer whose link was handed to Casa (the n-th link of the test):
    Casa's reference in place of the URL, and what was found said first."""
    return {"auth_url": "casa-cap-%032x" % n, "redirect_uri": world.casa.redirect_uri, **more,
            "instructions": f"{said} {T.link_instructions}" if said else T.link_instructions}


def not_handed_over(world, said: str = "") -> dict:
    """An answer whose link was made and refused by Casa as "slot_taken"."""
    told = T.setup_link_not_handed_over.format(code="slot_taken")
    return {"auth_url": None, "status": "link_not_handed_over",
            "redirect_uri": world.casa.redirect_uri,
            "instructions": f"{told} {said}" if said else told}


def already_connected(account: str = OP) -> dict:
    return no_link("already_connected", T.setup_already_connected.format(account=account),
                   account=account)


def made(world) -> int:
    """How many links were made at Casa."""
    return len(world.casa.mints)


def handed_over(world) -> int:
    """How many links reached Casa's broker."""
    return len(world.casa.broker.deposits)


def nothing_made(world) -> bool:
    return made(world) == 0 and handed_over(world) == 0


def refreshed(world, since: int = 0) -> list[str]:
    return [token for token, _client in world.google.refreshes[since:]]


def asked(world) -> int:
    return len(world.google.refreshes)


def lock_is_free(world) -> bool:
    if held(world.dir):
        return False
    with collect_lock(world.dir) as mine:
        return mine


def serving(world, token: str = "rt-A", **record):
    """The session under test, in service on a stored sign-in of its own."""
    world.active(token, **record)
    service = world.service()
    assert service.check() == "none" and service.in_service
    assert service.auth.active_refresh_token == token
    return service


def another_process(world):
    """A second process of the same session, on the same data directory:
    from here on `world.connect`, `world.active` and `world.stage` are its
    doing. Returns the session under test's own service."""
    service = world.service()
    world.restart()
    return service


class Meanwhile:
    """What other processes do during one setup of the session under test.

    `at_lock(n, operation)` runs `operation` at the moment that session
    itself tries the sign-in lock for the n-th time, before it has it. The
    other processes' own attempts on the lock are not counted.
    """

    def __init__(self, world):
        self._world = world
        self._others = 0
        self._blocks = contextlib.ExitStack()

    def _own(self, *args, **kwargs) -> bool:
        return not self._others

    def at_lock(self, nth: int, operation) -> "Meanwhile":
        def run():
            self._others += 1
            try:
                return operation()
            finally:
                self._others -= 1
        self._blocks.enter_context(self._world.interleave("lock", run, nth=nth, when=self._own))
        return self

    def __enter__(self) -> "Meanwhile":
        return self

    def __exit__(self, *exc) -> bool:
        return self._blocks.__exit__(*exc)


def fails_from(world, point: str, slot: str, stack, nth: int = 1):
    """From the `nth` time `point` is reached, reading the sign-in file
    `slot` fails, until `stack` closes."""
    return world.interleave(point, lambda: stack.enter_context(world.unreadable(slot)), nth=nth)


def failing_hook():
    raise RuntimeError("runtime not rebuilt")


# ── Nothing is stored: a link, and no status ─────────────────────────────────

def test_with_nothing_stored_setup_hands_a_link_to_casa_and_gives_no_status(world):
    service = world.service()
    result = service.setup()

    assert result == link(world)                          # no "status" key at all
    (state, meta), = world.casa.mints
    assert meta == {"kind": "example-oauth", "v": 2, "epoch": 0,
                    "owner": {"address": OP, "client": CLIENT}}
    (slot, url, label, caption), = world.casa.broker.deposits
    assert slot == "auth_url" and label == T.link_label and caption == T.link_caption
    assert url.startswith(AUTH_URI + "?")
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert query["state"] == state and query["redirect_uri"] == world.casa.redirect_uri
    # The URL goes to Casa only: the answer carries Casa's reference.
    assert url not in json.dumps(result) and state not in json.dumps(result)
    assert world.google.refreshes == [] and not service.in_service
    assert set(world.files()) == {"collect.lock"} and lock_is_free(world)


def test_every_setup_that_needs_a_link_makes_a_new_one(world):
    """No link is remembered between two calls: the second call makes its
    own, whether or not the first was used."""
    service = world.service()
    assert service.setup() == link(world, n=1)
    assert service.setup() == link(world, n=2)
    (first, _), (second, _) = world.casa.mints
    assert first != second and handed_over(world) == 2
    assert len(world.casa.waiting()) == 2


def test_the_link_is_made_under_the_lock_and_handed_over_without_it(world):
    """Reading again and making the link are local and happen under the
    lock, the epoch the link carries included. Handing it to Casa can take
    seconds, and every other process's calls would wait on it."""
    seen = {}
    with world.interleave("epoch", lambda: seen.update(epoch=held(world.dir))), \
            world.interleave("mint", lambda: seen.update(mint=held(world.dir))), \
            world.interleave("deposit", lambda: seen.update(deposit=held(world.dir),
                                                            free=lock_is_free(world))):
        assert world.service().setup() == link(world)
    assert seen == {"epoch": True, "mint": True, "deposit": False, "free": True}


def test_a_sign_in_completed_while_the_link_is_handed_over_still_gets_the_link(world):
    """After the lock is released nothing is read again. The link made is
    the newest one; if it is used it replaces that sign-in."""
    service = another_process(world)
    with world.interleave("deposit", lambda: world.connect("rt-new")):
        assert service.setup() == link(world)
    assert made(world) == 1 and handed_over(world) == 1
    assert world.raw("active")["refresh_token"] == "rt-new"


def test_setup_makes_the_data_directory_and_a_later_erase_ends_its_link(world):
    """An erase of a directory that does not exist raises no epoch. Setup
    never makes a link without the directory: taking the lock creates it,
    so an erase after the link was made finds it, raises the epoch, and the
    link no longer connects."""
    assert not world.dir.exists()
    assert world.erase()["report"] == T.nothing_held and not world.dir.exists()

    assert world.service().setup() == link(world)
    (state, meta), = world.casa.mints
    assert world.dir.is_dir() and meta["epoch"] == 0

    assert world.erase()["erasure"] == "complete" and world.raw("epoch") == 1
    flow = state_hash(state)
    world.google.code(f"code-{flow}", "rt-late", OP, SCOPES)
    world.casa.redirect(flow, [["code", f"code-{flow}"]])
    answer = world.collect()
    assert answer["promoted"] is False and answer["messages"] == [T.old_sign_in]
    assert world.google.exchanges == [] and world.casa.acked == [flow]


# ── Another session's sign-in: named first, never asked about ────────────────

@pytest.mark.parametrize("differs", ["address", "client"])
def test_setup_never_probes_another_sessions_sign_in(world, differs):
    """The stored sign-in was made by a session configured for another
    address or OAuth client. This client's answer would say nothing about
    it, so Google is not asked; the answer names it before anything else
    and hands over a link, which replaces it if it is used."""
    world.active("rt-theirs", owner=THEIRS[differs])
    service, stored = world.service(), world.files()[ACTIVE_NAME]

    result = service.setup()

    assert result == link(world, THEIR_TEXT[differs], status="reauthorization_needed")
    assert world.google.refreshes == []
    assert world.files()[ACTIVE_NAME] == stored and not service.in_service
    (_state, meta), = world.casa.mints
    assert meta["owner"] == {"address": OP, "client": CLIENT}      # the link is this session's


@pytest.mark.parametrize("differs", ["address", "client"])
def test_another_sessions_sign_in_is_named_before_a_failed_check_is_reported(world, differs,
                                                                           monkeypatch):
    """As at the gate: the sentence that says what to do about another
    session's sign-in comes before "could not check just now"."""
    world.active("rt-theirs", owner=THEIRS[differs])

    def broken(auth, cb, wait=0.0):
        raise RuntimeError("the spool is gone")
    monkeypatch.setattr(service_module, "recover", broken)

    assert world.service().setup() == link(world, THEIR_TEXT[differs],
                                           status="reauthorization_needed")
    assert world.google.refreshes == []


def test_a_record_the_probe_calls_another_sessions_is_never_called_dead(world, monkeypatch):
    """The probe refuses another session's record on its own. Whatever it
    refuses that way is named as such, with a link, never reported as a
    dead sign-in."""
    service = serving(world)
    monkeypatch.setattr(service, "probe", lambda cred: ("other_session", THEIR_TEXT["client"]))
    assert service.setup() == link(world, THEIR_TEXT["client"], status="reauthorization_needed")


# ── No link while the check could not tell, or a sign-in is waiting ──────────

def test_setup_makes_no_link_while_another_process_holds_the_lock(world, short_wait):
    """The holder may be connecting a good sign-in right now."""
    world.active("rt-A")
    with collect_lock(world.dir):
        result = world.service().setup()
    assert result == no_link("retry_later", T.setup_check_busy)
    assert nothing_made(world) and world.google.refreshes == []


def test_setup_makes_no_link_when_the_check_failed(world, monkeypatch):
    world.active("rt-A")

    def broken(auth, cb, wait=0.0):
        raise RuntimeError("the spool is gone")
    monkeypatch.setattr(service_module, "recover", broken)
    assert world.service().setup() == no_link("retry_later", T.setup_check_error)
    assert nothing_made(world) and world.google.refreshes == []


def test_setup_makes_no_link_while_a_finished_sign_in_is_waiting(world):
    """A completed sign-in sits in the stage and Google cannot confirm it
    just now. Nothing shows that another one is needed."""
    world.stage("rt-staged")
    world.google.identity_down = True
    result = world.service().setup()
    assert result == no_link("retry_later", T.setup_waiting)
    assert nothing_made(world) and STAGED_NAME in world.files()


def test_a_waiting_sign_in_holds_back_a_process_in_service_too(world):
    """A process in service runs no recovery, and the grant it serves may be
    the one the waiting sign-in replaces: the stored one is not even asked
    about."""
    service = serving(world)
    world.stage("rt-staged")
    before = asked(world)
    assert service.setup() == no_link("retry_later", T.setup_waiting)
    assert nothing_made(world) and refreshed(world, before) == []


def test_another_sessions_waiting_sign_in_does_not_hold_setup_back(world):
    """A stage another session made is that session's to settle."""
    mine = world.auth
    world.configure(JO, "client-other")
    world.stage("rt-theirs")
    world.google.identity_down = True
    assert world.service(mine).setup() == link(world)
    assert STAGED_NAME in world.files() and world.google.refreshes == []


@pytest.mark.parametrize("differs", ["address", "client"])
def test_a_waiting_sign_in_of_this_session_is_said_over_another_sessions_stored_one(
        world, differs, monkeypatch):
    """Another session's sign-in is stored, and this session's own finished
    sign-in waits in the stage. A link would be a third sign-in; the one
    that waits replaces the stored one once it is confirmed. Nothing
    changed while setup decided, so the answer says what is waiting, and
    the lock that covers the link is taken once."""
    world.stage("rt-mine")
    world.google.identity_down = True
    world.active("rt-theirs", owner=THEIRS[differs])
    service, files = world.service(), world.files()
    waits = []
    real = service_module.collect_lock

    def watched(data_dir, wait=0.0):
        waits.append(wait)
        return real(data_dir, wait)
    monkeypatch.setattr(service_module, "collect_lock", watched)

    result = service.setup()

    assert result == no_link("retry_later", T.setup_waiting)
    assert nothing_made(world)
    assert refreshed(world) == ["rt-mine"]        # the recovery's try at the waiting one
    assert waits == [RECOVERY_WAIT_S]
    assert world.files() == files and not service.in_service and lock_is_free(world)


# ── A sign-in of this session: what Google says about it ─────────────────────

def test_a_sign_in_google_cannot_be_asked_about_gets_no_link(world):
    """Not knowing is never a reason to sign in again."""
    service = serving(world)
    world.google.unreachable("rt-A")
    files, before = world.files(), asked(world)

    result = service.setup()

    assert result == no_link(
        "retry_later", T.setup_retryable.format(account=OP, detail=OUT_OF_REACH), account=OP)
    assert nothing_made(world) and refreshed(world, before) == ["rt-A"]
    assert world.files() == files and service.in_service


def test_a_refused_oauth_client_is_a_configuration_error_and_gets_no_link(world):
    """Google refused the client, not the grant: a new sign-in would fail
    at its exchange for the same reason."""
    service = serving(world)
    world.google.refused_clients.add(CLIENT)
    files, before = world.files(), asked(world)

    result = service.setup()

    assert result == no_link(
        "configuration_error", T.setup_configuration.format(account=OP, detail=REFUSED_CLIENT),
        account=OP)
    assert nothing_made(world) and refreshed(world, before) == ["rt-A"]
    assert world.files() == files and service.in_service


@pytest.mark.parametrize("recorded, at_google, lacking", [
    (SCOPES, SCOPES[:-1], []),
    (SCOPES[:-1], SCOPES[:1], ["example"]),
], ids=["the-record-names-every-permission", "the-record-lacks-one-too"])
def test_a_refresh_google_refuses_for_its_scopes_gets_a_link_for_a_new_consent(
        world, recorded, at_google, lacking):
    """Google answers invalid_scope: a new consent fixes it. Google does not
    say which permission it refused, so only what the recorded grant lacks
    is named, and Google's own words are kept."""
    service = serving(world, scopes=recorded)
    world.google.grants["rt-A"].scopes = at_google
    stored, before = world.files()[ACTIVE_NAME], asked(world)

    result = service.setup()

    named = f" ({', '.join(lacking)})" if lacking else ""
    assert result == link(world, T.setup_scope_refused.format(detail=REFUSED_SCOPE, named=named),
                          status="permissions_update_needed", missing_permissions=lacking)
    assert made(world) == 1 and refreshed(world, before) == ["rt-A"]
    assert world.files()[ACTIVE_NAME] == stored            # kept as it is


def test_a_sign_in_google_calls_dead_gets_a_link_and_is_not_removed_by_setup(world):
    """Setup removes nothing: the stored record goes when its own session's
    recovery hears the same answer, or when the new sign-in replaces it."""
    service = serving(world)
    world.google.kill("rt-A")
    stored, before = world.files()[ACTIVE_NAME], asked(world)

    result = service.setup()

    assert result == link(world, T.setup_dead.format(detail=DEAD), status="reauthorization_needed")
    assert made(world) == 1 and refreshed(world, before) == ["rt-A"]
    assert world.files()[ACTIVE_NAME] == stored and world.leaves == []


GRANT_REFUSED = {"error": "invalid_grant", "error_description": "Bad Request"}


@pytest.mark.parametrize("answer, status, a_link", [
    ((400, GRANT_REFUSED), "reauthorization_needed", True),
    ((401, {"error": "invalid_token"}), "reauthorization_needed", True),
    ((400, {"error": " Invalid_Grant "}), "configuration_error", False),
    ((401, {"error": "invalid_client"}), "configuration_error", False),
    ((400, {"error": "invalid_scope"}), "permissions_update_needed", True),
    ((400, {"error_description": "Bad Request"}), "retry_later", False),
    ((400, b"invalid_grant: Bad Request"), "retry_later", False),
    ((502, GRANT_REFUSED), "retry_later", False),
    ((429, GRANT_REFUSED), "retry_later", False),
    ((302, GRANT_REFUSED), "retry_later", False),
    (None, "retry_later", False),
    ((200, {"access_token": " ", "expires_in": 3600}), "retry_later", False),
], ids=["the-grant-refused", "the-token-refused", "a-code-that-only-resembles-it",
        "the-client-refused", "a-scope-refused", "a-refusal-that-names-no-code",
        "a-refusal-that-is-not-an-object", "a-failing-endpoint-naming-the-grant",
        "a-busy-endpoint-naming-the-grant", "a-redirect-naming-the-grant", "no-answer",
        "an-answer-without-a-token"])
def test_setup_decides_from_what_the_token_endpoint_answered(world, refresh_answered, answer,
                                                             status, a_link):
    """The status follows the token endpoint's own answer to the one refresh
    setup asks for, its status and its body. A link for a new sign-in is
    made only on a refusal that names the grant or a scope: a failing
    endpoint, a redirect or a body that names no code says nothing about
    the stored sign-in, whatever else it holds."""
    service = serving(world)
    files = world.files()
    posted = refresh_answered(answer)

    result = service.setup()

    assert result.get("status") == status
    if a_link:
        assert result["auth_url"] == "casa-cap-%032x" % 1
        assert made(world) == 1 and handed_over(world) == 1
    else:
        assert result["auth_url"] is None and nothing_made(world)
    assert posted and {form["refresh_token"] for form in posted} == {"rt-A"}
    assert world.files() == files and service.in_service and world.leaves == []


def test_a_dead_sign_in_a_starting_process_finds_is_gone_before_setup_decides(world):
    """The recovery of the check hears "dead" first and removes the record,
    so setup finds nothing stored and gives the plain link."""
    world.active("rt-A")
    world.google.kill("rt-A")
    service = world.service()
    assert service.setup() == link(world)
    assert refreshed(world) == ["rt-A"] and ACTIVE_NAME not in world.files()


def test_setup_asks_google_without_the_lock(world):
    service = serving(world)
    free = []
    with world.interleave("refresh", lambda: free.append(lock_is_free(world))):
        assert service.setup() == already_connected()
    assert free == [True]


# ── A sign-in that works: settled under the lock ─────────────────────────────

def test_a_working_sign_in_with_every_permission_is_already_connected(world):
    """A starting process: the check brings the sign-in into service, the
    probe asks Google once more, and nothing is made."""
    world.active("rt-A")
    service, files = world.service(), world.files()
    result = service.setup()
    assert result == already_connected()
    assert nothing_made(world) and refreshed(world) == ["rt-A", "rt-A"]
    assert service.in_service and service.auth.active_refresh_token == "rt-A"
    assert world.call() == "rt-A" and lock_is_free(world) and world.files() == files


def test_a_process_already_in_service_is_left_as_it_is(world):
    service = serving(world)
    live, before = service.auth.credentials, asked(world)
    assert service.setup() == already_connected()
    assert nothing_made(world) and refreshed(world, before) == ["rt-A"]     # the probe, once
    assert service.auth.credentials is live


def test_setup_brings_a_sign_in_the_check_could_not_into_service(world):
    """Google was out of reach when the check tried, and answers the probe:
    "connected" must be true of the tools, so the record goes into service
    before setup says so."""
    world.active("rt-A")
    world.google.unreachable("rt-A")
    service = world.service()
    with world.interleave("refresh", lambda: world.google.unreachable("rt-A", down=False), nth=2):
        result = service.setup()
    assert result == already_connected()
    assert service.in_service and world.call() == "rt-A" and nothing_made(world)


def test_a_stored_address_in_other_letter_case_is_this_sessions(world):
    """Stored addresses are compared stripped and lower-cased; the answer
    names the address that way."""
    world.active("rt-A", account="Operator@Example.COM", owner=Owner("Operator@Example.COM", CLIENT))
    assert world.raw("active")["account"] == "Operator@Example.COM"
    assert world.service().setup() == already_connected(OP)
    assert nothing_made(world)


def test_a_working_sign_in_that_lacks_a_permission_gets_a_link_for_it(world):
    world.active("rt-A", scopes=SCOPES[:-1])
    service, stored = world.service(), world.files()[ACTIVE_NAME]

    result = service.setup()

    assert result == link(world, T.setup_permissions.format(names="example"),
                          status="permissions_update_needed", missing_permissions=["example"])
    assert made(world) == 1 and handed_over(world) == 1
    assert service.in_service and world.files()[ACTIVE_NAME] == stored


def test_a_sign_in_that_cannot_be_brought_into_service_is_unavailable(world):
    """Google confirms it and the plugin's own runtime cannot be built on
    it: not connected, and not a reason for a new sign-in either."""
    world.active("rt-A")
    service, files = world.service(), world.files()
    service.auth.on_activate = failing_hook

    result = service.setup()

    assert result == no_link(
        "unavailable", T.setup_not_in_service.format(account=OP, detail="runtime not rebuilt"),
        account=OP)
    assert nothing_made(world) and not service.in_service
    assert world.files() == files and lock_is_free(world)


def test_a_busy_lock_while_settling_makes_no_link(world, short_wait):
    """Another process holds the lock for the whole wait: whatever is in
    service stays, and nothing is said about a record nobody could read
    again."""
    service = serving(world)
    before = asked(world)
    with collect_lock(world.dir):
        result = service.setup()
    assert result == no_link("retry_later", T.busy)
    assert nothing_made(world) and refreshed(world, before) == ["rt-A"]
    assert service.in_service


# ── Before a link is made: the lock, and the stored sign-in read again ───────

@pytest.mark.parametrize("stored", ["dead", "another-sessions"])
def test_a_busy_lock_before_the_link_is_made_makes_no_link(world, short_wait, stored):
    """The decision to hand over a link is taken; the lock that covers
    reading again and making it is held elsewhere for the whole wait."""
    if stored == "dead":
        service = serving(world)
        world.google.kill("rt-A")
    else:
        world.active("rt-theirs", owner=THEIRS["address"])
        service = world.service()
    with collect_lock(world.dir):
        result = service.setup()
    assert result == no_link("retry_later", T.busy)
    assert nothing_made(world)


@pytest.mark.parametrize("stored", ["nothing", "dead", "another-sessions"])
def test_setup_waits_for_the_lock_before_it_makes_a_link(world, monkeypatch, stored):
    """Another process holds the lock for a Google answer or two: a collect,
    a recovery, a running server moving to a replaced sign-in. Setup waits
    for it as long as a recovery does. Giving up at once would answer
    "busy" for a moment's hold and send the user away for nothing."""
    if stored == "dead":
        service = serving(world)
        world.google.kill("rt-A")
        said = dict(said=T.setup_dead.format(detail=DEAD), status="reauthorization_needed")
    elif stored == "another-sessions":
        world.active("rt-theirs", owner=THEIRS["address"])
        service = world.service()
        said = dict(said=THEIR_TEXT["address"], status="reauthorization_needed")
    else:
        service, said = world.service(), {}
    waits = []
    real = service_module.collect_lock

    def watched(data_dir, wait=0.0):
        waits.append(wait)
        return real(data_dir, wait)
    monkeypatch.setattr(service_module, "collect_lock", watched)

    assert service.setup() == link(world, **said)
    assert waits == [RECOVERY_WAIT_S] and RECOVERY_WAIT_S == 20.0
    assert made(world) == 1 and lock_is_free(world)


def test_a_closed_callback_route_makes_no_link_and_is_unavailable(world):
    world.casa.close_route()
    with pytest.raises(CallbackUnavailable) as closed:
        world.cb.resolve()
    result = world.service().setup()
    assert result == no_link("unavailable", T.setup_callback_closed.format(detail=closed.value))
    assert nothing_made(world) and lock_is_free(world)


@pytest.mark.parametrize("sequence", ["absent_then_signed_in", "dead_then_replaced",
                                      "other_session_then_own"])
def test_setup_never_mints_over_a_sign_in_completed_meanwhile(world, sequence):
    """Setup reads what is stored and decides that a link is needed. Before
    it holds the lock, another process of this session completes a sign-in.
    No link is made over it: setup starts over from the record it read
    under the lock, and answers for that one."""
    if sequence == "absent_then_signed_in":
        service, nth = world.service(), 2                 # the check's recovery, then this
    elif sequence == "dead_then_replaced":
        service, nth = serving(world, "rt-old"), 1        # in service: the check takes no lock
        world.google.kill("rt-old")
    else:
        world.active("rt-theirs", owner=THEIRS["address"])
        service, nth = world.service(), 2
    world.restart()                                       # the other process, from here on

    with Meanwhile(world).at_lock(nth, lambda: world.connect("rt-new")):
        result = service.setup()

    assert result == already_connected()
    assert nothing_made(world)
    assert world.raw("active")["refresh_token"] == "rt-new"
    assert service.in_service and world.call(service.auth) == "rt-new"
    assert lock_is_free(world)


def test_setup_answers_for_the_record_of_its_second_restart(world):
    """The stored sign-in changes twice while setup decides: it starts over
    twice and answers for what it read the second time."""
    service = another_process(world)
    with Meanwhile(world).at_lock(2, lambda: world.connect("rt-1")) \
                         .at_lock(3, lambda: world.connect("rt-2")):
        result = service.setup()
    assert result == already_connected()
    assert nothing_made(world) and world.call(service.auth) == "rt-2"


def test_setup_gives_up_after_two_restarts(world):
    """A third change: setup stops there, brings nothing into service and
    makes no link."""
    service = another_process(world)
    with Meanwhile(world).at_lock(2, lambda: world.connect("rt-1")) \
                         .at_lock(3, lambda: world.connect("rt-2")) \
                         .at_lock(4, lambda: world.connect("rt-3")):
        result = service.setup()
    assert result == no_link("retry_later", T.changed)
    assert nothing_made(world) and not service.in_service
    assert world.raw("active")["refresh_token"] == "rt-3" and lock_is_free(world)


def test_setup_mints_no_permissions_link_after_the_permissions_were_granted(world):
    """Setup settles a sign-in that lacks a permission and decides to ask
    for it. Before it holds the lock again, another process stores the same
    refresh token with every permission. The token alone would look
    unchanged; the record is not, and no link is made."""
    world.active("rt-A", scopes=SCOPES[:-1])
    service = another_process(world)

    # The check's recovery, settle, and then the lock before the link.
    with Meanwhile(world).at_lock(3, lambda: world.active("rt-A", scopes=SCOPES)):
        result = service.setup()

    assert result == already_connected()
    assert nothing_made(world)
    assert service.auth.active_scopes == SCOPES and world.call(service.auth) == "rt-A"


SAME_INSTANT = 1800000500.0


@pytest.mark.parametrize("meanwhile", ["while-google-is-asked", "before-the-link"])
def test_setup_says_connected_only_with_every_permission_in_service_here(world, meanwhile):
    """Two sign-ins of one session can carry the same mint time and the
    same refresh token and differ only in what was granted. This process
    serves the first, which lacks a permission. While its setup decides,
    another process completes the second, ordered after the first, with
    every permission. Setup starts over on that record, and "connected" is
    true of it only once this process serves it: the next call needs the
    permission."""
    service = serving(world, "rt-same", scopes=SCOPES[:-1], generation=SAME_INSTANT,
                      flow="0" * 64)
    other = world.restart()
    later = world.attempt("rt-same", minted_ts=SAME_INSTANT)      # granted in full, not collected yet

    def the_other_process_completes_it():
        assert world.collect(other)["promoted"]
    if meanwhile == "while-google-is-asked":
        block = world.interleave("refresh", the_other_process_completes_it, after=True)
    else:
        # This process's settle, and then the lock before the link.
        block = Meanwhile(world).at_lock(2, the_other_process_completes_it)
    with block:
        result = service.setup()

    stored = world.raw("active")
    assert (stored["refresh_token"], stored["generation"], stored["flow"]) == (
        "rt-same", SAME_INSTANT, later)
    assert tuple(stored["scopes"]) == SCOPES
    assert result == already_connected() and nothing_made(world)
    assert service.in_service and service.auth.active_scopes == SCOPES
    service.require()
    _access, granted = service.auth.google_grant()
    assert granted == SCOPES


def test_setup_leaves_in_service_a_record_whose_scopes_differ_only_in_order(world):
    """This process serves a sign-in with every permission. While its setup
    asks Google, another process completes a second sign-in of the session
    with the same refresh token, the same mint time and the same
    permissions, listed in another order. Setup starts over on that record
    and finds this process already serving it: what was granted is the same,
    so nothing is brought into service again and the next call asks Google
    for nothing."""
    service = serving(world, "rt-same", generation=SAME_INSTANT, flow="0" * 64)
    other = world.restart()
    reordered = tuple(reversed(SCOPES))
    later = world.attempt("rt-same", minted_ts=SAME_INSTANT, scopes=reordered)
    activations = []
    service.auth.on_activate = lambda: activations.append(service.auth.active_refresh_token)

    def the_other_process_completes_it():
        assert world.collect(other)["promoted"]
    with world.interleave("refresh", the_other_process_completes_it, after=True):
        result = service.setup()

    stored = world.raw("active")
    assert (stored["refresh_token"], stored["generation"], stored["flow"]) == (
        "rt-same", SAME_INSTANT, later)
    assert tuple(stored["scopes"]) == reordered
    assert result == already_connected() and nothing_made(world)
    assert activations == [] and service.in_service
    before = asked(world)
    assert world.call(service.auth) == "rt-same"
    assert asked(world) == before


@pytest.mark.parametrize("key", ["flow", "generation", "committed_ts"])
def test_setup_compares_the_whole_record_before_it_makes_a_link(world, key):
    """Any stored key that differs makes it another record, and the decision
    is taken again on it: here it comes out the same, after a second probe."""
    world.active("rt-A", scopes=SCOPES[:-1])
    service = world.service()

    def rewrite():
        raw = world.raw("active")
        raw[key] = "0" * 64 if key == "flow" else raw[key] + 1.0
        (world.dir / ACTIVE_NAME).write_text(json.dumps(raw))
    with Meanwhile(world).at_lock(3, rewrite):
        result = service.setup()

    assert result == link(world, T.setup_permissions.format(names="example"),
                          status="permissions_update_needed", missing_permissions=["example"])
    assert made(world) == 1
    assert refreshed(world) == ["rt-A"] * 3               # the recovery, the probe, the probe again


@pytest.mark.parametrize("key", ["refresh_token", "owner-address", "owner-address-letter-case"])
def test_setup_makes_no_link_over_a_record_whose_token_or_owner_alone_changed(world, key):
    """Setup found the stored sign-in dead and decided on a link. Before it
    holds the lock, that one key of the record changes and nothing else.
    What Google said was said of another token, or of a record of another
    address: the decision is taken again on the record that is stored."""
    service = serving(world)
    world.google.kill("rt-A")
    world.google.issue("rt-B", OP, client=CLIENT, scopes=SCOPES)
    before = asked(world)
    changed = {"refresh_token": "rt-B", "owner-address": JO,
               "owner-address-letter-case": "Operator@Example.COM"}[key]

    def rewrite():
        raw = world.raw("active")
        if key == "refresh_token":
            raw["refresh_token"] = changed
        else:
            raw["owner"]["address"] = changed
        (world.dir / ACTIVE_NAME).write_text(json.dumps(raw))
    with Meanwhile(world).at_lock(1, rewrite):              # in service: the first lock is the link's
        result = service.setup()

    if key == "refresh_token":
        # A working sign-in is stored now: no link, and it is the one in service.
        assert result == already_connected() and nothing_made(world)
        assert refreshed(world, before) == ["rt-A", "rt-B"]
        assert world.call(service.auth) == "rt-B"
    elif key == "owner-address":
        # Another session's now: named, and never asked about.
        assert result == link(world, T.other_session_address.format(address=JO, configured=OP),
                              status="reauthorization_needed")
        assert refreshed(world, before) == ["rt-A"]
    else:
        # This session's still, and dead still: the same link, after asking again.
        assert result == link(world, T.setup_dead.format(detail=DEAD),
                              status="reauthorization_needed")
        assert refreshed(world, before) == ["rt-A", "rt-A"]
    assert made(world) == handed_over(world) == (0 if key == "refresh_token" else 1)
    assert lock_is_free(world)


def test_a_sign_in_that_finished_before_the_link_is_made_holds_it_back(world):
    """Nothing was stored and nothing was waiting when setup decided.
    Before it holds the lock, another process's sign-in reaches the stage
    and Google cannot confirm it yet: no link, the waiting answer."""
    service = another_process(world)

    def a_sign_in_google_cannot_confirm_yet():
        world.google.identity_down = True
        assert world.connect("rt-staged")["status"] == "retry_later"
    with Meanwhile(world).at_lock(2, a_sign_in_google_cannot_confirm_yet):
        result = service.setup()

    assert result == no_link("retry_later", T.setup_waiting)
    assert nothing_made(world) and STAGED_NAME in world.files()


def test_a_link_made_after_an_erase_carries_the_new_epoch(world):
    """The erase finishes between the decision and the lock. Nothing was
    stored before and nothing is now, so the decision stands; the epoch the
    link carries is read under the lock, so the link is one of the new
    epoch and connects."""
    service = another_process(world)
    with Meanwhile(world).at_lock(2, lambda: world.erase()):
        assert service.setup() == link(world)
    (state, meta), = world.casa.mints
    assert meta["epoch"] == 1 == world.raw("epoch")


def test_after_starting_over_only_a_waiting_sign_in_holds_setup_back(world, monkeypatch):
    """What the check answered belongs to the first reading. Once setup has
    read the stored sign-in again under the lock, it decides from that."""
    world.active("rt-theirs", owner=THEIRS["address"])
    service = another_process(world)
    real = service_module.recover

    def broken_once(auth, cb, wait=0.0):
        monkeypatch.setattr(service_module, "recover", real)
        raise RuntimeError("the spool is gone")
    monkeypatch.setattr(service_module, "recover", broken_once)

    with Meanwhile(world).at_lock(1, lambda: world.connect("rt-new")):
        result = service.setup()

    assert result == already_connected()
    assert nothing_made(world) and world.call(service.auth) == "rt-new"


# ── An erase while setup asks Google ─────────────────────────────────────────

@pytest.mark.parametrize("process", ["starting", "in-service"])
def test_a_probe_that_read_before_an_erase_serves_and_writes_nothing(world, process):
    """Setup reads the stored sign-in; an erase in another process
    completes; only then does the probe's refresh go out. Google still
    honours the erased grant, so the probe says it works. Under the lock
    the record is gone: nothing is brought into service or written back,
    and the answer is the one for an empty store."""
    if process == "starting":
        # Out of service after its check: Google could not be reached then.
        world.active("rt-A")
        world.google.unreachable("rt-A")
        service, nth = world.service(), 2
    else:
        service, nth = serving(world), 1
    other = world.restart()

    def the_erase():
        world.google.unreachable("rt-A", down=False)
        assert world.erase(auth=other)["erasure"] == "complete"
    with world.writes() as written, world.interleave("refresh", the_erase, nth=nth):
        result = service.setup()

    assert result == link(world)                          # nothing is stored now
    (_state, meta), = world.casa.mints
    assert meta["epoch"] == 1
    assert ACTIVE_NAME not in world.files()
    assert [w.name for w in written if w.kind == "write"] == [EPOCH_NAME]
    assert refreshed(world)[-1] == "rt-A" and world.google.works("rt-A")
    after = asked(world)
    if process == "starting":
        assert not service.in_service
    with pytest.raises(NotConnected) as refused:          # and no call is served by it
        world.call(service.auth)
    assert str(refused.value) == T.require_not_connected
    assert not service.in_service and refreshed(world, after) == []


# ── A link Casa does not take ────────────────────────────────────────────────

def refused_by_casa_cases(world, case: str):
    """Arrange the stored sign-in for one decision that hands over a link;
    returns (service, what was found as it is said without a link)."""
    if case == "nothing-stored":
        return world.service(), ""
    if case == "dead":
        service = serving(world)
        world.google.kill("rt-A")
        return service, T.setup_dead_no_link.format(detail=DEAD)
    if case == "lacks-a-permission":
        world.active("rt-A", scopes=SCOPES[:-1])
        return world.service(), T.setup_permissions_no_link.format(names="example")
    if case == "refused-for-its-scopes":
        service = serving(world)
        world.google.grants["rt-A"].scopes = SCOPES[:-1]
        return service, T.setup_scope_refused_no_link.format(detail=REFUSED_SCOPE, named="")
    world.active("rt-theirs", owner=THEIRS["client"])
    return world.service(), THEIR_TEXT["client"]


@pytest.mark.parametrize("case", ["nothing-stored", "dead", "lacks-a-permission",
                                  "refused-for-its-scopes", "another-sessions"])
def test_a_link_casa_refuses_is_reported_as_not_handed_over(world, case):
    """The link was made and never reached the user. The answer says so,
    carries no reference, and still says what was found."""
    service, said = refused_by_casa_cases(world, case)
    world.casa.broker.refuse = "slot_taken"

    result = service.setup()

    assert result == not_handed_over(world, said)
    assert made(world) == 1 and handed_over(world) == 0 and lock_is_free(world)
    # Nothing a later sentence would point at: no "link handed to Casa".
    assert "handed to Casa" not in result["instructions"]


# ── A sign-in file that cannot be read stops setup ───────────────────────────

@pytest.mark.parametrize("slot", ["active", "staged", "epoch", "epoch_negative", "notices"])
def test_a_file_setup_cannot_read_stops_it_and_mints_nothing(world, slot):
    """A file that is there and cannot be read is not "nothing stored":
    setup fails with the read-fault sentence, gives no status and makes no
    link over whatever the file holds."""
    world.recover()
    assert world.erase()["erasure"] == "complete"
    world.active("rt-A")                                  # a working sign-in of epoch 1
    service = world.service()
    with contextlib.ExitStack() as fault:
        if slot == "epoch_negative":
            (world.dir / EPOCH_NAME).write_text("-1")
        elif slot == "notices":
            # The check's recovery has a sentence to queue: a sign-in by
            # another account sits in the stage.
            world.stage("rt-jo", account=JO)
            fault.enter_context(world.unreadable("notices"))
        else:
            fault.enter_context(world.unreadable(slot))
        with pytest.raises(SignInUnreadable) as raised:
            service.setup()
    assert str(raised.value) == T.read_fault
    assert nothing_made(world) and lock_is_free(world)


@pytest.mark.parametrize("stored, point, slot, nth", [
    (False, "active", "active", 2),
    (False, "staged", "staged", 2),
    (True, "active", "active", 3),
    (False, "active", "active", 3),
    (False, "staged", "staged", 3),
    (False, "epoch", "epoch", 1),
], ids=["reading-what-is-stored", "reading-what-is-waiting", "settling",
        "reading-again-before-the-link", "reading-what-is-waiting-before-the-link",
        "reading-the-epoch-for-the-link"])
def test_a_read_fault_at_any_later_step_stops_setup_and_mints_nothing(world, stored, point,
                                                                      slot, nth):
    """Wherever the fault falls after the check: setup stops, the lock is
    released, and no link was made."""
    if stored:
        world.active("rt-A")
    service = world.service()
    with contextlib.ExitStack() as fault:
        with fails_from(world, point, slot, fault, nth=nth):
            with pytest.raises(SignInUnreadable) as raised:
                service.setup()
    assert str(raised.value) == T.read_fault
    assert nothing_made(world) and lock_is_free(world)


def test_an_epoch_that_cannot_be_read_after_an_erase_stops_setup_of_a_serving_process(world):
    """A process in service; another process erases the sign-in and the
    user signs in again; then the epoch file cannot be read. Setup cannot
    tell whether its grant is from before an erase: it fails, makes no link
    and asks Google about neither sign-in. Once the file can be read it
    answers for the new sign-in."""
    service = serving(world)                              # in service on rt-A
    other = world.restart()
    assert world.erase(auth=other)["erasure"] == "complete"
    world.active("rt-B")
    after = asked(world)

    with world.unreadable("epoch"):
        with pytest.raises(SignInUnreadable) as raised:
            service.setup()
    assert str(raised.value) == T.read_fault
    assert nothing_made(world) and lock_is_free(world) and refreshed(world, after) == []

    assert service.setup() == already_connected()
    assert nothing_made(world) and world.call(service.auth) == "rt-B"
    assert "rt-A" not in refreshed(world, after)


def test_a_stored_sign_in_that_cannot_be_read_once_is_not_read_as_nothing_stored(world):
    """The fault falls on setup's own first read of the stored sign-in and
    is gone a moment later. Setup stops there: it does not go on as if
    nothing were stored and leave it to a later read to notice."""
    world.active("rt-A")
    service = world.service()
    reads = []
    read_bytes = Path.read_bytes

    def failing_once(path, *args, **kwargs):
        if path.name == ACTIVE_NAME:
            reads.append(path)
            if len(reads) == 2:                           # the first is the check's recovery
                raise PermissionError(13, "Permission denied")
        return read_bytes(path, *args, **kwargs)
    with world.patched(Path, "read_bytes", failing_once):
        with pytest.raises(SignInUnreadable) as raised:
            service.setup()
    assert str(raised.value) == T.read_fault and len(reads) == 2
    assert nothing_made(world) and lock_is_free(world)


# ── What is not a sign-in gets a plain link ──────────────────────────────────

@pytest.mark.parametrize("broken", ["no-owner", "an-earlier-format", "no-epoch"])
def test_a_file_that_is_not_a_record_of_the_current_format_gets_a_plain_link(world, broken):
    """A stored file with a key missing or of an earlier format is no
    sign-in: Google is not asked about it, and setup hands over a link. The
    file stays until a sign-in replaces it."""
    world.active("rt-A")
    raw = world.raw("active")
    if broken == "no-owner":
        del raw["owner"]
    elif broken == "an-earlier-format":
        raw["v"] = raw["v"] - 1
    else:
        del raw["epoch"]
    (world.dir / ACTIVE_NAME).write_text(json.dumps(raw))
    stored = world.files()[ACTIVE_NAME]

    assert world.service().setup() == link(world)
    assert world.google.refreshes == [] and world.files()[ACTIVE_NAME] == stored

    assert world.connect("rt-new")["promoted"]            # the link's sign-in replaces the file
    assert world.raw("active")["refresh_token"] == "rt-new" and world.raw("active")["v"] == 4


def test_a_pre_erase_record_left_by_a_failed_delete_gets_a_plain_link(world):
    """The erase raised the epoch and could not delete the record. The file
    is readable and this session's, and it is not a sign-in any more: setup
    never asks Google about it."""
    from casa_google_signin import erasure
    service = serving(world, "rt-old")
    remove = erasure._remove

    def refuse_the_sign_in(path):
        if path.name == ACTIVE_NAME:
            raise PermissionError(13, "Permission denied")
        remove(path)
    with world.patched(erasure, "_remove", refuse_the_sign_in):
        assert world.erase()["erasure"] == "incomplete"
    assert ACTIVE_NAME in world.files()
    before = asked(world)

    for session in (service.auth, world.restart()):
        made_before = made(world)
        result = world.service(session).setup()
        assert result == link(world, n=made_before + 1)
        assert world.casa.minted[-1]["epoch"] == 1
    assert refreshed(world, before) == []


def test_after_an_unused_link_from_before_an_erase_setup_hands_over_a_new_one(world):
    """A link nobody used, made before the erase: the collect acks it, and
    the next setup makes one of the new epoch."""
    service = world.service()
    assert service.setup() == link(world, n=1)
    (old_state, _), = world.casa.mints
    assert world.erase()["erasure"] == "complete"
    assert service.collect()["messages"] == [T.old_sign_in]
    assert world.casa.acked == [state_hash(old_state)]

    assert service.setup() == link(world, n=2)
    assert world.casa.minted[-1]["epoch"] == 1 and len(world.casa.waiting()) == 1


# ── Every status, with the conditions that set it ────────────────────────────
#
# One row per condition: the status, whether a link was made and handed
# over, and how the world gets there. Each arrangement returns the service
# to run setup on, and may keep something open (a held lock) on `stack`.

def nothing_stored(world, stack):
    return world.service()


def working_and_complete(world, stack):
    world.active("rt-A")
    return world.service()


def working_but_lacking_a_permission(world, stack):
    world.active("rt-A", scopes=SCOPES[:-1])
    return world.service()


def refused_for_its_scopes(world, stack):
    service = serving(world)
    world.google.grants["rt-A"].scopes = SCOPES[:-1]
    return service


def another_sessions_address(world, stack):
    world.active("rt-theirs", owner=THEIRS["address"])
    return world.service()


def another_sessions_client(world, stack):
    world.active("rt-theirs", owner=THEIRS["client"])
    return world.service()


def dead_at_google(world, stack):
    service = serving(world)
    world.google.kill("rt-A")
    return service


def check_found_the_lock_held(world, stack):
    stack.enter_context(world.patched(service_module, "RECOVERY_WAIT_S", 0.05))
    stack.enter_context(collect_lock(world.dir))
    return world.service()


def check_failed(world, stack):
    def broken(auth, cb, wait=0.0):
        raise RuntimeError("the spool is gone")
    stack.enter_context(world.patched(service_module, "recover", broken))
    return world.service()


def a_sign_in_is_waiting(world, stack):
    world.stage("rt-staged")
    world.google.identity_down = True
    return world.service()


def google_out_of_reach(world, stack):
    service = serving(world)
    world.google.unreachable("rt-A")
    return service


def lock_held_while_settling(world, stack):
    service = serving(world)
    stack.enter_context(world.patched(service_module, "RECOVERY_WAIT_S", 0.05))
    stack.enter_context(collect_lock(world.dir))
    return service


def lock_held_before_the_link(world, stack):
    service = dead_at_google(world, stack)
    stack.enter_context(world.patched(service_module, "RECOVERY_WAIT_S", 0.05))
    stack.enter_context(collect_lock(world.dir))
    return service


def changed_three_times(world, stack):
    service = another_process(world)
    stack.enter_context(Meanwhile(world).at_lock(2, lambda: world.connect("rt-1"))
                                        .at_lock(3, lambda: world.connect("rt-2"))
                                        .at_lock(4, lambda: world.connect("rt-3")))
    return service


def client_refused(world, stack):
    service = serving(world)
    world.google.refused_clients.add(CLIENT)
    return service


def not_brought_into_service(world, stack):
    world.active("rt-A")
    service = world.service()
    service.auth.on_activate = failing_hook
    return service


def callback_route_closed(world, stack):
    world.casa.close_route()
    return world.service()


def casa_refuses_the_link(world, stack):
    world.casa.broker.refuse = "slot_taken"
    return world.service()


YES, NO, NOT_DELIVERED = "handed over", "none", "made, not delivered"

STATUS_TABLE = [
    (None, YES, nothing_stored),
    ("already_connected", NO, working_and_complete),
    ("permissions_update_needed", YES, working_but_lacking_a_permission),
    ("permissions_update_needed", YES, refused_for_its_scopes),
    ("reauthorization_needed", YES, another_sessions_address),
    ("reauthorization_needed", YES, another_sessions_client),
    ("reauthorization_needed", YES, dead_at_google),
    ("retry_later", NO, check_found_the_lock_held),
    ("retry_later", NO, check_failed),
    ("retry_later", NO, a_sign_in_is_waiting),
    ("retry_later", NO, google_out_of_reach),
    ("retry_later", NO, lock_held_while_settling),
    ("retry_later", NO, lock_held_before_the_link),
    ("retry_later", NO, changed_three_times),
    ("configuration_error", NO, client_refused),
    ("unavailable", NO, not_brought_into_service),
    ("unavailable", NO, callback_route_closed),
    ("link_not_handed_over", NOT_DELIVERED, casa_refuses_the_link),
]


@pytest.mark.parametrize("status, a_link, arrange", STATUS_TABLE,
                         ids=[f"{row[0]}-{row[2].__name__}" for row in STATUS_TABLE])
def test_each_condition_sets_its_status_and_no_other(world, status, a_link, arrange):
    with contextlib.ExitStack() as stack:
        service = arrange(world, stack)
        result = service.setup()

    assert result.get("status") == status and ("status" in result) == (status is not None)
    assert isinstance(result["instructions"], str) and result["instructions"]
    if a_link == YES:
        assert result["auth_url"] == "casa-cap-%032x" % 1
        assert made(world) == 1 and handed_over(world) == 1
    else:
        assert result["auth_url"] is None
        assert made(world) == (1 if a_link == NOT_DELIVERED else 0) and handed_over(world) == 0
    # The keys an answer can have, and which go with a link.
    assert set(result) <= {"auth_url", "status", "account", "redirect_uri", "missing_permissions",
                           "instructions"}
    assert ("redirect_uri" in result) == (a_link != NO)
    assert ("missing_permissions" in result) == (status == "permissions_update_needed")
    assert lock_is_free(world)


def test_the_table_names_every_status_there_is():
    """Seven statuses and the plain link. "authorization_needed" is not
    one, and nothing reports the state of Casa's callback as a status."""
    assert {row[0] for row in STATUS_TABLE} == {
        None, "already_connected", "permissions_update_needed", "reauthorization_needed",
        "retry_later", "configuration_error", "unavailable", "link_not_handed_over"}
