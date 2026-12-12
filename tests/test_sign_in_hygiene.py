"""Sign-in hygiene without revocation (0.18.1): the erase asks Google for
nothing (#28), a sign-in from before an erase never connects after it (#23),
and another account's sign-in is never put into service (#25).

Real TokenStore and GmailAuth on a temporary data directory; Google's code
exchange, refresh and profile lookup are stand-ins, and Casa's spool is a
small fake with the same calls.
"""
import hashlib
import json
import os
import urllib.request

import pytest

import auth as auth_mod
import auth_flow
import erasure
from auth import GmailAuth, RefreshTerminal
from token_store import TokenStore

OP, JO = "operator@example.com", "jo@example.org"
ALL = tuple(auth_mod.SCOPES)


@pytest.fixture
def revokes(monkeypatch):
    """Every request to Google's revoke endpoint, answered 200 locally; any
    other request fails the test. The tests that erase use it, so on a version
    that still revokes they fail at their own assertions."""
    seen = []

    class _Ok:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, *a, **k):
        url = getattr(req, "full_url", req)
        if "oauth2.googleapis.com/revoke" in str(url):
            seen.append(url)
            return _Ok()
        raise AssertionError(f"unexpected request to {url}")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return seen


class _Google:
    """Google's tokens: whose each is, which are dead, which code yields which."""

    def __init__(self):
        self.acct, self.dead, self.codes, self.exchanges = {}, set(), {}, 0

    def issue(self, token, account):
        self.acct[token] = account
        return token

    def exchange(self, code, redirect_uri):
        self.exchanges += 1
        token, account = self.codes[code]
        self.issue(token, account)
        return {"refresh_token": token, "scope": " ".join(ALL)}

    def verify(self, token):
        if token in self.dead:
            raise RefreshTerminal("invalid_grant")
        return self.acct[token]


def _wire(monkeypatch, subject, google, data):
    """One server process configured for `subject` on the data directory
    `data`. Each real process has its own environment, so a caller sets it
    again before calling into a process (recover() reads it)."""
    monkeypatch.setenv("GMAIL_CLIENT_ID", "client-id")
    monkeypatch.setenv("GMAIL_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("GMAIL_USER_EMAIL", subject)
    a = GmailAuth(str(data))
    a.read_env()
    a.exchange_code = google.exchange
    a.refresh_and_verify = google.verify

    def _refresh(token, scopes):
        if token in google.dead:
            raise RefreshTerminal("invalid_grant")
        return a.credentials_for(token, scopes)
    a._refresh = _refresh
    a._refresh_and_profile = lambda token, scopes: (_refresh(token, scopes), google.verify(token))
    a.build_auth_url = lambda uri, state: "https://accounts.example/auth"
    return a


class _Casa:
    """Casa's callback spool, as auth_flow uses it."""

    def __init__(self):
        self.recs, self.payload, self.metas, self.acks = {}, {}, {}, []

    def mint(self, state, meta):
        self.last = hashlib.sha256(state.encode()).hexdigest()
        self.metas[self.last] = meta

    def redirect(self, h, code, claimed=False):
        """The user finished the link: Casa holds the result. `claimed`: a
        collector already picked it up and stopped before its ack, so only
        Casa's journal has the code."""
        self.recs[h] = {"state_hash": h, "minted_ts": 9.0, "status": "result_ready",
                        "outcome": None, "claimed": claimed, "meta": self.metas.get(h)}
        self.payload[h] = {"query": [["code", code]]}

    def attempts(self):
        return [dict(r) for r in self.recs.values()]

    def collect(self, h):
        if self.recs[h]["claimed"]:
            raise FileNotFoundError(h)
        self.recs[h]["claimed"] = True
        return self.payload[h]

    def held(self, h):
        return self.payload.get(h)

    def ack(self, h):
        self.acks.append(h)
        self.recs.pop(h, None)

    def resolve(self):
        class Route:
            redirect_uri = "https://casa.example.com/cb"
        return Route()

    def pending_mint_times(self):
        return []


def _stored(data, token, account, flow="A" * 64):
    data.mkdir(parents=True, exist_ok=True)
    (data / "oauth_token.json").write_text(json.dumps(
        {"v": 3, "refresh_token": token, "flow": flow, "generation": 1.0,
         "account": account, "scopes": list(ALL)}))


# ── #28: nothing asks Google to revoke ────────────────────────────────────

def test_no_path_asks_google_to_revoke(tmp_path, monkeypatch, revokes):
    """A sign-in with the wrong account, an account switch, a dead token and
    a full erase: none of them calls the revoke endpoint."""
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    a = _wire(monkeypatch, OP, g, d)
    cb = _Casa()
    auth_flow.start(a, cb)
    cb.redirect(cb.last, "c1")
    g.codes["c1"] = ("rt-jo", JO)
    assert auth_flow.collect_pass(a, cb)["promoted"] is False           # wrong account
    b = _wire(monkeypatch, JO, g, d)
    auth_flow.start(b, cb)
    cb.redirect(cb.last, "c2")
    g.codes["c2"] = ("rt-jo2", JO)
    assert auth_flow.collect_pass(b, cb)["promoted"] is True            # account switch
    g.dead.add("rt-jo2")
    assert b.load_active() is False                                      # dead token
    assert not (d / "oauth_token.json").exists()
    _stored(d, g.issue("rt-op2", OP), OP)
    assert erasure.erase(TokenStore(str(d)), keep_sign_in=False)["erasure"] == "complete"
    assert revokes == []


def test_the_full_erase_deletes_a_sign_in_it_cannot_read(tmp_path, revokes):
    d = tmp_path / "data"
    _stored(d, "rt-op", OP)
    os.chmod(d / "oauth_token.json", 0)
    result = erasure.erase(TokenStore(str(d)), keep_sign_in=False)
    assert result["erasure"] == "complete", result["report"]
    assert not (d / "oauth_token.json").exists()
    assert revokes == []


def test_the_full_erase_says_how_to_withdraw_the_access_at_google(tmp_path, revokes):
    d = tmp_path / "data"
    _stored(d, "rt-op", OP)
    report = erasure.erase(TokenStore(str(d)), keep_sign_in=False)["report"]
    assert "was not withdrawn" in report
    assert "https://myaccount.google.com/permissions" in report
    assert "every Casa plugin that shares" in report
    assert "OAuth client" in report and "within 30 days" in report


# ── #23: a sign-in from before a full erase never connects after it ───────

@pytest.mark.parametrize("claimed", [False, True], ids=["ready", "in-the-journal"])
def test_a_sign_in_from_before_a_full_erase_never_connects(tmp_path, monkeypatch, revokes, claimed):
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-old", OP), OP)
    a = _wire(monkeypatch, OP, g, d)
    cb = _Casa()
    auth_flow.start(a, cb)
    h = cb.last
    cb.redirect(h, "c1", claimed=claimed)
    g.codes["c1"] = ("rt-new", OP)
    assert erasure.erase(a.store, keep_sign_in=False)["erasure"] == "complete"
    out = auth_flow.collect_pass(a, cb)
    assert g.exchanges == 0 and out["promoted"] is False
    assert cb.acks == [h]
    assert any("from before Gmail was erased" in m for m in out["messages"])
    assert a.store.load_active() is None


def test_a_link_made_after_the_erase_connects(tmp_path, monkeypatch, revokes):
    g, d = _Google(), tmp_path / "data"
    a = _wire(monkeypatch, OP, g, d)
    erasure.erase(a.store, keep_sign_in=False)
    cb = _Casa()
    auth_flow.start(a, cb)
    cb.redirect(cb.last, "c1")
    g.codes["c1"] = ("rt-new", OP)
    assert auth_flow.collect_pass(a, cb)["promoted"] is True
    assert a.store.load_active().refresh_token == "rt-new"


# ── The other server processes: an erase in one session ends the others' ──
# Each Casa session runs its own Gmail server. Nothing at Google ends an
# erased sign-in now, so a process holding one in memory must let go of it at
# its next call: the credential in service is bound to the sign-in epoch it
# was read in, and a call that finds another epoch recovers afresh.

def _server_for(monkeypatch, a, cb=None):
    """The server module running on `a`; activation ends as _rebuild_runtime
    does, with the process in service."""
    import server
    monkeypatch.setattr(server, "_auth", a)
    monkeypatch.setattr(server, "_client", object())
    monkeypatch.setattr(server, "_authenticated", False)
    monkeypatch.setattr(server, "_cb", cb or _Casa())
    a.on_activate = lambda: setattr(server, "_authenticated", True)
    return server


def _sign_in_elsewhere(monkeypatch, g, d, cb, token):
    """Another session signs in afresh as the operator."""
    other = _wire(monkeypatch, OP, g, d)
    auth_flow.start(other, cb)
    cb.redirect(cb.last, f"code-{token}")
    g.codes[f"code-{token}"] = (token, OP)
    assert auth_flow.collect_pass(other, cb)["promoted"] is True


def test_another_server_process_leaves_service_after_the_erase(tmp_path, monkeypatch, revokes):
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    a = _wire(monkeypatch, OP, g, d)
    server = _server_for(monkeypatch, a)
    assert a.load_active() is True and server._authenticated is True
    assert erasure.erase(TokenStore(str(d)), keep_sign_in=False)["erasure"] == "complete"
    assert server._recover() == "none"
    assert server._authenticated is False and a.credentials is None
    with pytest.raises(ValueError, match="Gmail is not authenticated"):
        server._require_auth()


def test_an_idle_process_takes_the_fresh_sign_in_after_an_erase(tmp_path, monkeypatch, revokes):
    """Idle across an erase AND a fresh sign-in in another session: the
    active file is there again, so only the epoch shows that the sign-in this
    process holds is the erased one."""
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-old", OP), OP)
    a, cb = _wire(monkeypatch, OP, g, d), _Casa()
    server = _server_for(monkeypatch, a, cb)
    assert a.load_active() is True
    assert erasure.erase(TokenStore(str(d)), keep_sign_in=False)["erasure"] == "complete"
    _sign_in_elsewhere(monkeypatch, g, d, cb, "rt-new")
    server._require_auth()
    assert server._authenticated is True
    assert a.credentials.refresh_token == "rt-new"
    assert server._recover() is None           # bound to the new epoch: no recovery on the next call


def test_setup_puts_into_service_only_the_sign_in_it_checked(tmp_path, monkeypatch, revokes):
    """setup_gmail probes the stored sign-in, then brings it into service. An
    erase and a fresh sign-in in another session while it probes must not
    leave this process on the erased one."""
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-old", OP), OP)
    a, cb = _wire(monkeypatch, OP, g, d), _Casa()
    server = _server_for(monkeypatch, a, cb)
    refresh, busy = a._refresh, [True]

    def refresh_once_busy(token, scopes):
        if busy.pop() if busy else False:      # recovery: Google answers 503, the token is kept
            raise auth_mod.RefreshRetryable("503")
        return refresh(token, scopes)

    def probe(token, scopes=()):
        erasure.erase(TokenStore(str(d)), keep_sign_in=False)
        _sign_in_elsewhere(monkeypatch, g, d, cb, "rt-new")
    a._refresh, a.probe_refresh = refresh_once_busy, probe
    server.setup_gmail()
    server._require_auth()                     # the next tool call
    assert a.credentials.refresh_token == "rt-new"


def test_a_sign_in_file_that_cannot_be_read_just_now_keeps_the_process_in_service(
        tmp_path, monkeypatch):
    """A guard: only a new epoch takes a process out of service."""
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    a = _wire(monkeypatch, OP, g, d)
    server = _server_for(monkeypatch, a)
    assert a.load_active() is True
    os.chmod(d / "oauth_token.json", 0)
    assert server._recover() is None and server._authenticated is True
    assert a.credentials.refresh_token == "rt-op"


# ── #25: another account's sign-in is never put into service ─────────────

def test_a_stored_sign_in_for_another_account_is_not_put_into_service(tmp_path, monkeypatch):
    """A claimed link whose flow the stored sign-in already committed reads
    as "already connected"; the stored sign-in must still be for this
    process's address."""
    g, d = _Google(), tmp_path / "data"
    a = _wire(monkeypatch, OP, g, d)
    cb, h = _Casa(), "C" * 64
    cb.metas[h] = dict(auth_flow.MINT_META)
    cb.redirect(h, "c1", claimed=True)
    cb.payload.pop(h)                                    # the code is spent
    _stored(d, g.issue("rt-jo", JO), JO, flow=h)        # the flow committed, for jo
    activated = []
    monkeypatch.setattr(a, "activate", lambda c, *x, **k: activated.append(c.account))
    out = auth_flow.collect_pass(a, cb)
    assert activated == [] and out["promoted"] is False
    assert any(JO in m and OP in m for m in out["messages"]), out["messages"]
    assert cb.acks == [h]
    assert (d / "oauth_token.json").exists()


def test_a_link_is_collected_only_by_the_process_configured_for_its_address(tmp_path, monkeypatch):
    """Two Gmail processes with different addresses share the data directory
    while an old session outlives a change of GMAIL_USER_EMAIL."""
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op1", OP), OP)
    a_op = _wire(monkeypatch, OP, g, d)
    a_jo = _wire(monkeypatch, JO, g, d)
    cb = _Casa()
    auth_flow.start(a_jo, cb)
    h = cb.last
    cb.redirect(h, "c1")
    g.codes["c1"] = ("rt-jo", JO)
    monkeypatch.setenv("GMAIL_USER_EMAIL", OP)
    out = auth_flow.collect_pass(a_op, cb)
    assert g.exchanges == 0 and h in cb.recs                   # left for jo's process
    assert any(JO in m and "left for" in m for m in out["messages"]), out["messages"]
    monkeypatch.setenv("GMAIL_USER_EMAIL", JO)
    assert auth_flow.collect_pass(a_jo, cb)["promoted"] is True
    assert a_jo.store.load_active().refresh_token == "rt-jo"


def _stage_for(d, token, address, flow="J" * 64):
    """A stage another address's process exchanged and could not verify yet."""
    d.mkdir(parents=True, exist_ok=True)
    (d / "oauth_token.staged.json").write_text(json.dumps(
        {"v": 3, "refresh_token": token, "flow": flow, "account": None, "generation": 5.0,
         "scopes": list(ALL), "staged_ts": 1.0, "bound": address}))


def test_a_stage_bound_to_another_address_is_left_alone_and_does_not_wedge_the_pass(
        tmp_path, monkeypatch):
    g, d = _Google(), tmp_path / "data"
    _stage_for(d, g.issue("rt-jo", JO), JO)
    a = _wire(monkeypatch, OP, g, d)
    verified = []
    real_verify = a.refresh_and_verify
    a.refresh_and_verify = lambda token: verified.append(token) or real_verify(token)
    cb = _Casa()
    auth_flow.start(a, cb)
    cb.redirect(cb.last, "c1")
    g.codes["c1"] = ("rt-op", OP)
    out = auth_flow.collect_pass(a, cb)
    assert "rt-jo" not in verified and "J" * 64 not in cb.acks    # jo's stage: not this process's
    assert out["promoted"] is True                                # and the operator still signs in
    assert a.store.load_active().refresh_token == "rt-op"


def test_setup_mints_while_only_another_addresses_stage_waits(tmp_path, monkeypatch):
    import server
    g, d = _Google(), tmp_path / "data"
    _stage_for(d, g.issue("rt-jo", JO), JO)
    _server_for(monkeypatch, _wire(monkeypatch, OP, g, d))
    assert server._sign_in_waiting() is False
    _stage_for(d, g.issue("rt-op", OP), OP)
    assert server._sign_in_waiting() is True


def test_a_link_without_an_address_is_collected_by_any_process(tmp_path, monkeypatch):
    """Links from 0.18.0 and earlier carry no address."""
    g, d = _Google(), tmp_path / "data"
    a = _wire(monkeypatch, OP, g, d)
    cb, h = _Casa(), "D" * 64
    cb.metas[h] = dict(auth_flow.MINT_META)
    cb.redirect(h, "c1")
    g.codes["c1"] = ("rt-op", OP)
    assert auth_flow.collect_pass(a, cb)["promoted"] is True


# ── Round 1: pins for the bindings above ──────────────────────────────────

def test_a_stage_from_a_real_exchange_stays_with_the_address_it_was_made_for(
        tmp_path, monkeypatch):
    """Jo's process exchanges jo's link, but Google's profile lookup fails
    once, so the stage waits. The operator's process must not look it up
    (or settle it); jo's process then finishes its own sign-in."""
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    a_op = _wire(monkeypatch, OP, g, d)
    a_jo = _wire(monkeypatch, JO, g, d)
    op_lookups, jo_fails = [], [True]
    a_op.refresh_and_verify = lambda token: op_lookups.append(token) or g.verify(token)

    def jo_verify(token):
        if jo_fails and jo_fails.pop():
            raise auth_mod.RefreshRetryable("503")
        return g.verify(token)
    a_jo.refresh_and_verify = jo_verify
    cb = _Casa()
    auth_flow.start(a_jo, cb)
    cb.redirect(cb.last, "c1")
    g.codes["c1"] = ("rt-jo", JO)
    monkeypatch.setenv("GMAIL_USER_EMAIL", JO)
    assert auth_flow.collect_pass(a_jo, cb)["status"] == "retry_later"
    assert a_jo.store.load_staged().refresh_token == "rt-jo"
    monkeypatch.setenv("GMAIL_USER_EMAIL", OP)
    auth_flow.collect_pass(a_op, cb)
    assert op_lookups == [] and a_op.store.load_staged().refresh_token == "rt-jo"
    monkeypatch.setenv("GMAIL_USER_EMAIL", JO)
    assert auth_flow.collect_pass(a_jo, cb)["promoted"] is True
    assert a_jo.store.load_active().refresh_token == "rt-jo"
    assert g.exchanges == 1


def _setup_after_a_busy_start(monkeypatch, tmp_path, probe=None):
    """A process whose recovery met a Google 503 (token kept), so setup_gmail
    probes the stored sign-in and brings it into service itself. Returns the
    server, the process's auth, its Casa and the activations it made."""
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    a, cb = _wire(monkeypatch, OP, g, d), _Casa()
    server = _server_for(monkeypatch, a, cb)
    refresh, busy = a._refresh, [True]

    def refresh_once_busy(token, scopes):
        if busy and busy.pop():
            raise auth_mod.RefreshRetryable("503")
        return refresh(token, scopes)
    a._refresh = refresh_once_busy
    if probe is not None:
        a.probe_refresh = lambda token, scopes=(): probe(g, d, cb)
    activations, real_activate = [], a.activate

    def activate(cred, *args, **kwargs):
        activations.append(cred.refresh_token)
        return real_activate(cred, *args, **kwargs)
    a.activate = activate
    return server, a, d, activations


def test_setup_activates_nothing_when_the_sign_in_changes_while_it_probes(tmp_path, monkeypatch):
    def erase_and_sign_in_elsewhere(g, d, cb):
        erasure.erase(TokenStore(str(d)), keep_sign_in=False)
        _sign_in_elsewhere(monkeypatch, g, d, cb, "rt-new")
    server, a, d, activations = _setup_after_a_busy_start(
        monkeypatch, tmp_path, erase_and_sign_in_elsewhere)
    out = json.loads(server.setup_gmail())
    assert out["status"] == "unavailable", out
    assert activations == []


def test_setup_activates_the_sign_in_under_the_collect_lock(tmp_path, monkeypatch):
    server, a, d, activations = _setup_after_a_busy_start(monkeypatch, tmp_path)
    real_activate, other_could_lock = a.activate, []

    def activate(cred, *args, **kwargs):
        with auth_flow.collect_lock(d) as held:      # another process trying now
            other_could_lock.append(held)
        return real_activate(cred, *args, **kwargs)
    a.activate = activate
    out = json.loads(server.setup_gmail())
    assert out["status"] == "already_connected", out
    assert activations == ["rt-op"] and other_could_lock == [False]


def test_adopting_a_newer_grant_keeps_the_epoch_this_process_read_in(tmp_path, monkeypatch):
    """Adoption reads the stored sign-in without the collect lock. With an
    erase between that read and the activation, the adopted credential is
    from before the erase and must not count as current."""
    g, d = _Google(), tmp_path / "data"
    d.mkdir()
    (d / "oauth_token.json").write_text(json.dumps(
        {"v": 3, "refresh_token": g.issue("rt-old-grant", OP), "flow": "A" * 64,
         "generation": 1.0, "account": OP, "scopes": list(ALL[:-1])}))
    a = _wire(monkeypatch, OP, g, d)
    assert a.load_active() is True and a.active_scopes != ALL
    _stored(d, g.issue("rt-full-grant", OP), OP)                    # another session's re-consent
    (d / "oauth_token.json").write_text(json.dumps(
        dict(json.loads((d / "oauth_token.json").read_text()), generation=2.0)))
    real_load = a.store.load_active

    def load_then_erase():
        cred = real_load()
        erasure.erase(TokenStore(str(d)), keep_sign_in=False)      # another session's erase
        return cred
    monkeypatch.setattr(a.store, "load_active", load_then_erase)
    a._adopt_newer_grant()
    assert a.active_generation == 2.0                                # adopted
    assert a.in_current_epoch() is False


def test_an_epoch_file_that_cannot_be_read_stops_the_call(tmp_path, monkeypatch):
    """A process in service whose epoch file holds no integer makes no Gmail
    request: it leaves service, and recovery cannot bind a credential."""
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    a = _wire(monkeypatch, OP, g, d)
    server = _server_for(monkeypatch, a)
    assert a.load_active() is True
    gmail_requests = []

    class _Client:
        def __getattr__(self, name):
            return lambda *args, **kwargs: gmail_requests.append(name) or []
    monkeypatch.setattr(server, "_client", _Client())
    (d / "sign_in_epoch").write_text("{not json")
    with pytest.raises(ValueError):
        server.list_send_as()
    assert gmail_requests == []


# ── Round 2: what setup_gmail says around an erase ─────────────────────────

_CHANGED_WORDS = ("changed while", "Run setup_gmail again")


def test_setup_in_service_does_not_report_connected_after_an_erase_during_its_probe(
        tmp_path, monkeypatch):
    """Gmail is in service; another session finishes erase_gmail while setup
    probes the stored sign-in with Google."""
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    a = _wire(monkeypatch, OP, g, d)
    server = _server_for(monkeypatch, a)
    assert a.load_active() is True
    a.probe_refresh = lambda token, scopes=(): erasure.erase(TokenStore(str(d)), keep_sign_in=False)
    out = json.loads(server.setup_gmail())
    assert out["status"] != "already_connected", out
    assert all(w in out["instructions"] for w in _CHANGED_WORDS), out["instructions"]
    assert "Nothing needs re-authorizing" not in out["instructions"]


def test_setup_says_the_sign_in_changed_during_its_check(tmp_path, monkeypatch):
    def erase_during_the_probe(g, d, cb):
        erasure.erase(TokenStore(str(d)), keep_sign_in=False)
    server, a, d, activations = _setup_after_a_busy_start(
        monkeypatch, tmp_path, erase_during_the_probe)
    out = json.loads(server.setup_gmail())
    assert out["status"] == "unavailable" and activations == []
    assert all(w in out["instructions"] for w in _CHANGED_WORDS), out["instructions"]
    assert "Nothing needs re-authorizing" not in out["instructions"]


def test_a_pending_link_from_before_an_erase_is_named_as_unable_to_connect(
        tmp_path, monkeypatch):
    """setup_gmail still answers already_pending while a link is outstanding,
    and says that one made before an erase cannot connect."""
    import time
    g, d = _Google(), tmp_path / "data"
    a, cb = _wire(monkeypatch, OP, g, d), _Casa()
    server = _server_for(monkeypatch, a, cb)
    auth_flow.start(a, cb)
    cb.recs[cb.last] = {"state_hash": cb.last, "status": "awaiting_redirect",
                        "minted_ts": time.time(), "meta": cb.metas[cb.last]}
    erasure.erase(a.store, keep_sign_in=False)
    out = json.loads(server.setup_gmail())
    assert out["status"] == "already_pending"
    assert "before Gmail was erased" in out["instructions"]
    assert "cannot connect" in out["instructions"]
    assert "has not been erased since it was created" in out["instructions"]
    assert "two live authorizations" not in out["instructions"]
    assert out["instructions"].startswith(
        "An authorization link for Gmail was already created and is still outstanding.")
    assert "handed to Casa" not in out["instructions"]           # it may never have been


# ── Round 3: setup and the collect lock ────────────────────────────────────

def _list_send_as_requests(monkeypatch, server):
    """A recording Gmail client in place of the real one; returns its log."""
    requests = []

    class _Client:
        def __getattr__(self, name):
            return lambda *args, **kwargs: requests.append(name) or []
    monkeypatch.setattr(server, "_client", _Client())
    return requests


def test_setup_waiting_out_another_sessions_sign_in_work_says_retry_later(tmp_path, monkeypatch):
    """Gmail is in service; another session holds the collect lock past
    setup's wait. Setup answers retry_later and does not say the tools fail,
    and the session goes on serving calls."""
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    a = _wire(monkeypatch, OP, g, d)
    server = _server_for(monkeypatch, a)
    assert a.load_active() is True
    requests = _list_send_as_requests(monkeypatch, server)
    monkeypatch.setattr(server, "RECOVERY_WAIT_S", 0.1)
    with auth_flow.collect_lock(d) as held:                 # the other session
        assert held
        out = json.loads(server.setup_gmail())
        assert out["status"] == "retry_later", out
        assert "sign-in work" in out["instructions"]
        assert "will still fail" not in out["instructions"]
        server.list_send_as()
    assert requests == ["list_send_as"]


def test_setup_rereads_the_sign_in_after_waiting_for_the_lock(tmp_path, monkeypatch):
    """A collect pass in another session holds the lock and promotes a new
    sign-in while setup waits for it: setup must see the new one."""
    import threading
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    a, cb = _wire(monkeypatch, OP, g, d), _Casa()
    server = _server_for(monkeypatch, a, cb)
    assert a.load_active() is True
    other = _wire(monkeypatch, OP, g, d)
    auth_flow.start(other, cb)
    cb.redirect(cb.last, "c1")
    g.codes["c1"] = ("rt-new", OP)
    exchanging, go = threading.Event(), threading.Event()

    def slow_exchange(code, redirect_uri):
        exchanging.set()
        assert go.wait(5)
        return g.exchange(code, redirect_uri)
    other.exchange_code = slow_exchange
    collector = threading.Thread(target=auth_flow.collect_pass, args=(other, cb), daemon=True)
    collector.start()
    assert exchanging.wait(5)                                # it holds the lock now
    real_sleep, main = auth_flow.time.sleep, threading.current_thread()

    def sleep(seconds):
        if threading.current_thread() is main and not go.is_set():
            go.set()                                         # setup is waiting: let it finish
            collector.join(5)
        real_sleep(seconds)
    monkeypatch.setattr(auth_flow.time, "sleep", sleep)
    out = json.loads(server.setup_gmail())
    assert go.is_set() and not collector.is_alive()
    assert a.store.load_active().refresh_token == "rt-new"
    assert out["status"] == "unavailable" and "changed while" in out["instructions"], out


# ── Round 4: every probe outcome passes the same locked check ──────────────

@pytest.mark.parametrize("in_service", [True, False], ids=["in-service", "after-a-busy-start"])
def test_setup_mints_nothing_when_a_replacement_lands_while_the_old_sign_in_fails(
        tmp_path, monkeypatch, revokes, in_service):
    """Another session connects a new sign-in while setup's refresh of the old
    one answers invalid_grant: the old one's verdict no longer applies."""
    def sign_in_elsewhere_then_dead(g, d, cb):
        _sign_in_elsewhere(monkeypatch, g, d, _Casa(), "rt-new")
        raise RefreshTerminal("invalid_grant: Token has been expired or revoked.")
    server, a, d, activations = _setup_after_a_busy_start(
        monkeypatch, tmp_path, sign_in_elsewhere_then_dead)
    if in_service:
        assert a.load_active() is False and a.load_active() is True   # past the one 503
        activations.clear()
    out = json.loads(server.setup_gmail())
    assert server._cb.metas == {}, "minted a link"
    assert out["status"] == "unavailable" and "changed while" in out["instructions"], out
    assert activations == []


@pytest.mark.parametrize("in_service", [True, False], ids=["in-service", "after-a-busy-start"])
def test_setup_claims_nothing_is_in_place_after_an_erase_during_a_failed_refresh(
        tmp_path, monkeypatch, revokes, in_service):
    def erase_then_unreachable(g, d, cb):
        erasure.erase(TokenStore(str(d)), keep_sign_in=False)
        raise auth_mod.RefreshRetryable("connection reset")
    server, a, d, activations = _setup_after_a_busy_start(
        monkeypatch, tmp_path, erase_then_unreachable)
    if in_service:
        assert a.load_active() is False and a.load_active() is True   # past the one 503
    out = json.loads(server.setup_gmail())
    assert server._cb.metas == {}, "minted a link"
    assert "in place" not in out["instructions"] and "nothing has changed" not in out["instructions"]
    assert out["status"] == "unavailable" and "changed while" in out["instructions"], out


@pytest.mark.parametrize("error", [RefreshTerminal("invalid_grant: revoked"),
                                   auth_mod.RefreshRetryable("connection reset")],
                         ids=["revoked", "unreachable"])
def test_setup_brings_nothing_into_service_when_its_check_fails(
        tmp_path, monkeypatch, revokes, error):
    def fails(g, d, cb):
        raise error
    server, a, d, activations = _setup_after_a_busy_start(monkeypatch, tmp_path, fails)
    out = json.loads(server.setup_gmail())
    assert out["status"] in ("reauthorization_needed", "link_not_handed_over", "retry_later"), out
    assert activations == [] and server._authenticated is False


# ── Round 5 ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("adopted_first", [True, False],
                         ids=["adopted-before-setup", "adoption-skipped"])
def test_setup_puts_the_stored_grant_into_service_when_another_shares_its_generation(
        tmp_path, monkeypatch, revokes, adopted_first):
    """Two grants promoted with the same generation (links minted at the same
    instant); the one in service is rejected, the stored one is live. Setup
    must bring the stored one into service, and the next call must use it,
    also when the call's own adoption did not run (its lock was busy)."""
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    a = _wire(monkeypatch, OP, g, d)
    server = _server_for(monkeypatch, a)
    assert a.load_active() is True and a.credentials.refresh_token == "rt-op"
    if not adopted_first:
        monkeypatch.setattr(server, "_replaced_elsewhere", lambda: False)
    _stored(d, g.issue("rt-twin", OP), OP)                # same generation, 1.0
    g.dead.add("rt-op")
    out = json.loads(server.setup_gmail())
    assert out["status"] == "already_connected", out
    assert a.credentials.refresh_token == "rt-twin"


# ── Round 6 ───────────────────────────────────────────────────────────────

def test_a_running_session_switches_to_a_re_consent_collected_in_another(
        tmp_path, monkeypatch, revokes):
    """Process A is in service; process B collects a re-consent for the same
    account and the old grant is rejected. A's next ordinary Gmail calls, with
    no setup_gmail in between, use the replacement."""
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    a = _wire(monkeypatch, OP, g, d)
    server = _server_for(monkeypatch, a)
    assert a.load_active() is True
    used = []

    class _Client:
        def list_send_as(self):
            used.append(server._auth.credentials.refresh_token)
            return []
    monkeypatch.setattr(server, "_client", _Client())
    server.list_send_as()
    _sign_in_elsewhere(monkeypatch, g, d, _Casa(), "rt-new")          # process B
    g.dead.add("rt-op")
    monkeypatch.setenv("GMAIL_USER_EMAIL", OP)                         # back in A
    server.list_send_as()
    server.list_send_as()
    assert used == ["rt-op", "rt-new", "rt-new"]


def test_a_running_session_keeps_its_grant_when_the_stored_one_is_for_another_account(
        tmp_path, monkeypatch, revokes):
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    a = _wire(monkeypatch, OP, g, d)
    server = _server_for(monkeypatch, a)
    assert a.load_active() is True
    _stored(d, g.issue("rt-jo", JO), JO)
    requests = _list_send_as_requests(monkeypatch, server)
    server.list_send_as()
    assert requests == ["list_send_as"] and a.credentials.refresh_token == "rt-op"


# ── Round 7 ───────────────────────────────────────────────────────────────

def test_a_session_on_a_rotated_client_never_deletes_the_new_clients_sign_in(
        tmp_path, monkeypatch, revokes):
    """The OAuth client was rotated. A session still on the old client is in
    service; the new client signs in through a real collect. The old session's
    next call tries to adopt the stored grant, and Google refuses it to the old
    client (invalid_grant). That says nothing about the grant for the client
    that obtained it: it stays on disk, the old session keeps its own grant,
    and a fresh process on the new client still works."""
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    old = _wire(monkeypatch, OP, g, d)
    server = _server_for(monkeypatch, old)
    assert old.load_active() is True
    refresh = old._refresh

    def old_client_refresh(token, scopes):
        if token == "rt-new":
            raise RefreshTerminal("invalid_grant: Bad Request")   # not this client's grant
        return refresh(token, scopes)
    old._refresh = old_client_refresh
    _sign_in_elsewhere(monkeypatch, g, d, _Casa(), "rt-new")          # the new client
    monkeypatch.setenv("GMAIL_USER_EMAIL", OP)
    requests = _list_send_as_requests(monkeypatch, server)
    server.list_send_as()                                               # old session
    assert requests == ["list_send_as"] and old.credentials.refresh_token == "rt-op"
    assert TokenStore(str(d)).load_active().refresh_token == "rt-new", "deleted the sign-in"

    fresh = _wire(monkeypatch, OP, g, d)                                # new client
    fresh_server = _server_for(monkeypatch, fresh)
    fresh_requests = _list_send_as_requests(monkeypatch, fresh_server)
    fresh_server.list_send_as()
    assert fresh_requests == ["list_send_as"] and fresh.credentials.refresh_token == "rt-new"


def test_recovery_outside_adoption_still_removes_a_dead_stored_grant(tmp_path, monkeypatch):
    g, d = _Google(), tmp_path / "data"
    _stored(d, g.issue("rt-op", OP), OP)
    g.dead.add("rt-op")
    a = _wire(monkeypatch, OP, g, d)
    assert a.load_active() is False
    assert TokenStore(str(d)).load_active() is None
