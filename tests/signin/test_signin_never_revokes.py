"""The library never calls Google's token revoke endpoint.

A revoke ends every sign-in of the Google Cloud project the plugins share, so
no code path may make one. The network guard's revoke hooks only see the
clients they patch; this check is total for the library's own code: no
module of the package outside `testing/` holds a revoke URL, so none can
send one. It matches the URL or path form (`/revoke`), so prose that only
says the word does not trip it.
"""
import re

_REVOKE_PATH = re.compile(r"/revoke(?![\w-])")


def _modules(package):
    for path in sorted(package.rglob("*.py")):
        rel = path.relative_to(package)
        if rel.parts[0] == "testing" or "__pycache__" in rel.parts:
            continue
        yield rel, path


def test_no_library_module_holds_a_revoke_url(signin_home):
    modules = list(_modules(signin_home.package))
    assert modules, "no library module found"
    found = [f"{rel}:{number}: {line.strip()}"
             for rel, path in modules
             for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
             if _REVOKE_PATH.search(line)]
    assert found == []


def test_the_pattern_matches_a_revoke_url_and_not_the_word():
    for text in ('REVOKE_URL = "https://oauth2.googleapis.com/revoke"',
                 "'https://accounts.google.com/o/oauth2/revoke?token=' + t",
                 'path = "/revoke/"'):
        assert _REVOKE_PATH.search(text), text
    for text in ("# plugins never revoke a token", "def revoke_locally():",
                 '"/revoked-grants"', '"/revoke_all"'):
        assert not _REVOKE_PATH.search(text), text
