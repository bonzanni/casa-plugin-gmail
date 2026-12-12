"""Nothing is ever revoked at Google.

Google's revoke endpoint does not end one client's access: it ends every
sign-in of the Google Cloud project, so in a project several plugins share,
one revoke signs all of them out. A token the library lets go of is deleted
from the data directory instead, and stays valid at Google until the user
removes the access there.

Nothing in a result would show a revoke: the call that made it succeeds.
So it is ruled out three ways: the network guard every test runs under
records any request to a revoke endpoint and fails the test; one test drives
every path of the sign-in under it; and the package's source is scanned for
a revoke URL. The authorization URL is held to the same standard for
`include_granted_scopes`, which would fold another client's grants into this
one's token.
"""
import ast
import urllib.parse
import urllib.request

import pytest

from casa_google_signin.auth import TOKEN_URI, GoogleAuth
from casa_google_signin.testing import is_revoke
from casa_google_signin.testing.scenario import every_sign_in_path
from casa_google_signin.userinfo import USERINFO_URL

JO = "jo@example.org"


def _every_path_with_its_urls(world, monkeypatch) -> tuple[list, list]:
    """Run every path of the sign-in; returns the steps done and every URL
    asked for through `urlopen`."""
    asked = []
    served = urllib.request.urlopen

    def urlopen(*args, **kwargs):
        # urlopen's own signature: `url` positionally or by keyword, passed
        # on exactly as it came.
        request = args[0] if args else kwargs.get("url")
        asked.append(str(getattr(request, "full_url", request)))
        return served(*args, **kwargs)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return every_sign_in_path(world), asked


def _only_googles_account_side_was_asked(world, guard, done, asked) -> None:
    assert len(done) > 70                                    # the run really went through its paths
    # ... those of a running server among them: the check before a call, the
    # takeover in place, the probe, settle, the erase seen by another process,
    # and the setup tool in each of its answers.
    for name in ("a replacement by the same session is taken over in place",
                 "a dead replacement is removed and the process leaves service",
                 "a probe asks Google once and decides nothing",
                 "settle brings a confirmed record into service",
                 "and a call over it is refused",
                 "the process that was serving it leaves at its next call",
                 "setup names another session's sign-in and hands over a link",
                 "a link Casa refuses is not handed over",
                 "with nothing stored setup hands over a plain link",
                 "a closed callback route makes no link",
                 "setup makes no link while the lock is held elsewhere",
                 "nor while a finished sign-in is waiting",
                 "setup's check connects the waiting sign-in and setup says so",
                 "a sign-in Google cannot be asked about gets no link",
                 "a refused client is a configuration error",
                 "a refresh refused for its scopes gets a link for a new consent",
                 "a working sign-in that lacks a permission gets one too",
                 "a sign-in that cannot be brought into service is unavailable",
                 "a sign-in stored while setup decided on a link gets no link over it",
                 "a sign-in Google calls dead gets a link and is kept",
                 "setup after the erases hands over a link of the new epoch"):
        assert name in done
    assert guard.revokes == [] and guard.attempts == []
    assert set(asked) == {TOKEN_URI, USERINFO_URL} and not any(is_revoke(url) for url in asked)
    # It reached Google's account side on every kind of call, so "nothing
    # asked" is not the answer of a run that asked for nothing.
    assert len(world.google.refreshes) > 15 and len(world.google.exchanges) > 10
    assert len(world.google.identity_calls) > 8


def test_no_path_asks_google_to_revoke(signin_world, no_network, monkeypatch):
    """Every path of the sign-in in one run, with every URL it asked for
    recorded: the token endpoint and the identity endpoint, and nothing
    else."""
    done, asked = _every_path_with_its_urls(signin_world, monkeypatch)
    _only_googles_account_side_was_asked(signin_world, no_network, done, asked)


@pytest.mark.parametrize("form", ["positional", "keyword"])
def test_a_revoke_whose_error_is_swallowed_on_one_path_fails_the_run(signin_world, no_network,
                                                                    monkeypatch, form):
    """The check has to see a revoke however `urlopen` was called, also when
    the code that asked caught whatever came back."""
    probe = GoogleAuth.probe_refresh
    planted = []

    def probe_then_revoke(auth, *args, **kwargs):
        if not planted:                                      # one path only: the run's first probe
            planted.append(form)
            try:
                if form == "keyword":
                    urllib.request.urlopen(url="https://oauth2.googleapis.com/revoke", data=b"token=rt-first")
                else:
                    urllib.request.urlopen("https://oauth2.googleapis.com/revoke", b"token=rt-first")
            except Exception:
                pass
        return probe(auth, *args, **kwargs)
    monkeypatch.setattr(GoogleAuth, "probe_refresh", probe_then_revoke)

    done, asked = _every_path_with_its_urls(signin_world, monkeypatch)
    with pytest.raises(AssertionError):
        _only_googles_account_side_was_asked(signin_world, no_network, done, asked)
    assert no_network.revokes == ["https://oauth2.googleapis.com/revoke"]
    assert [url for url in asked if is_revoke(url)] == ["https://oauth2.googleapis.com/revoke"]
    no_network.revokes.clear()                               # seen, as it must be: not this test's failure


@pytest.mark.parametrize("slot", ["active", "staged"])
def test_a_token_the_library_lets_go_of_is_deleted_and_stays_valid_at_google(signin_world, no_network, slot):
    """A stored sign-in a newer one replaces, and a stage of another
    account: gone from the data directory, untouched at Google."""
    world = signin_world
    world.connect("rt-A")
    if slot == "staged":
        world.attempt("rt-jo", account=JO)
    else:
        world.attempt("rt-B")
    world.collect()
    gone = "rt-jo" if slot == "staged" else "rt-A"
    assert gone not in world.held() and world.google.works(gone)
    assert no_network.revokes == []


def test_an_erased_sign_in_stays_valid_at_google(signin_world, no_network):
    world = signin_world
    world.connect("rt-A")
    world.stage("rt-S")
    assert world.erase()["erasure"] == "complete"
    assert "rt-A" not in world.held() and "rt-S" not in world.held()
    assert world.google.works("rt-A") and world.google.works("rt-S")
    assert no_network.revokes == []


def test_a_sign_in_removed_after_a_dead_answer_is_not_revoked_either(signin_world, no_network):
    world = signin_world
    world.connect("rt-A")
    world.google.kill("rt-A")
    assert world.recover(world.restart()) == "none" and "rt-A" not in world.held()
    assert no_network.revokes == []


# ── The source ───────────────────────────────────────────────────────────────

def _strings(path):
    """Every string constant of a source file that code could use: the
    pieces of f-strings included, documentation strings (a string that is a
    statement of its own) left out."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    prose = {id(node.value) for node in ast.walk(tree)
             if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
    return [(node.lineno, node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and id(node) not in prose]


def _names_a_revoke_endpoint(text: str) -> bool:
    """A URL, or a path, that ends in /revoke. The word alone ("a revoked
    connection") is prose."""
    for word in text.split():
        word = word.strip("\"'`()[]{}<>,;.")
        if "/" not in word:
            continue
        path = urllib.parse.urlsplit(word).path if "://" in word else word.split("?")[0]
        if path.rstrip("/").endswith("/revoke"):
            return True
    return False


def test_the_scan_recognises_a_revoke_endpoint():
    for text in ["https://oauth2.googleapis.com/revoke", "https://accounts.google.com/o/oauth2/revoke",
                 "post to https://oauth2.googleapis.com/revoke?token=x now", "/o/oauth2/revoke",
                 "oauth2.googleapis.com/revoke/", "(https://example.org/a/revoke)."]:
        assert _names_a_revoke_endpoint(text), text
    for text in ["a configuration problem, not a revoked connection", "Nothing is ever revoked.",
                 "revoke", "https://myaccount.google.com/permissions", "the /revoked/ list",
                 "https://example.org/revoke/status"]:
        assert not _names_a_revoke_endpoint(text), text


def test_no_source_file_names_a_revoke_endpoint_or_asks_for_earlier_grants(signin_home):
    """Over every string the package's code holds. The network guard must
    recognise a revoke, and does it by the path's ending alone: that one
    constant is its only mention, and no request can be built from it."""
    files = sorted(signin_home.package.rglob("*.py"))
    assert len(files) > 15
    found, in_the_guard = [], []
    for path in files:
        guard = path == signin_home.package / "testing" / "__init__.py"
        for lineno, text in _strings(path):
            if "include_granted_scopes" in text:
                found.append(f"{path.name}:{lineno} include_granted_scopes")
            if _names_a_revoke_endpoint(text):
                (in_the_guard if guard else found).append(f"{path.name}:{lineno} {text.strip()[:60]!r}")
    assert found == []
    assert len(in_the_guard) == 1 and in_the_guard[0].endswith(" '/revoke'")
