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
    other request fails the test."""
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
def test_a_sign_in_from_before_a_full_erase_never_connects(tmp_path, monkeypatch, claimed):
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


def test_a_link_made_after_the_erase_connects(tmp_path, monkeypatch):
    g, d = _Google(), tmp_path / "data"
    a = _wire(monkeypatch, OP, g, d)
    erasure.erase(a.store, keep_sign_in=False)
    cb = _Casa()
    auth_flow.start(a, cb)
    cb.redirect(cb.last, "c1")
    g.codes["c1"] = ("rt-new", OP)
    assert auth_flow.collect_pass(a, cb)["promoted"] is True
    assert a.store.load_active().refresh_token == "rt-new"
