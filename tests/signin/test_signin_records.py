"""The on-disk format: one schema, written in full and read strictly.

A file or a link that is not exactly in the current format is not a sign-in:
the readers answer "absent" for a missing key, a wrong type, and a value of
the right type that the format excludes. Nothing here reads any other format.
The writers write every key, and refuse to write a record the readers would
not read back, so a sign-in can never be stored in a shape that hides it.
"""
import dataclasses
import json
import math

import pytest

from casa_google_signin import records
from casa_google_signin.records import Credential, Owner

FLOW = "ab" * 32
OTHER_FLOW = "cd" * 32
OWNER = {"address": "a@example.com", "client": "client-example"}
SCOPES = ["openid", "https://www.googleapis.com/auth/example"]

MISSING = object()      # the key is not in the file at all


def _with(base: dict, changes: dict) -> dict:
    out = {**base, **changes}
    return {key: value for key, value in out.items() if value is not MISSING}


def active(**changes) -> dict:
    return _with({
        "v": 4, "refresh_token": "rt-1", "flow": FLOW, "generation": 1765400000.0,
        "account": "a@example.com", "scopes": list(SCOPES), "epoch": 1,
        "owner": dict(OWNER), "committed_ts": 1765400001.0,
    }, changes)


def staged(**changes) -> dict:
    return _with({
        "v": 4, "refresh_token": "rt-1", "flow": FLOW, "generation": 1765400000.0,
        "scopes": list(SCOPES), "staged_ts": 1765400000.5, "epoch": 1, "verdict": None,
        "owner": dict(OWNER),
    }, changes)


def notice(**changes) -> dict:
    return _with({
        "key": f"{FLOW}:connected", "message": "Example connected as a@example.com.",
        "offered": 0, "epoch": 1, "owner": dict(OWNER),
    }, changes)


def notices(*items, **changes) -> dict:
    return _with({"v": 4, "notices": list(items) or [notice()]}, changes)


def link_meta(**changes) -> dict:
    return _with({"kind": "example-oauth", "v": 2, "epoch": 1, "owner": dict(OWNER)}, changes)


ACTIVE = Credential(
    refresh_token="rt-1", flow=FLOW, generation=1765400000.0, account="a@example.com",
    scopes=tuple(SCOPES), epoch=1, owner=Owner("a@example.com", "client-example"),
    committed_ts=1765400001.0)

STAGED = Credential(
    refresh_token="rt-1", flow=FLOW, generation=1765400000.0, account=None,
    scopes=tuple(SCOPES), epoch=1, owner=Owner("a@example.com", "client-example"),
    staged_ts=1765400000.5, verdict=None)


# ── What each key refuses ────────────────────────────────────────────────────
# One list per shape. Every entry is a value the format excludes for that key:
# a wrong type first, then values of the right type outside the shape.

NOT_VERSION_4 = [3, 5, 2, 0, "4", 4.0, True, None, [4]]
NOT_VERSION_2 = [1, 3, 4, "2", 2.0, True, None, [2]]
NOT_TEXT = [None, 5, 1.5, True, ["rt-1"], {"a": 1}, "", " ", "\n\t"]
NOT_A_FLOW = [None, 5, True, [FLOW], "", "ab", "ab" * 31 + "a", "ab" * 32 + "a", "AB" * 32,
              "g" * 64, FLOW + "\n", " " + FLOW, FLOW[:-1] + " "]
NOT_A_TIME = [None, "1765400000.0", True, [1765400000.0], 1765400000, 0, 0.0, -0.0, -1.0,
              float("nan"), float("inf"), float("-inf")]
NOT_AN_EPOCH = [None, "1", 1.0, True, False, [1], -1, -12]
NOT_AN_OWNER = [
    None, "a@example.com", ["a@example.com", "client-example"], {},
    {"address": "a@example.com"}, {"client": "client-example"},
    {"address": "", "client": "client-example"}, {"address": " ", "client": "client-example"},
    {"address": "a@example.com", "client": ""}, {"address": "a@example.com", "client": " "},
    {"address": 5, "client": "client-example"}, {"address": "a@example.com", "client": None},
    {"address": None, "client": "client-example"},
    {"address": "a@example.com", "client_id": "client-example"},
    {"email": "a@example.com", "client": "client-example"},
]
NOT_SCOPES = [None, "openid", {"openid": True}, 5, [5], ["openid", 5], ["openid", None], [""],
              ["openid", " "], [["openid"]]]
NOT_A_VERDICT = [
    "wrong_account", 5, True, [], ["wrong_account"], {},
    {"disposition": "wrong_account", "message": "m"},                        # no account key
    {"disposition": "wrong_account", "account": None},                       # no message
    {"message": "m", "account": None},                                       # no disposition
    {"disposition": "", "message": "m", "account": None},
    {"disposition": "wrong_account", "message": "", "account": None},
    {"disposition": 5, "message": "m", "account": None},
    {"disposition": "wrong_account", "message": None, "account": None},
    {"disposition": "wrong_account", "message": "m", "account": 5},
    {"disposition": "wrong_account", "message": "m", "account": ""},
    {"disposition": "wrong_account", "message": "m", "account": False},
]
NOT_A_NOTICE_KEY = [None, 5, True, "", FLOW, f"{FLOW}:", f":{FLOW}", "connected", f"{FLOW} connected",
                    f"{'AB' * 32}:connected", f"{'ab' * 31}:connected", f"x{FLOW}:connected",
                    f"{FLOW}:connected\n", f"{FLOW}:two words"]
NOT_A_COUNT = [None, "0", 0.0, 1.0, True, False, [0], -1]
NOT_A_KIND = [None, 5, True, "", "example", "oauth", "example-oauth ", "Example-oauth",
              "other-oauth", "example-oauth-2", ["example-oauth"]]

ACTIVE_KEYS = {
    "v": NOT_VERSION_4, "refresh_token": NOT_TEXT, "flow": NOT_A_FLOW, "generation": NOT_A_TIME,
    "account": NOT_TEXT, "scopes": NOT_SCOPES + [[]], "epoch": NOT_AN_EPOCH, "owner": NOT_AN_OWNER,
    "committed_ts": NOT_A_TIME,
}
STAGED_KEYS = {
    "v": NOT_VERSION_4, "refresh_token": NOT_TEXT, "flow": NOT_A_FLOW, "generation": NOT_A_TIME,
    "scopes": NOT_SCOPES, "staged_ts": NOT_A_TIME, "epoch": NOT_AN_EPOCH, "verdict": NOT_A_VERDICT,
    "owner": NOT_AN_OWNER,
}
NOTICE_KEYS = {
    "key": NOT_A_NOTICE_KEY, "message": NOT_TEXT, "offered": NOT_A_COUNT, "epoch": NOT_AN_EPOCH,
    "owner": NOT_AN_OWNER,
}
LINK_META_KEYS = {
    "kind": NOT_A_KIND, "v": NOT_VERSION_2, "epoch": NOT_AN_EPOCH, "owner": NOT_AN_OWNER,
}


def _cases(table: dict) -> list:
    """(key, value) for every excluded value of every key, and the key missing."""
    out = []
    for key, values in table.items():
        out.append(pytest.param(key, MISSING, id=f"{key}-missing"))
        out.extend(pytest.param(key, value, id=f"{key}={value!r}"[:70]) for value in values)
    return out


NOT_A_FILE = [None, 4, "v4", [], [active()], True]


# ── The active record ────────────────────────────────────────────────────────

def test_a_complete_active_record_is_read():
    assert records.parse_active(active()) == ACTIVE


@pytest.mark.parametrize("key, value", _cases(ACTIVE_KEYS))
def test_an_active_record_with_one_key_out_of_shape_is_absent(key, value):
    assert records.parse_active(active(**{key: value})) is None


@pytest.mark.parametrize("raw", NOT_A_FILE, ids=repr)
def test_an_active_file_that_is_not_an_object_is_absent(raw):
    assert records.parse_active(raw) is None


def test_the_test_tables_cover_every_key_of_each_record():
    """A key added to the format without its excluded values would otherwise
    go unnoticed here."""
    assert set(ACTIVE_KEYS) == set(active())
    assert set(STAGED_KEYS) == set(staged())
    assert set(NOTICE_KEYS) == set(notice())
    assert set(LINK_META_KEYS) == set(link_meta())


def test_a_stage_is_not_an_active_record_and_an_active_record_is_not_a_stage():
    # The stage has no account and no commit time; the active record has no
    # stage time and no verdict key.
    assert records.parse_active(staged()) is None
    assert records.parse_staged(active()) is None


@pytest.mark.parametrize("epoch", [0, 1, 12, 10 ** 30], ids=["0", "1", "two digits", "31 digits"])
def test_an_epoch_is_a_non_negative_integer_of_any_width(epoch):
    for parse, raw in ((records.parse_active, active), (records.parse_staged, staged)):
        text = json.dumps(raw(epoch=epoch))
        assert parse(json.loads(text)).epoch == epoch
    assert records.parse_link_meta(link_meta(epoch=epoch), "example")[0] == epoch
    assert records.parse_notices(notices(notice(epoch=epoch)))[0]["epoch"] == epoch


def test_an_address_in_another_letter_case_is_still_read_as_it_is_stored():
    """Letter case is the one thing the reader does not hold a stored value
    to: the record is read, and whoever compares the address normalises it."""
    raw = active(account="A@Example.COM", owner={"address": "A@Example.COM", "client": "client-example"})
    cred = records.parse_active(raw)
    assert cred.account == "A@Example.COM"
    assert cred.owner == Owner("A@Example.COM", "client-example")
    assert cred.owner.same(Owner("a@example.com", "client-example"))


def test_unknown_extra_keys_are_ignored():
    assert records.parse_active(active(later_addition={"x": 1})) == ACTIVE
    assert records.parse_staged(staged(later_addition=[1])) == STAGED
    assert records.parse_notices(notices(notice(later_addition=1), later_addition=2)) == \
        records.parse_notices(notices())
    assert records.parse_link_meta(link_meta(later_addition=1), "example") == \
        records.parse_link_meta(link_meta(), "example")


# ── The stage ────────────────────────────────────────────────────────────────

def test_a_complete_stage_is_read():
    assert records.parse_staged(staged()) == STAGED


@pytest.mark.parametrize("key, value", _cases(STAGED_KEYS))
def test_a_stage_with_one_key_out_of_shape_is_absent(key, value):
    assert records.parse_staged(staged(**{key: value})) is None


@pytest.mark.parametrize("raw", NOT_A_FILE, ids=repr)
def test_a_staged_file_that_is_not_an_object_is_absent(raw):
    assert records.parse_staged(raw) is None


def test_a_stage_may_record_that_google_granted_no_scope():
    assert records.parse_staged(staged(scopes=[])).scopes == ()


@pytest.mark.parametrize("verdict", [
    None,
    {"disposition": "wrong_account", "message": "Not connected.", "account": "b@example.com"},
    {"disposition": "missing_scopes", "message": "Not connected.", "account": None},
], ids=["undecided", "with an account", "without an account"])
def test_every_verdict_a_stage_can_carry_is_read(verdict):
    assert records.parse_staged(staged(verdict=verdict)).verdict == verdict


def test_a_verdict_is_read_as_its_three_keys_only():
    verdict = {"disposition": "terminal", "message": "m", "account": None}
    assert records.parse_staged(staged(verdict={**verdict, "extra": 1})).verdict == verdict


# ── Notices ──────────────────────────────────────────────────────────────────

def test_a_notice_file_is_read_in_order():
    first = notice()
    second = notice(key=f"{OTHER_FLOW}:wrong_account", message="Not connected.", offered=2, epoch=12)
    assert records.parse_notices(notices(first, second)) == [
        {"key": f"{FLOW}:connected", "message": "Example connected as a@example.com.",
         "offered": 0, "epoch": 1, "owner": Owner("a@example.com", "client-example")},
        {"key": f"{OTHER_FLOW}:wrong_account", "message": "Not connected.",
         "offered": 2, "epoch": 12, "owner": Owner("a@example.com", "client-example")},
    ]


@pytest.mark.parametrize("key, value", _cases(NOTICE_KEYS))
def test_a_notice_with_one_key_out_of_shape_is_skipped(key, value):
    good = notice(key=f"{OTHER_FLOW}:terminal")
    read = records.parse_notices(notices(notice(**{key: value}), good))
    assert [item["key"] for item in read] == [f"{OTHER_FLOW}:terminal"]


@pytest.mark.parametrize("entry", [None, "notice", 5, [notice()], True], ids=repr)
def test_a_notice_entry_that_is_not_an_object_is_skipped(entry):
    assert len(records.parse_notices(notices(entry, notice()))) == 1


@pytest.mark.parametrize("raw", NOT_A_FILE + [
    notices(v=3), notices(v=MISSING), notices(v="4"), notices(v=True), notices(v=4.0),
    notices(notices=MISSING), notices(notices=None), notices(notices={"0": notice()}),
    notices(notices="x"),
], ids=lambda raw: repr(raw)[:60])
def test_a_notice_file_not_in_the_current_format_holds_no_notices(raw):
    assert records.parse_notices(raw) == []


def test_the_flow_a_connected_notice_announces():
    assert records.connected_flow(f"{FLOW}:connected") == FLOW
    assert records.connected_flow(f"{FLOW}:wrong_account") is None
    assert records.notice_key(FLOW, "connected") == f"{FLOW}:connected"


# ── Link meta ────────────────────────────────────────────────────────────────

def test_a_link_this_plugin_minted_is_read():
    assert records.parse_link_meta(link_meta(), "example") == \
        (1, Owner("a@example.com", "client-example"))


@pytest.mark.parametrize("key, value", _cases(LINK_META_KEYS))
def test_a_link_with_one_meta_key_out_of_shape_is_not_a_sign_in_link(key, value):
    assert records.parse_link_meta(link_meta(**{key: value}), "example") is None


@pytest.mark.parametrize("meta", [None, "example-oauth", [], 2, True], ids=repr)
def test_a_link_whose_meta_is_not_an_object_is_not_a_sign_in_link(meta):
    assert records.parse_link_meta(meta, "example") is None


def test_a_link_of_another_plugin_is_not_this_plugins():
    assert records.parse_link_meta(link_meta(), "other") is None
    assert records.parse_link_meta(link_meta(kind="other-oauth"), "other") is not None


# ── The writers ──────────────────────────────────────────────────────────────

def test_the_active_payload_is_exactly_the_format():
    assert records.active_payload(ACTIVE) == active()


def test_the_staged_payload_is_exactly_the_format():
    assert records.staged_payload(STAGED) == staged()
    verdict = {"disposition": "wrong_account", "message": "Not connected.", "account": "b@example.com"}
    decided = dataclasses.replace(STAGED, verdict=verdict)
    assert records.staged_payload(decided) == staged(verdict=verdict)


def test_an_undecided_stage_is_written_with_a_null_verdict():
    text = json.dumps(records.staged_payload(STAGED))
    assert '"verdict": null' in text
    assert records.parse_staged(json.loads(text)).verdict is None


def test_the_notices_payload_is_exactly_the_format():
    items = records.parse_notices(notices(notice(), notice(key=f"{OTHER_FLOW}:terminal", offered=1)))
    assert records.notices_payload(items) == \
        notices(notice(), notice(key=f"{OTHER_FLOW}:terminal", offered=1))


def test_the_link_meta_payload_is_exactly_the_format():
    owner = Owner("a@example.com", "client-example")
    assert records.link_meta_payload("example", 1, owner) == link_meta()


@pytest.mark.parametrize("cred", [
    ACTIVE,
    dataclasses.replace(ACTIVE, epoch=0),
    dataclasses.replace(ACTIVE, epoch=12, scopes=("openid",)),
], ids=["epoch 1", "epoch 0", "epoch 12"])
def test_what_the_active_writer_writes_is_read_back(cred):
    text = json.dumps(records.active_payload(cred))
    assert records.parse_active(json.loads(text)) == cred


@pytest.mark.parametrize("cred", [
    STAGED,
    dataclasses.replace(STAGED, epoch=0, scopes=()),
    dataclasses.replace(STAGED, epoch=12, verdict={
        "disposition": "wrong_account", "message": "Not connected.", "account": "b@example.com"}),
    dataclasses.replace(STAGED, scopes=(), verdict={
        "disposition": "missing_scopes", "message": "Not connected.", "account": None}),
], ids=["undecided", "no scopes", "wrong account", "missing scopes"])
def test_what_the_stage_writer_writes_is_read_back(cred):
    text = json.dumps(records.staged_payload(cred))
    assert records.parse_staged(json.loads(text)) == cred


def test_a_mint_time_is_written_and_read_back_exactly():
    cred = dataclasses.replace(ACTIVE, generation=1800000040.123456)
    text = json.dumps(records.active_payload(cred))
    assert records.parse_active(json.loads(text)).generation == 1800000040.123456


INCOMPLETE = {
    "refresh_token": ["", None],
    "flow": ["", None, "short"],
    "generation": [0.0, None, -1.0, 1765400000, "1765400000.0", math.nan],
    "epoch": [None, -1, True, 1.0],
    "owner": [None, {"address": "a@example.com", "client": "c"}, Owner("", "c"), Owner("a@example.com", "")],
    "scopes": [None, (5,)],
}


def _incomplete(extra: dict) -> list:
    table = {**INCOMPLETE, **extra}
    return [pytest.param(key, value, id=f"{key}={value!r}"[:60])
            for key, values in table.items() for value in values]


@pytest.mark.parametrize("key, value", _incomplete({
    "account": [None, ""], "committed_ts": [0.0, None, 5], "scopes": [()]}))
def test_the_active_writer_refuses_a_record_the_reader_would_not_read(key, value):
    with pytest.raises(ValueError):
        records.active_payload(dataclasses.replace(ACTIVE, **{key: value}))


@pytest.mark.parametrize("key, value", _incomplete({
    "staged_ts": [0.0, None, 5],
    "verdict": [{}, {"disposition": "terminal", "message": "m"}, "terminal"]}))
def test_the_stage_writer_refuses_a_record_the_reader_would_not_read(key, value):
    with pytest.raises(ValueError):
        records.staged_payload(dataclasses.replace(STAGED, **{key: value}))


def test_the_notice_writer_refuses_a_notice_the_reader_would_skip_and_an_empty_list():
    good = records.parse_notices(notices())[0]
    for key, value in (("key", "connected"), ("message", ""), ("offered", -1), ("epoch", None),
                       ("owner", OWNER), ("owner", Owner("", "c"))):
        with pytest.raises(ValueError):
            records.notices_payload([good, {**good, key: value}])
    with pytest.raises(ValueError):
        records.notices_payload([{k: v for k, v in good.items() if k != "epoch"}])
    # The notice file is removed when nothing is queued; it never holds [].
    with pytest.raises(ValueError):
        records.notices_payload([])


def test_the_link_meta_writer_refuses_what_the_reader_would_not_read():
    owner = Owner("a@example.com", "client-example")
    for slug, epoch, who in (("example", -1, owner), ("example", None, owner), ("example", True, owner),
                             ("example", 1, Owner("", "c")), ("example", 1, OWNER), ("", 1, owner)):
        with pytest.raises(ValueError):
            records.link_meta_payload(slug, epoch, who)


# ── Mint times ───────────────────────────────────────────────────────────────

def test_a_mint_time_is_a_float_above_zero():
    """One definition, for the store that stamps a stage with it and for the
    pass that decides whether a link has one at all."""
    assert records.is_mint_time(1800000010.0)
    assert records.is_mint_time(0.5)
    for value in NOT_A_TIME:
        assert not records.is_mint_time(value), repr(value)


# ── Owners ───────────────────────────────────────────────────────────────────

def test_two_owners_are_the_same_when_address_and_client_are():
    owner = Owner("a@example.com", "client-example")
    assert owner.same(Owner("a@example.com", "client-example"))
    assert owner.same(Owner(" A@Example.com ", "client-example"))      # addresses compare normalised
    assert not owner.same(Owner("b@example.com", "client-example"))
    assert not owner.same(Owner("a@example.com", "Client-Example"))    # a client ID is compared as it is
    assert not owner.same(Owner("a@example.com", "client-other"))
    assert not owner.same(None)


def test_a_record_cannot_be_built_without_its_epoch_and_owner():
    with pytest.raises(TypeError):
        Credential(refresh_token="rt-1", flow=FLOW, generation=1.0, account=None, scopes=())
    with pytest.raises(TypeError):
        Credential(refresh_token="rt-1", flow=FLOW, generation=1.0, account=None, scopes=(), epoch=0)


def test_the_format_versions():
    assert records.SCHEMA_VERSION == 4
    assert records.LINK_META_VERSION == 2
