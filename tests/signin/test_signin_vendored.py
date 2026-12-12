"""The vendored copy is exactly what the manifest says, and nothing else.

In a plugin these files are `server/casa_google_signin/` and `tests/signin/`;
in the library repository they are `src/casa_google_signin/` and `tests/`,
and the same checks say whether the committed manifest is current. A file
edited in a plugin fails check 1, a file added fails check 2. A file edited
together with its manifest line passes both; only the plugin CI's check
against the release tag (`tools/vendor.py check`) catches that.
"""
import dataclasses
import hashlib
import importlib.metadata
import re

import pytest

import casa_google_signin

PACKAGE_PREFIX = "server/casa_google_signin/"
TESTS_PREFIX = "tests/signin/"
_LINE = re.compile(r"^([0-9a-f]{64})  (\S(?:.*\S)?)$")
_CACHE_DIRS = {"__pycache__", ".pytest_cache"}


def _local(home, plugin_path: str):
    """Where a manifest path lives in this home."""
    if plugin_path.startswith(PACKAGE_PREFIX):
        return home.package / plugin_path[len(PACKAGE_PREFIX):]
    if plugin_path.startswith(TESTS_PREFIX):
        return home.tests / plugin_path[len(TESTS_PREFIX):]
    raise AssertionError(f"manifest path outside the two vendored roots: {plugin_path}")


def _manifest(home) -> dict[str, str]:
    raw = (home.package / "SHA256SUMS").read_bytes()
    assert raw.endswith(b"\n") and b"\r" not in raw, "the manifest is LF-terminated lines"
    entries = {}
    paths = []
    for line in raw.decode("utf-8").splitlines():
        match = _LINE.match(line)
        assert match, f"not a manifest line: {line!r}"
        digest, path = match.groups()
        assert path not in entries, f"listed twice: {path}"
        entries[path] = digest
        paths.append(path)
    assert paths == sorted(paths), "the manifest is sorted by path"
    return entries


def _files_under(home, root, prefix: str) -> set[str]:
    """Files inside a cache directory are left out; a file called
    __pycache__ is content. A .pyc anywhere else is left out in the
    library's own tree, as the manifest writer does, and counted in a
    plugin's copy."""
    out = set()
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if any(part in _CACHE_DIRS for part in rel.parts[:-1]):
            continue
        if not home.in_plugin and path.suffix == ".pyc":
            continue
        if path.is_file():
            out.add(prefix + rel.as_posix())
    return out


def test_every_manifest_line_names_a_file_that_hashes_as_stated(signin_home):
    entries = _manifest(signin_home)
    assert entries, "the manifest lists nothing"
    for path, digest in entries.items():
        local = _local(signin_home, path)
        assert local.is_file(), f"listed but missing: {path}"
        assert hashlib.sha256(local.read_bytes()).hexdigest() == digest, f"changed: {path}"


def test_no_file_is_missing_from_the_manifest(signin_home):
    present = (_files_under(signin_home, signin_home.package, PACKAGE_PREFIX)
               | _files_under(signin_home, signin_home.tests, TESTS_PREFIX))
    present.discard(PACKAGE_PREFIX + "SHA256SUMS")
    assert sorted(present - set(_manifest(signin_home))) == []


@pytest.mark.parametrize("in_plugin", [False, True])
def test_only_files_inside_a_cache_directory_are_left_out(signin_home, tmp_path, in_plugin):
    """Only files inside a __pycache__ or .pytest_cache directory are caches;
    a file named like one is content the manifest must list. A .pyc outside
    __pycache__ is left out in the library's own tree, as the manifest writer
    leaves it out, and counted in a plugin's copy, which must hold exactly
    the release."""
    home = dataclasses.replace(signin_home, vendor=tmp_path / "vendor" if in_plugin else None)
    root = tmp_path / "root"
    (root / "sub" / ".pytest_cache").mkdir(parents=True)
    (root / "__pycache__").write_bytes(b"x")
    (root / "sub" / ".pytest_cache" / "v").write_bytes(b"x")
    (root / "sub" / "__pycache__").mkdir()
    (root / "sub" / "__pycache__" / "m.cpython-311.pyc").write_bytes(b"x")
    (root / "sub" / "m.py").write_bytes(b"x")
    (root / "sub" / "x.pyc").write_bytes(b"x")
    expected = {"p/__pycache__", "p/sub/m.py"} | ({"p/sub/x.pyc"} if in_plugin else set())
    assert _files_under(home, root, "p/") == expected


def test_the_version_is_the_version_file(signin_home):
    assert casa_google_signin.__version__ == (signin_home.package / "VERSION").read_text().strip()


def _requires(home) -> list[tuple[str, str]]:
    pins = []
    for line in (home.package / "REQUIRES").read_text().splitlines():
        name, sep, version = line.partition("==")
        assert sep and name and version and " " not in line, f"not an exact pin: {line!r}"
        pins.append((name, version))
    assert pins, "REQUIRES lists nothing"
    return pins


def _dist_name(name: str) -> str:
    """A distribution name as wheels spell it in a .dist-info directory."""
    return re.sub(r"[-_.]+", "_", name).lower()


def test_every_requirement_is_carried_at_exactly_its_version(signin_home):
    pins = _requires(signin_home)
    if signin_home.in_plugin:
        infos = [p.name for p in signin_home.vendor.glob("*.dist-info")]
        for name, version in pins:
            found = [i for i in infos
                     if _dist_name(i[:-len(".dist-info")].rsplit("-", 1)[0]) == _dist_name(name)]
            assert found == [f"{_dist_name(name)}-{version}.dist-info"], \
                f"server/vendor carries {found} for {name}=={version}"
    else:
        for name, version in pins:
            assert importlib.metadata.version(name) == version, f"{name} installed is not {version}"
        requirements = signin_home.package.parent.parent / "requirements.txt"
        assert requirements.read_text().splitlines() == [f"{n}=={v}" for n, v in pins], \
            "REQUIRES and requirements.txt name the same pins"


@pytest.mark.parametrize("line", [
    "0" * 64 + " server/casa_google_signin/x.py",       # one space
    "0" * 63 + "  server/casa_google_signin/x.py",      # short digest
    "A" * 64 + "  server/casa_google_signin/x.py",      # upper case
])
def test_a_malformed_manifest_line_is_refused(line):
    assert _LINE.match(line) is None
