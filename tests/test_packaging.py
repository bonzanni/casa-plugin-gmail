"""What an install of the plugin holds.

Casa installs the tree of a commit as `git archive` writes it, and
`.gitattributes` marks what that leaves out. The sign-in library under
`server/casa_google_signin/` is part of the running server and must be in
it; the tests, the library's among them, must not.

This archives the last commit with the attributes of the working tree, so
it needs a git checkout and is skipped without one.
"""
import io
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _git(*args: str) -> bytes:
    try:
        done = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, timeout=120)
    except OSError:
        pytest.skip("git is not installed")
    if done.returncode != 0:
        pytest.skip(f"not a git checkout with a commit: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def test_an_install_holds_the_server_and_the_sign_in_library_and_no_tests():
    tracked = {path for path in _git("ls-files", "-z").decode().split("\0") if path}
    with tarfile.open(fileobj=io.BytesIO(_git("archive", "--worktree-attributes", "--format=tar", "HEAD"))) as tar:
        shipped = {member.name for member in tar.getmembers() if member.isfile()}

    assert {"server/server.py", "server/signin_config.py", "server/sent_log.py",
            "server/gmail_client.py", "server/requirements.txt",
            ".claude-plugin/plugin.json", ".mcp.json", "mcpb.json", "README.md", "LICENSE",
            "skills/gmail/SKILL.md"} <= shipped
    library = {path for path in tracked if path.startswith("server/casa_google_signin/")}
    assert {"server/casa_google_signin/__init__.py", "server/casa_google_signin/VERSION",
            "server/casa_google_signin/SHA256SUMS", "server/casa_google_signin/REQUIRES"} <= library
    assert library <= shipped
    assert {path for path in tracked if path.startswith("server/")} <= shipped       # the vendored dependencies too

    assert "tests/signin/test_signin_vendored.py" in tracked and "tests/test_server.py" in tracked
    assert not [path for path in shipped if path.startswith("tests/") or path == "tests"]
