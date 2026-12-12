"""Nothing is ever revoked at Google.

Google's revoke endpoint ends every client of the Google Cloud project, so
in a project the Gmail, Calendar and Drive plugins share, one revoke signs
all three out. A token the plugin lets go of is deleted instead.

The sign-in library carries its own checks of this (`tests/signin/`): its
source is scanned for a revoke URL, and one test drives every path of the
sign-in under the network guard. What is checked here is the plugin's own
part: none of its modules holds a revoke URL, and a sign-in driven through
the server's tools, from setup to the full erase, asks for none.
"""
import json
import re
from pathlib import Path

import server
from casa_google_signin.testing.fake_casa import state_hash
from helpers import OP
from signin_config import CONFIG

SERVER = Path(__file__).resolve().parent.parent / "server"
# A revoke URL or path, not the word: prose that says a token is never
# revoked does not match.
_REVOKE_PATH = re.compile(r"/revoke(?![\w-])")


def _own_modules():
    """The plugin's own modules: everything in server/ but the vendored
    dependencies and the sign-in library, which has this check of its own."""
    return sorted(path for path in SERVER.glob("*.py"))


def test_no_module_of_the_plugin_holds_a_revoke_url():
    modules = _own_modules()
    assert {"server.py", "signin_config.py", "gmail_client.py", "sent_log.py"} <= {
        path.name for path in modules}
    found = [f"{path.name}:{number}: {line.strip()}"
             for path in modules
             for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
             if _REVOKE_PATH.search(line)]
    assert found == []


def test_the_pattern_matches_a_revoke_url_and_not_the_word():
    for text in ('URL = "https://oauth2.googleapis.com/revoke"',
                 "'https://accounts.google.com/o/oauth2/revoke?token='"):
        assert _REVOKE_PATH.search(text), text
    for text in ("# the plugin never asks Google to revoke a token", '"/revoked"'):
        assert not _REVOKE_PATH.search(text), text


def test_no_tool_asks_google_to_revoke_from_the_first_setup_to_the_full_erase(server_world,
                                                                              no_network):
    world = server_world.world
    server_world.rest.list_send_as.return_value = []
    json.loads(server.setup_gmail())                         # a link, used: the first sign-in
    state, _meta = world.casa.mints[-1]
    world.google.code("code-A", "rt-A", OP, CONFIG.scopes)
    world.casa.redirect(state_hash(state), [["code", "code-A"]])
    assert json.loads(server.gmail_auth_collect())["promoted"]
    assert json.loads(server.list_send_as()) == []
    world.attempt("rt-B")                                    # a second sign-in, which replaces the first
    assert json.loads(server.gmail_auth_collect())["promoted"]
    assert json.loads(server.list_send_as()) == []
    world.attempt("rt-jo", account="jo@example.org")         # a sign-in with the wrong account
    assert not json.loads(server.gmail_auth_collect())["promoted"]
    assert json.loads(server.erase_gmail_data())["erasure"] == "complete"
    assert json.loads(server.erase_gmail())["erasure"] == "complete"

    held = world.held()
    assert not any(token in held for token in ("rt-A", "rt-B", "rt-jo"))      # let go of: deleted here
    assert all(world.google.works(token) for token in ("rt-A", "rt-B", "rt-jo"))   # and still valid at Google
    assert no_network.revokes == [] and no_network.attempts == []
