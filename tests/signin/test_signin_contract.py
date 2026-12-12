"""The on-disk format is a contract from library 0.1.0 on.

A data directory written by 0.1.0 must be read by every later version with
the user still signed in. `golden/v4-0.1.0/` holds such directories, byte
for byte as 0.1.0's own writers left them (`tools/make_golden.py`, run once);
no test writes into it and nothing regenerates it. A failure here means the
format changed: either the change is a mistake, or it is a decision, which
gets a new golden directory beside this one and a line in the changelog.

Four things are pinned:

- `SHAPES` lists every shape of every key the 0.1.0 writers can produce, and
  the golden set holds each at least once. A shape with no golden file, or a
  golden value whose shape is not listed, is a failing test.
- Each golden directory, copied, is read as what it is: the sign-in is
  brought into service, the stage is finished, the notice is relayed.
- Both golden link metas are accepted.
- Today's writers write exactly the golden key sets and only listed shapes.
"""
import hashlib
import json
import math
import re
import shutil
from pathlib import Path

import pytest

from casa_google_signin import records, token_store
from casa_google_signin.auth_flow import start
from casa_google_signin.locks import LOCK_NAME, collect_lock
from casa_google_signin.records import Owner
from casa_google_signin.testing.example import EXAMPLE_CONFIG
from casa_google_signin.token_store import ACTIVE_NAME, EPOCH_NAME, NOTICE_NAME, STAGED_NAME

GOLDEN = Path(__file__).with_name("golden") / "v4-0.1.0"
DIRECTORIES = ("fresh", "erased", "staged", "dropped")
LINK_META = "link-meta.json"

A = "a@example.com"
B = "b@example.com"
CLIENT = "client-example"
SCOPES = EXAMPLE_CONFIG.scopes

# ── Every shape of every key ─────────────────────────────────────────────────

ABSENT = "absent"
RECORD = "a v4 record"
_FLOW = re.compile(r"[0-9a-f]{64}")
_DISPOSITION = re.compile(r"\S+")     # as the notice reader takes it: no whitespace
_FILES = (ACTIVE_NAME, STAGED_NAME, NOTICE_NAME, EPOCH_NAME, LOCK_NAME)
NOTICE = "a notice"                 # each entry of the notice file's list
META = "a link meta"                # each entry of link-meta.json

# {(where, key): the shapes the 0.1.0 writers can produce}. A key of None is
# the file itself. A shape is the JSON type, absence included, plus every
# distinction a reader treats differently.
SHAPES = {
    (ACTIVE_NAME, None): {ABSENT, RECORD},
    (STAGED_NAME, None): {ABSENT, RECORD},
    (NOTICE_NAME, None): {ABSENT, RECORD},              # unlinked when empty, never an empty list
    (EPOCH_NAME, None): {ABSENT, "a bare integer of several digits"},
    (LOCK_NAME, None): {"an empty file"},

    (ACTIVE_NAME, "v"): {"int 4"},
    (ACTIVE_NAME, "refresh_token"): {"non-empty str"},
    (ACTIVE_NAME, "flow"): {"64 lower-case hex"},
    (ACTIVE_NAME, "generation"): {"float > 0"},
    (ACTIVE_NAME, "account"): {"non-empty lower-cased str"},
    (ACTIVE_NAME, "scopes"): {"list of 1 or more str"},
    (ACTIVE_NAME, "epoch"): {"int 0", "int of several digits"},
    (ACTIVE_NAME, "owner"): {"address and client"},
    (ACTIVE_NAME, "committed_ts"): {"float > 0"},

    (STAGED_NAME, "v"): {"int 4"},
    (STAGED_NAME, "refresh_token"): {"non-empty str"},
    (STAGED_NAME, "flow"): {"64 lower-case hex"},
    (STAGED_NAME, "generation"): {"float > 0"},
    (STAGED_NAME, "scopes"): {"list of 1 or more str", "empty list"},
    (STAGED_NAME, "staged_ts"): {"float > 0"},
    (STAGED_NAME, "epoch"): {"int 0", "int of several digits"},
    (STAGED_NAME, "verdict"): {"null", "verdict naming an account", "verdict with a null account"},
    (STAGED_NAME, "owner"): {"address and client"},

    (NOTICE_NAME, "v"): {"int 4"},
    (NOTICE_NAME, "notices"): {"list of 1 or more notices"},
    (NOTICE, "key"): {"<flow>:connected", "<flow>:<another disposition>"},
    (NOTICE, "message"): {"non-empty str"},
    (NOTICE, "offered"): {"int 0", "int 1 or more"},
    (NOTICE, "epoch"): {"int 0", "int of several digits"},
    (NOTICE, "owner"): {"address and client"},

    (META, "kind"): {"<slug>-oauth"},
    (META, "v"): {"int 2"},
    (META, "epoch"): {"int 0", "int of several digits"},
    (META, "owner"): {"address and client"},
}


def _is_int(value) -> bool:
    return type(value) is int


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _lower(value) -> bool:
    return _text(value) and value == value.strip().lower()


def _positive_float(value) -> bool:
    return type(value) is float and math.isfinite(value) and value > 0


def _epoch_shape(value) -> str | None:
    if not _is_int(value) or value < 0:
        return None
    if value == 0:
        return "int 0"
    return "int of several digits" if value >= 10 else "int of one digit"


def shape_of(where: str, key, value) -> str:
    """The shape of `value` under `key` in `where`, in SHAPES' words; for a
    key of None, `value` is the file's bytes, or ABSENT. Anything the table
    has no word for comes back as "unlisted: ...", which no entry holds."""
    shape = _shape(where, key, value)
    return shape if shape is not None else f"unlisted: {value!r}"


def _shape(where, key, value):
    if value is ABSENT:
        return ABSENT
    if key is None:
        if where == LOCK_NAME:
            return "an empty file" if value == b"" else None
        if where == EPOCH_NAME:
            text = value.decode("utf-8")
            if not re.fullmatch(r"[1-9][0-9]*|0", text):
                return None
            return "a bare integer of several digits" if len(text) > 1 else "a bare integer of one digit"
        return RECORD if isinstance(json.loads(value), dict) else None
    if key == "v":
        return f"int {value}" if _is_int(value) else None
    if key in ("refresh_token", "message"):
        return "non-empty str" if _text(value) else None
    if key == "flow":
        return "64 lower-case hex" if isinstance(value, str) and _FLOW.fullmatch(value) else None
    if key in ("generation", "committed_ts", "staged_ts"):
        return "float > 0" if _positive_float(value) else None
    if key == "account":
        return "non-empty lower-cased str" if _lower(value) else None
    if key == "scopes":
        if not isinstance(value, list) or not all(_text(scope) for scope in value):
            return None
        return "list of 1 or more str" if value else "empty list"
    if key == "epoch":
        return _epoch_shape(value)
    if key == "owner":
        whole = (isinstance(value, dict) and set(value) == {"address", "client"}
                 and _lower(value["address"]) and _text(value["client"]))
        return "address and client" if whole else None
    if key == "verdict":
        if value is None:
            return "null"
        if not (isinstance(value, dict) and set(value) == {"disposition", "message", "account"}
                and _text(value["disposition"]) and _text(value["message"])):
            return None
        if value["account"] is None:
            return "verdict with a null account"
        return "verdict naming an account" if _lower(value["account"]) else None
    if key == "notices":
        whole = isinstance(value, list) and value and all(isinstance(item, dict) for item in value)
        return "list of 1 or more notices" if whole else None
    if key == "key":
        flow, _, disposition = value.partition(":") if isinstance(value, str) else ("", "", "")
        if not _FLOW.fullmatch(flow) or not _DISPOSITION.fullmatch(disposition):
            return None
        return "<flow>:connected" if disposition == "connected" else "<flow>:<another disposition>"
    if key == "offered":
        if not _is_int(value) or value < 0:
            return None
        return "int 0" if value == 0 else "int 1 or more"
    if key == "kind":
        return "<slug>-oauth" if value == f"{EXAMPLE_CONFIG.slug}-oauth" else None
    return None


def _keys(where: str) -> set[str]:
    return {key for place, key in SHAPES if place == where and key is not None}


def _shapes_in(where: str, record: dict, seen: dict) -> None:
    """Every key the table lists for `where`, and every key `record` has."""
    for key in _keys(where) | set(record):
        seen.setdefault((where, key), set()).add(shape_of(where, key, record.get(key, ABSENT)))


def shapes_of_directory(directory: Path, seen: dict) -> None:
    for name in _FILES:
        path = directory / name
        data = path.read_bytes() if path.exists() else ABSENT
        seen.setdefault((name, None), set()).add(shape_of(name, None, data))
        if data is ABSENT or name in (EPOCH_NAME, LOCK_NAME):
            continue
        record = json.loads(data)
        _shapes_in(name, record, seen)
        for notice in record.get("notices", []) if name == NOTICE_NAME else []:
            _shapes_in(NOTICE, notice, seen)
    stray = {path.name for path in directory.iterdir()} - set(_FILES)
    assert not stray, f"{directory.name}/ holds files the format does not name: {sorted(stray)}"


def _golden(directory: str, name: str):
    return json.loads((GOLDEN / directory / name).read_text(encoding="utf-8"))


def _link_metas() -> list[dict]:
    return json.loads((GOLDEN / LINK_META).read_text(encoding="utf-8"))


def test_every_shape_has_a_golden_file():
    """The table against the golden set, both ways: a shape the writers can
    produce with no golden file holding it, and a golden value of a shape the
    table does not list, each fail here."""
    assert {path.name for path in GOLDEN.iterdir()} == {*DIRECTORIES, LINK_META}
    seen: dict = {}
    for directory in DIRECTORIES:
        shapes_of_directory(GOLDEN / directory, seen)
    for meta in _link_metas():
        _shapes_in(META, meta, seen)
    assert seen == SHAPES


def test_the_classifier_has_no_word_for_what_the_table_does_not_list():
    """What makes the test above mean something: a value outside every
    listed shape is not quietly filed under one of them."""
    flow = "ab" * 32
    for where, key, value in [
        (ACTIVE_NAME, "v", 3), (ACTIVE_NAME, "v", "4"), (ACTIVE_NAME, "generation", 1800000010),
        (ACTIVE_NAME, "generation", 0.0), (ACTIVE_NAME, "generation", "1800000010.0"),
        (ACTIVE_NAME, "account", "A@example.com"), (ACTIVE_NAME, "account", None),
        (ACTIVE_NAME, "epoch", True), (ACTIVE_NAME, "epoch", -1), (ACTIVE_NAME, "epoch", "0"),
        (ACTIVE_NAME, "epoch", 5), (ACTIVE_NAME, "flow", flow.upper()), (ACTIVE_NAME, "flow", "ab"),
        (ACTIVE_NAME, "owner", {"address": A}), (ACTIVE_NAME, "owner", {"address": A, "client_id": "c"}),
        (ACTIVE_NAME, "owner", {"address": A, "client": CLIENT, "extra": 1}),
        (ACTIVE_NAME, "committed", 1.0), (ACTIVE_NAME, "scopes", "openid"),
        (STAGED_NAME, "verdict", {}), (STAGED_NAME, "verdict", {"disposition": "x", "message": "y"}),
        (STAGED_NAME, "verdict", False), (NOTICE_NAME, "notices", []), (NOTICE, "key", flow),
        (NOTICE, "key", "short:connected"), (NOTICE, "offered", "0"), (NOTICE, "offered", False),
        (META, "kind", "other-oauth"), (META, "v", 1), (EPOCH_NAME, None, b"12\n"),
        (EPOCH_NAME, None, b"0x0c"), (EPOCH_NAME, None, b"012"), (LOCK_NAME, None, b"1"),
        # Values the readers refuse, though each looks like a listed shape.
        (ACTIVE_NAME, "generation", float("inf")), (ACTIVE_NAME, "generation", float("nan")),
        (ACTIVE_NAME, "committed_ts", float("inf")), (STAGED_NAME, "generation", float("inf")),
        (STAGED_NAME, "staged_ts", float("inf")), (NOTICE, "key", f"{flow}:wrong account"),
        (NOTICE, "key", f"{flow}:connected "), (NOTICE, "key", f"{flow}:a\tb"), (NOTICE, "key", f"{flow}:"),
    ]:
        assert shape_of(where, key, value) not in SHAPES.get((where, key), set()), (where, key, value)
    assert shape_of(ACTIVE_NAME, "account", ABSENT) == ABSENT
    assert shape_of(EPOCH_NAME, None, b"7") not in SHAPES[(EPOCH_NAME, None)]


# A value of every kind the readers tell apart, for the test below.
_FLOW_EXAMPLE = "ab" * 32
_PROBES = (
    None, True, False, 0, 1, 4, 2, 12, -1, 0.0, -1.0, 1800000010.0, float("inf"), float("-inf"),
    float("nan"), "", " ", "x", "a b", "A@example.com", A, f" {A} ", _FLOW_EXAMPLE,
    _FLOW_EXAMPLE.upper(), f"{_FLOW_EXAMPLE}:connected", f"{_FLOW_EXAMPLE}:wrong_account",
    f"{_FLOW_EXAMPLE}:wrong account", f"{_FLOW_EXAMPLE}: connected", f"{_FLOW_EXAMPLE}:a:b",
    f"{EXAMPLE_CONFIG.slug}-oauth", [], ["openid"], [""], ["openid", 1], {},
    {"address": A, "client": CLIENT}, {"address": " ", "client": CLIENT}, {"address": A, "client": ""},
    {"disposition": "wrong_account", "message": "m", "account": None},
    {"disposition": "wrong_account", "message": "m", "account": B},
    {"disposition": "wrong_account", "message": "m", "account": ""},
)


def _readers():
    """(where, a golden record of that kind, whether the reader reads it)."""
    notice = _golden("erased", NOTICE_NAME)["notices"][0]
    yield ACTIVE_NAME, _golden("fresh", ACTIVE_NAME), lambda raw: records.parse_active(raw) is not None
    yield STAGED_NAME, _golden("staged", STAGED_NAME), lambda raw: records.parse_staged(raw) is not None
    yield NOTICE, notice, lambda raw: len(records.parse_notices({"v": 4, "notices": [raw]})) == 1
    yield META, _link_metas()[0], lambda raw: records.parse_link_meta(raw, EXAMPLE_CONFIG.slug) is not None


def test_the_classifier_is_no_laxer_than_the_readers():
    """Every value the table files under a listed shape is one the reader
    reads: one key of a golden record at a time is swapped for each probe,
    and a record whose every key keeps a listed shape must still be read."""
    for where, golden, reads in _readers():
        assert reads(golden), where
        for key in _keys(where):
            for value in _PROBES:
                record = {**golden, key: value}
                if all(shape_of(where, k, record.get(k, ABSENT)) in SHAPES[(where, k)]
                       for k in _keys(where)):
                    assert reads(record), (where, key, value)


# ── Each golden directory is still what it was ───────────────────────────────

@pytest.fixture
def golden_world(signin_world):
    """`golden_world(name)`: the test world on a copy of that golden
    directory, in the session that made it, with Google still holding the
    grants the directory's tokens stand for."""
    def make(name: str):
        world = signin_world
        shutil.copytree(GOLDEN / name, world.dir)
        world.configure(A)
        for token, account in [("rt-golden-fresh", A), ("rt-golden-erased", A),
                               ("rt-golden-erased-other", B), ("rt-golden-staged", A)]:
            world.google.issue(token, account, client=CLIENT, scopes=SCOPES)
        return world
    return make


def _offered(world) -> list[int]:
    return [notice["offered"] for notice in world.raw("notices")["notices"]]


@pytest.mark.parametrize("name", DIRECTORIES)
def test_a_0_1_0_data_directory_is_still_signed_in(golden_world, name):
    world = golden_world(name)
    before = world.files()
    assert set(before) == {path.name for path in (GOLDEN / name).iterdir()}

    if name == "fresh":
        # Never erased: no epoch file, and a record of epoch 0 is current.
        stored = _golden(name, ACTIVE_NAME)
        notice, = _golden(name, NOTICE_NAME)["notices"]
        assert EPOCH_NAME not in before and world.store.epoch() == 0
        assert world.recover() == "none"
        assert world.google.refreshes == [("rt-golden-fresh", CLIENT)]
        assert world.auth.in_service and world.auth.active_refresh_token == stored["refresh_token"]
        assert world.auth.active_generation == stored["generation"] == 1800000010.0
        assert world.auth.active_scopes == SCOPES and world.auth.google_grant()[0]
        # Its "connected" notice holds, and a collect relays it for the first time.
        assert world.collect() == {"status": "ok", "messages": [notice["message"]], "promoted": False}
        assert notice["message"] == "Example connected as a@example.com."
        assert _offered(world) == [1] and world.files()[ACTIVE_NAME] == before[ACTIVE_NAME]

    elif name == "erased":
        # Erased twelve times, then signed in by a recovery, whose "connected"
        # notice a collect relayed once. Another account's sign-in was then
        # decided on by a recovery that queued its notice and stopped before
        # the ack: the stage is still there, its notice not yet relayed.
        stage = _golden(name, STAGED_NAME)
        connected, refused = _golden(name, NOTICE_NAME)["notices"]
        assert (connected["offered"], refused["offered"]) == (1, 0)
        assert connected["message"] == "Example connected as a@example.com."
        assert refused["message"] == stage["verdict"]["message"] and B in refused["message"]
        assert world.store.epoch() == 12
        assert world.recover() == "settled"
        assert world.google.refreshes == [("rt-golden-erased", CLIENT)]       # nothing else was asked
        assert world.google.identity_calls == [] and world.google.exchanges == []
        assert world.auth.in_service and world.auth.active_refresh_token == "rt-golden-erased"
        assert world.auth.active_epoch == 12 and world.auth.google_grant()[0]
        assert world.casa.acked == [stage["flow"]] and STAGED_NAME not in world.files()
        assert world.files()[NOTICE_NAME] == before[NOTICE_NAME]              # no second notice for it
        # Both notices hold: the sign-in is still the stored one, and the
        # refusal is of this epoch. A collect relays them in the order queued.
        assert world.collect() == {"status": "ok", "promoted": False,
                                   "messages": [connected["message"], refused["message"]]}
        assert _offered(world) == [2, 1]
        assert world.files()[ACTIVE_NAME] == before[ACTIVE_NAME]
        assert world.files()[EPOCH_NAME] == b"12"

    elif name == "staged":
        # Stopped right after the first grant was staged: the recovery
        # connects exactly that grant.
        stage = _golden(name, STAGED_NAME)
        assert stage["verdict"] is None
        assert world.recover() == "promoted"
        stored = world.raw("active")
        assert (stored["refresh_token"], stored["flow"], stored["generation"]) == \
            ("rt-golden-staged", stage["flow"], stage["generation"])
        assert stored["account"] == A and stored["epoch"] == 0 and stored["scopes"] == stage["scopes"]
        assert stored["owner"] == stage["owner"] == {"address": A, "client": CLIENT}
        assert world.auth.in_service and world.auth.active_refresh_token == "rt-golden-staged"
        assert world.casa.acked == [stage["flow"]] and STAGED_NAME not in world.files()
        assert world.collect()["messages"] == ["Example connected as a@example.com."]

    else:
        # A grant for which Google named no scope, already decided on: it
        # is finished without asking Google anything, and the user is told.
        stage = _golden(name, STAGED_NAME)
        assert stage["scopes"] == [] and stage["verdict"]["disposition"] == "missing_scopes"
        assert world.recover() == "settled"
        assert world.google.refreshes == [] and world.google.identity_calls == []
        assert world.google.exchanges == []
        assert world.casa.acked == [stage["flow"]]
        assert STAGED_NAME not in world.files() and ACTIVE_NAME not in world.files()
        assert world.collect() == {"status": "ok", "messages": [stage["verdict"]["message"]],
                                   "promoted": False}
        assert not world.auth.in_service


def test_a_decided_stage_is_finished_by_a_collect_alone(golden_world):
    """`dropped/` again, without a recovery first: the pass that finds the
    decision finishes it and says so itself."""
    world = golden_world("dropped")
    stage = _golden("dropped", STAGED_NAME)
    assert world.collect() == {"status": "ok", "messages": [stage["verdict"]["message"]],
                               "promoted": False}
    assert world.google.refreshes == [] and world.casa.acked == [stage["flow"]]
    assert set(world.files()) == {LOCK_NAME}


def _digest() -> str:
    digest = hashlib.sha256()
    for path in sorted(path for path in GOLDEN.rglob("*") if path.is_file()):
        digest.update(path.relative_to(GOLDEN).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def test_the_golden_set_is_the_one_0_1_0_wrote(golden_world):
    """Thirteen files, byte for byte, before and after a test ran on a copy.
    The set is never edited or written again: a format change adds a
    directory beside it."""
    assert _digest() == "8e94b220f3bad77022263ab4c58d1a60c9f4b2f61d3994bb084f871a35603828"
    for name in DIRECTORIES:
        (GOLDEN / name / LOCK_NAME).read_bytes()
    world = golden_world("erased")
    world.recover()
    world.collect()
    world.erase()
    assert _digest() == "8e94b220f3bad77022263ab4c58d1a60c9f4b2f61d3994bb084f871a35603828"


# ── The link meta ────────────────────────────────────────────────────────────

def test_link_meta_v2_is_accepted():
    first, second = _link_metas()
    owner = Owner(A, CLIENT)
    assert records.parse_link_meta(first, "example") == (0, owner)
    assert records.parse_link_meta(second, "example") == (12, owner)
    assert records.parse_link_meta(first, "another") is None      # another plugin's link is not this one's


@pytest.mark.parametrize("which, erases", [(0, 0), (1, 12)], ids=["epoch-0", "epoch-12"])
def test_a_link_with_a_golden_meta_connects_in_its_epoch(signin_world, which, erases):
    world = signin_world
    world.configure(A)
    world.recover()
    for _ in range(erases):
        world.erase()
    flow = world.attempt("rt-new", meta=_link_metas()[which])
    out = world.collect()
    assert out["promoted"] and world.casa.acked == [flow]
    assert world.raw("active")["epoch"] == erases and world.raw("active")["refresh_token"] == "rt-new"


# ── Today's writers write exactly this ───────────────────────────────────────

def _all_keys(record) -> dict:
    """The key set of a record, with the key sets of the objects in it."""
    out = {"": set(record)}
    for key, value in record.items():
        if isinstance(value, dict):
            out[key] = set(value)
        elif isinstance(value, list) and value and isinstance(value[0], dict):
            for item in value:
                assert set(item) == set(value[0])
                for inner, nested in item.items():
                    if isinstance(nested, dict):
                        out[f"{key}[].{inner}"] = set(nested)
            out[f"{key}[]"] = set(value[0])
    return out


def _written_as(world, slot: str, golden: dict, where: str) -> dict:
    """The file the writer just wrote: exactly the golden record's keys,
    nested ones included, and every value of a listed shape."""
    written = world.raw(slot)
    assert _all_keys(written) == _all_keys(golden)
    seen: dict = {}
    _shapes_in(where, written, seen)
    for notice in written.get("notices", []) if where == NOTICE_NAME else []:
        _shapes_in(NOTICE, notice, seen)
    for place, shapes in seen.items():
        assert shapes <= SHAPES[place], (place, shapes)
    return written


def test_the_writers_write_exactly_the_golden_shape(signin_world, monkeypatch):
    world = signin_world
    world.configure(A)
    store, owner = world.store, world.auth.owner
    flow, other = "ab" * 32, "cd" * 32
    golden_stage = {name: _golden(name, STAGED_NAME) for name in ("staged", "erased", "dropped")}

    with collect_lock(world.dir):
        # A new stage is undecided: a JSON null, not an empty object or a missing key.
        store.stage("rt-1", flow, 1800000010.0, SCOPES, owner)
        written = _written_as(world, "staged", golden_stage["staged"], STAGED_NAME)
        assert written["verdict"] is None and "verdict" in written
        assert b'"verdict": null' in world.files()[STAGED_NAME]
        assert type(written["generation"]) is float and type(written["epoch"]) is int

        # The decision on it, naming an account and not.
        store.record_verdict(flow, "wrong_account", "Not connected.", account=B)
        assert _written_as(world, "staged", golden_stage["erased"], STAGED_NAME)["verdict"] == {
            "disposition": "wrong_account", "message": "Not connected.", "account": B}
        store.stage("rt-1", flow, 1800000010.0, (), owner)                # Google named no scope
        store.record_verdict(flow, "missing_scopes", "Not connected.")
        written = _written_as(world, "staged", golden_stage["dropped"], STAGED_NAME)
        assert written["scopes"] == [] and written["verdict"]["account"] is None

        # The stored sign-in, by a promotion and by a direct write.
        store.stage("rt-1", flow, 1800000010.0, SCOPES, owner)
        promoted = store.promote(flow, A)
        written = _written_as(world, "active", _golden("fresh", ACTIVE_NAME), ACTIVE_NAME)
        assert type(written["generation"]) is float and type(written["committed_ts"]) is float
        store.write_active(promoted)
        _written_as(world, "active", _golden("fresh", ACTIVE_NAME), ACTIVE_NAME)

        # Notices: the "connected" one, another one, and an offer counted.
        store.queue_notice(records.notice_key(flow, records.CONNECTED), "Connected.", owner)
        _written_as(world, "notices", _golden("fresh", NOTICE_NAME), NOTICE_NAME)
        store.queue_notice(records.notice_key(other, "wrong_account"), "Not connected.", owner)
        store.record_notices_offered(owner)
        written = _written_as(world, "notices", _golden("erased", NOTICE_NAME), NOTICE_NAME)
        assert [notice["offered"] for notice in written["notices"]] == [1, 1]

        # The epoch: a bare decimal integer, also when it gains a digit.
        (world.dir / EPOCH_NAME).write_text("9")
        assert store.bump_epoch() == 10
        text = (world.dir / EPOCH_NAME).read_text()
        assert text == "10" and json.loads(text) == 10
        assert shape_of(EPOCH_NAME, None, text.encode()) in SHAPES[(EPOCH_NAME, None)]
        for _ in range(2):
            store.bump_epoch()
        assert (world.dir / EPOCH_NAME).read_bytes() == (GOLDEN / "erased" / EPOCH_NAME).read_bytes()

        # Records made after erases carry that epoch, as the golden ones do.
        store.stage("rt-2", other, 1800000040.0, SCOPES, owner)
        assert _written_as(world, "staged", golden_stage["staged"], STAGED_NAME)["epoch"] == 12
        store.record_verdict(other, "wrong_account", "Not connected.", account=B)
        assert _written_as(world, "staged", golden_stage["erased"], STAGED_NAME)["epoch"] == 12
        store.stage("rt-2", other, 1800000040.0, SCOPES, owner)
        store.promote(other, A)
        assert _written_as(world, "active", _golden("erased", ACTIVE_NAME), ACTIVE_NAME)["epoch"] == 12

    # The link meta, as `start` hands it to Casa.
    start(world.auth, world.cb)
    meta = world.casa.minted[-1]
    assert meta == _link_metas()[1]
    seen: dict = {}
    _shapes_in(META, meta, seen)
    assert all(shapes <= SHAPES[place] for place, shapes in seen.items())

    # The lock is an empty file, and nothing else is in the directory.
    assert world.files()[LOCK_NAME] == b""
    assert set(world.files()) == {LOCK_NAME, EPOCH_NAME, ACTIVE_NAME, NOTICE_NAME}


class _Clock:
    """The clock the golden set was made with: two seconds after the link's
    mint time, half a second further at each reading."""

    def __init__(self, minted: float = 1800000010.0):
        self.now = minted + 2.0

    def __call__(self) -> float:
        self.now += 0.5
        return self.now


@pytest.mark.parametrize("name, slot", [("fresh", ACTIVE_NAME), ("staged", STAGED_NAME)])
def test_the_flows_write_the_golden_bytes_again(signin_world, monkeypatch, name, slot):
    """The sequence that made the golden record, run on today's code with
    the same clock, writes the same bytes: nothing drifted that the key sets
    and shapes above would miss (key order, spacing, a number's spelling).
    Only the two records that carry no sentence are compared this way, so a
    reworded sentence is not mistaken for a change of format."""
    world = signin_world
    world.configure(A)
    monkeypatch.setattr(token_store.time, "time", _Clock())
    world.attempt(f"rt-golden-{name}", state=f"golden-{name}")
    world.google.identity_down = True
    assert world.collect()["status"] == "retry_later"
    world.google.identity_down = False
    if name == "fresh":
        assert world.recover() == "promoted"
    assert world.files()[slot] == (GOLDEN / name / slot).read_bytes()
