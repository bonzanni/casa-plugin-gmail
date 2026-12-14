"""The store: the two slots, the sign-in epoch and the queued notices.

Three rules run through every test here.

A record of any kind whose epoch is not the current one is never acted on as
current, and one function decides that for all of them (`is_current`). A
full erase raises the epoch, so nothing made before it is used after it.

A sign-in file that is there and cannot be read is never treated as an absent
one: the reader raises, so nothing writes a new file over it or starts a new
sign-in beside it. A file whose content is not in the current format is not a
sign-in and reads as absent.

A notice holds only in its own epoch, and one that announces a completed
sign-in only while that sign-in is the stored one. Every rewrite of the
notice file drops what no longer holds.
"""
import dataclasses
import json
import os
import stat
from pathlib import Path

import pytest

from casa_google_signin import durable, records, token_store
from casa_google_signin.errors import SignInUnreadable, StagedFlowMismatch
from casa_google_signin.records import Credential, Owner
from casa_google_signin.token_store import (ACTIVE_NAME, EPOCH_NAME, NOTICE_NAME, NOTICE_OFFER_LIMIT,
                                            STAGED_NAME, TokenStore)

READ_FAULT = "An Example sign-in file could not be read just now, so this step stopped."

FLOW_A = "a1" * 32
FLOW_B = "b2" * 32
FLOW_C = "c3" * 32
A = Owner("a@example.com", "client-example")
B = Owner("b@example.com", "client-example")
A_OTHER_CLIENT = Owner("a@example.com", "client-other")
SCOPES = ("openid", "https://www.googleapis.com/auth/example")
MINTED = 1800000010.0
NOW = 1800000100.25


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(token_store.time, "time", lambda: NOW)
    return TokenStore(str(tmp_path), read_fault_text=READ_FAULT)


def _reopen(store) -> TokenStore:
    return TokenStore(str(store.dir), read_fault_text=READ_FAULT)


def _json(store, name):
    return json.loads((store.dir / name).read_text(encoding="utf-8"))


def _connect(store, flow=FLOW_A, owner=A, token="rt-1", minted=MINTED) -> Credential:
    """Stage and promote a sign-in of `owner`, as a completed flow does."""
    store.stage(token, flow, minted, SCOPES, owner)
    return store.promote(flow, owner.address)


def _files(store) -> dict:
    """Every file of the data directory with its bytes. Read with `open`, so
    it still works while a test makes the store's own reads fail."""
    out = {}
    for path in sorted(store.dir.iterdir()):
        with open(path, "rb") as handle:
            out[path.name] = handle.read()
    return out


# ── Names and limits that are part of the format ─────────────────────────────

def test_the_file_names_and_the_offer_limit_are_fixed():
    assert (ACTIVE_NAME, STAGED_NAME, NOTICE_NAME, EPOCH_NAME) == (
        "oauth_token.json", "oauth_token.staged.json", "pending_notices.json", "sign_in_epoch")
    assert NOTICE_OFFER_LIMIT == 3


def test_the_store_offers_no_reader_that_ignores_the_epoch():
    """Everything public is listed here. A reader of a slot that does not
    apply the epoch rule stays private, so no caller can act on a record from
    before an erase by picking the wrong reader."""
    public = {name for name in vars(TokenStore) if not name.startswith("_")}
    assert public == {
        "dir", "epoch", "bump_epoch", "is_current", "load_active", "load_staged", "stage",
        "promote", "record_verdict", "write_active", "discard_staged", "remove_active",
        "notice_holds", "queue_notice", "peek_notices", "record_notices_offered"}


def test_the_directory_is_a_path(store, tmp_path):
    assert store.dir == tmp_path and isinstance(store.dir, Path)


# ── The slots ────────────────────────────────────────────────────────────────

def test_an_empty_directory_holds_no_sign_in(store):
    assert store.load_active() is None
    assert store.load_staged() is None
    assert _files(store) == {}                  # reading creates nothing


def test_a_stage_is_read_back_as_it_was_made(store):
    store.stage("rt-1", FLOW_A, MINTED, SCOPES, A)
    assert store.load_staged() == Credential(
        refresh_token="rt-1", flow=FLOW_A, generation=MINTED, account=None, scopes=SCOPES,
        epoch=0, owner=A, staged_ts=NOW, verdict=None)
    assert _reopen(store).load_staged() == store.load_staged()


def test_a_stage_is_written_in_the_current_format_with_a_null_verdict(store):
    store.stage("rt-1", FLOW_A, MINTED, SCOPES, A)
    assert _json(store, STAGED_NAME) == {
        "v": 4, "refresh_token": "rt-1", "flow": FLOW_A, "generation": MINTED,
        "scopes": list(SCOPES), "staged_ts": NOW, "epoch": 0, "verdict": None,
        "owner": {"address": "a@example.com", "client": "client-example"}}


def test_a_stage_keeps_the_mint_time_exactly(store):
    store.stage("rt-1", FLOW_A, 1800000040.123456, SCOPES, A)
    assert store.load_staged().generation == 1800000040.123456
    assert store.promote(FLOW_A, "a@example.com").generation == 1800000040.123456
    assert _json(store, ACTIVE_NAME)["generation"] == 1800000040.123456


@pytest.mark.parametrize("minted_ts", [None, 0.0, -1.0, 1800000010, "1800000010.0", True,
                                       float("nan"), float("inf")], ids=repr)
def test_stage_refuses_a_missing_mint_time(store, minted_ts):
    """The mint time orders sign-ins: a stage without one could later be
    replaced by an older link. It is refused, never written as 0."""
    with pytest.raises(ValueError, match="mint time"):
        store.stage("rt-1", FLOW_A, minted_ts, SCOPES, A)
    assert _files(store) == {}


@pytest.mark.parametrize("changes", [
    {"refresh_token": ""}, {"flow": "not-a-flow"}, {"owner": None},
    {"owner": {"address": "a@example.com", "client": "client-example"}}, {"scopes": (5,)},
], ids=lambda c: next(iter(c)))
def test_stage_refuses_what_would_not_be_read_back(store, changes):
    args = {"refresh_token": "rt-1", "flow": FLOW_A, "minted_ts": MINTED, "scopes": SCOPES,
            "owner": A, **changes}
    with pytest.raises(ValueError):
        store.stage(**args)
    assert _files(store) == {}


def test_a_stage_may_carry_no_scopes(store):
    store.stage("rt-1", FLOW_A, MINTED, (), A)
    assert store.load_staged().scopes == ()


def test_stage_creates_the_data_directory(tmp_path):
    store = TokenStore(str(tmp_path / "data" / "nested"), read_fault_text=READ_FAULT)
    store.stage("rt-1", FLOW_A, MINTED, SCOPES, A)
    assert store.load_staged().refresh_token == "rt-1"


def test_a_new_stage_replaces_the_one_in_the_slot(store):
    store.stage("rt-1", FLOW_A, MINTED, SCOPES, A)
    store.stage("rt-2", FLOW_B, MINTED + 30, SCOPES, A)
    assert store.load_staged().refresh_token == "rt-2"


def test_sign_in_files_are_private_and_leave_no_temp_file(store):
    _connect(store)
    store.stage("rt-2", FLOW_B, MINTED + 30, SCOPES, A)
    store.queue_notice(f"{FLOW_B}:terminal", "Not connected.", A)
    store.bump_epoch()
    for name in (ACTIVE_NAME, STAGED_NAME, NOTICE_NAME, EPOCH_NAME):
        assert stat.S_IMODE(os.stat(store.dir / name).st_mode) == 0o600, name
    assert sorted(_files(store)) == sorted([ACTIVE_NAME, STAGED_NAME, NOTICE_NAME, EPOCH_NAME])


def test_promote_moves_the_stage_to_the_active_slot(store):
    store.stage("rt-1", FLOW_A, MINTED, SCOPES, A)
    cred = store.promote(FLOW_A, "a@example.com")
    assert cred == Credential(
        refresh_token="rt-1", flow=FLOW_A, generation=MINTED, account="a@example.com",
        scopes=SCOPES, epoch=0, owner=A, committed_ts=NOW)
    assert store.load_active() == cred          # what it returns is what is stored
    assert store.load_staged() is None
    assert not (store.dir / STAGED_NAME).exists()


def test_the_active_record_is_written_in_the_current_format(store):
    _connect(store)
    assert _json(store, ACTIVE_NAME) == {
        "v": 4, "refresh_token": "rt-1", "flow": FLOW_A, "generation": MINTED,
        "account": "a@example.com", "scopes": list(SCOPES), "epoch": 0,
        "owner": {"address": "a@example.com", "client": "client-example"}, "committed_ts": NOW}


def test_promote_keeps_the_epoch_and_owner_of_the_stage(store):
    store.bump_epoch()
    store.bump_epoch()
    store.stage("rt-1", FLOW_A, MINTED, SCOPES, A_OTHER_CLIENT)
    cred = store.promote(FLOW_A, "a@example.com")
    assert (cred.epoch, cred.owner) == (2, A_OTHER_CLIENT)


@pytest.mark.parametrize("staged_flow", [None, FLOW_B], ids=["no stage", "another flow"])
def test_promote_refuses_unless_the_slot_holds_the_expected_flow(store, staged_flow):
    _connect(store, FLOW_C, token="rt-old")
    if staged_flow is not None:
        store.stage("rt-2", staged_flow, MINTED + 30, SCOPES, A)
    before = _files(store)
    with pytest.raises(StagedFlowMismatch):
        store.promote(FLOW_A, "a@example.com")
    assert _files(store) == before              # refusal changes nothing


@pytest.mark.parametrize("account", ["", " ", None], ids=repr)
def test_promote_refuses_a_blank_account_and_changes_nothing(store, account):
    store.stage("rt-1", FLOW_A, MINTED, SCOPES, A)
    before = _files(store)
    with pytest.raises(ValueError):
        store.promote(FLOW_A, account)
    assert _files(store) == before


def test_record_verdict_keeps_every_field_and_adds_the_verdict(store):
    store.stage("rt-1", FLOW_A, MINTED, SCOPES, A)
    staged = store.load_staged()
    cred = store.record_verdict(FLOW_A, "wrong_account", "Not connected.", "b@example.com")
    verdict = {"disposition": "wrong_account", "message": "Not connected.", "account": "b@example.com"}
    assert cred == dataclasses.replace(staged, verdict=verdict)
    assert store.load_staged() == cred
    assert _json(store, STAGED_NAME)["verdict"] == verdict


def test_a_verdict_without_an_account_is_written_with_a_null_account(store):
    store.stage("rt-1", FLOW_A, MINTED, (), A)
    store.record_verdict(FLOW_A, "missing_scopes", "Not connected.")
    assert _json(store, STAGED_NAME)["verdict"] == {
        "disposition": "missing_scopes", "message": "Not connected.", "account": None}


@pytest.mark.parametrize("staged_flow", [None, FLOW_B], ids=["no stage", "another flow"])
def test_record_verdict_refuses_unless_the_slot_holds_the_flow(store, staged_flow):
    if staged_flow is not None:
        store.stage("rt-2", staged_flow, MINTED, SCOPES, A)
    before = _files(store)
    with pytest.raises(StagedFlowMismatch):
        store.record_verdict(FLOW_A, "terminal", "Not connected.")
    assert _files(store) == before


def test_write_active_stamps_the_time_of_the_write(store):
    cred = Credential("rt-1", FLOW_A, MINTED, "a@example.com", SCOPES, epoch=0, owner=A,
                      committed_ts=5.0)
    store.write_active(cred)
    assert store.load_active() == dataclasses.replace(cred, committed_ts=NOW)


def test_write_active_refuses_a_record_that_would_not_be_read_back(store):
    kept = _connect(store)
    before = _files(store)
    for changes in ({"account": None}, {"scopes": ()}, {"generation": 0.0}, {"owner": None},
                    {"epoch": None}):
        with pytest.raises(ValueError):
            store.write_active(dataclasses.replace(kept, **changes))
    assert _files(store) == before


def test_removing_and_discarding_are_idempotent(store):
    _connect(store)
    store.stage("rt-2", FLOW_B, MINTED + 30, SCOPES, A)
    store.discard_staged()
    store.discard_staged()
    assert store.load_staged() is None and store.load_active() is not None
    store.remove_active()
    store.remove_active()
    assert store.load_active() is None
    assert _files(store) == {}


def test_every_write_and_removal_goes_through_the_durable_helpers(store, monkeypatch):
    """So a test that wraps `durable.durable_write` and `durable.unlink_durably`
    sees every change the store makes to a sign-in file."""
    seen = []
    real_write, real_unlink = durable.durable_write, durable.unlink_durably

    def write(path, payload):
        seen.append(("write", Path(path).name))
        return real_write(path, payload)

    def unlink(path):
        seen.append(("unlink", Path(path).name))
        return real_unlink(path)

    monkeypatch.setattr(durable, "durable_write", write)
    monkeypatch.setattr(durable, "unlink_durably", unlink)

    store.bump_epoch()
    store.stage("rt-1", FLOW_A, MINTED, SCOPES, A)
    store.record_verdict(FLOW_A, "terminal", "Not connected.")
    store.discard_staged()
    store.stage("rt-1", FLOW_A, MINTED, SCOPES, A)
    cred = store.promote(FLOW_A, "a@example.com")
    store.write_active(cred)
    store.queue_notice(f"{FLOW_A}:connected", "Connected.", A)
    for _ in range(NOTICE_OFFER_LIMIT):
        store.record_notices_offered(A)
    store.remove_active()

    assert seen == [
        ("write", EPOCH_NAME),
        ("write", STAGED_NAME), ("write", STAGED_NAME), ("unlink", STAGED_NAME),
        ("write", STAGED_NAME), ("write", ACTIVE_NAME), ("unlink", STAGED_NAME),
        ("write", ACTIVE_NAME),
        ("write", NOTICE_NAME), ("write", NOTICE_NAME), ("write", NOTICE_NAME),
        ("unlink", NOTICE_NAME),
        ("unlink", ACTIVE_NAME),
    ]
    assert _files(store) == {EPOCH_NAME: b"1"}


# ── The sign-in epoch ────────────────────────────────────────────────────────

def test_the_epoch_is_zero_until_it_is_raised(store):
    assert store.epoch() == 0
    assert not (store.dir / EPOCH_NAME).exists()        # reading does not create it


def test_a_record_of_epoch_zero_is_current_in_a_directory_never_erased(store):
    cred = _connect(store)
    assert cred.epoch == 0
    assert store.is_current(0)
    assert store.load_active() == cred


def test_raising_the_epoch_is_durable_and_counts_in_decimal(store):
    assert [store.bump_epoch() for _ in range(9)] == list(range(1, 10))
    assert store.bump_epoch() == 10
    assert (store.dir / EPOCH_NAME).read_text(encoding="utf-8") == "10"
    assert _reopen(store).epoch() == 10


@pytest.mark.parametrize("text, epoch", [
    ("0", 0), ("7", 7), ("12", 12), (" 12\n", 12),
    ("123456789012345678901234567890", 123456789012345678901234567890),
], ids=["0", "7", "12", "12 with whitespace", "30 digits"])
def test_the_epoch_file_is_a_bare_integer_of_any_width(store, text, epoch):
    (store.dir / EPOCH_NAME).write_text(text, encoding="utf-8")
    assert store.epoch() == epoch
    assert store.bump_epoch() == epoch + 1
    assert (store.dir / EPOCH_NAME).read_text(encoding="utf-8") == str(epoch + 1)


def test_raising_the_epoch_creates_the_data_directory(tmp_path):
    store = TokenStore(str(tmp_path / "data"), read_fault_text=READ_FAULT)
    assert store.bump_epoch() == 1


@pytest.mark.parametrize("text", ["", "x", "1.0", "1e2", '"1"', "true", "false", "null", "[1]",
                                  '{"epoch": 1}', "-1", "-12", "0x10", "012", "1 2", "NaN",
                                  "[" * 100_000],
                         ids=lambda t: repr(t)[:20])
def test_an_epoch_file_that_holds_no_epoch_cannot_be_read(store, text):
    """Not 0: guessing 0 would bring a sign-in from before an erase back.
    Not a negative number either: it would hide a working sign-in."""
    (store.dir / EPOCH_NAME).write_text(text, encoding="utf-8")
    with pytest.raises(SignInUnreadable) as caught:
        store.epoch()
    assert str(caught.value) == READ_FAULT
    with pytest.raises(SignInUnreadable):
        store.bump_epoch()
    assert (store.dir / EPOCH_NAME).read_text(encoding="utf-8") == text


def test_is_current_compares_with_the_epoch_file(store):
    assert store.is_current(0) and not store.is_current(1)
    store.bump_epoch()
    assert store.is_current(1) and not store.is_current(0) and not store.is_current(2)


# ── One epoch rule for every kind of record ──────────────────────────────────

def _old_active(store):
    _connect(store)
    store.bump_epoch()
    return lambda: store.load_active() is None


def _old_stage(store):
    store.stage("rt-1", FLOW_A, MINTED, SCOPES, A)
    store.bump_epoch()
    return lambda: store.load_staged() is None


def _old_notice(store):
    # A rejection notice: only the epoch can stop it from holding.
    store.queue_notice(f"{FLOW_A}:wrong_account", "Not connected.", A)
    notice = store.peek_notices(A)[0]
    store.bump_epoch()
    return lambda: not store.notice_holds(notice)


def _old_link_meta(store):
    meta = records.link_meta_payload("example", store.epoch(), A)
    store.bump_epoch()
    return lambda: not store.is_current(records.parse_link_meta(meta, "example")[0])


OLD_RECORD = {"active": _old_active, "staged": _old_stage, "notice": _old_notice,
              "link_meta": _old_link_meta}


@pytest.mark.parametrize("kind", list(OLD_RECORD))
def test_a_record_of_another_epoch_is_not_current(store, kind):
    not_current = OLD_RECORD[kind](store)
    before = _files(store)
    assert not_current()
    assert _files(store) == before              # judged, not deleted, by a read


@pytest.mark.parametrize("kind", ["active", "staged", "notice"])
def test_a_record_made_just_before_an_erase_is_current_until_the_erase(store, kind):
    if kind == "active":
        _connect(store)
        assert store.load_active() is not None
    elif kind == "staged":
        store.stage("rt-1", FLOW_A, MINTED, SCOPES, A)
        assert store.load_staged() is not None
    else:
        store.queue_notice(f"{FLOW_A}:wrong_account", "Not connected.", A)
        assert store.notice_holds(store.peek_notices(A)[0])


def test_a_record_of_a_later_epoch_than_the_file_is_not_current_either(store):
    """The rule is equality, not "at least": a record that names an epoch
    the directory has not reached is not this epoch's record."""
    store.bump_epoch()
    store.bump_epoch()
    cred = _connect(store)
    (store.dir / EPOCH_NAME).write_text("1", encoding="utf-8")
    assert cred.epoch == 2 and store.load_active() is None


def test_an_old_notice_is_retired_by_the_next_rewrite(store):
    store.queue_notice(f"{FLOW_A}:wrong_account", "Not connected.", A)
    store.bump_epoch()
    assert (store.dir / NOTICE_NAME).exists()
    store.record_notices_offered(B)             # any rewrite, by any session
    assert not (store.dir / NOTICE_NAME).exists()


@pytest.mark.parametrize("answer", [True, False])
def test_every_reader_asks_the_one_epoch_function(store, monkeypatch, answer):
    """Each kind of record is judged by `is_current` and by nothing else: with
    the function replaced, every reader follows its answer."""
    _connect(store)
    store.stage("rt-2", FLOW_B, MINTED + 30, SCOPES, A)
    store.queue_notice(f"{FLOW_B}:wrong_account", "Not connected.", A)
    notice = store.peek_notices(A)[0]
    store.bump_epoch()                          # every record above is now old
    asked = []
    monkeypatch.setattr(store, "is_current", lambda epoch: asked.append(epoch) or answer)
    assert (store.load_active() is not None) is answer
    assert (store.load_staged() is not None) is answer
    assert store.notice_holds(notice) is answer
    assert asked == [0, 0, 0]


# ── A file that cannot be read is not an absent one ──────────────────────────

def _fail_reads_of(monkeypatch, name, error=PermissionError(13, "Permission denied")):
    real = Path.read_bytes

    def read_bytes(self):
        if self.name == name:
            raise error
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)


def _unreadable_active(store, monkeypatch):
    _connect(store)
    _fail_reads_of(monkeypatch, ACTIVE_NAME)
    return store.load_active


def _unreadable_staged(store, monkeypatch):
    store.stage("rt-1", FLOW_A, MINTED, SCOPES, A)
    _fail_reads_of(monkeypatch, STAGED_NAME)
    return store.load_staged


def _unreadable_epoch(store, monkeypatch):
    store.bump_epoch()
    _fail_reads_of(monkeypatch, EPOCH_NAME)
    return store.epoch


def _unreadable_notices(store, monkeypatch):
    store.queue_notice(f"{FLOW_A}:terminal", "Not connected.", A)
    _fail_reads_of(monkeypatch, NOTICE_NAME)
    return lambda: store.peek_notices(A)


UNREADABLE = {"active": _unreadable_active, "staged": _unreadable_staged,
              "epoch": _unreadable_epoch, "notices": _unreadable_notices}


@pytest.mark.parametrize("kind", list(UNREADABLE))
def test_a_file_that_is_there_and_cannot_be_read_is_not_absent(store, monkeypatch, kind):
    read = UNREADABLE[kind](store, monkeypatch)
    with pytest.raises(SignInUnreadable) as caught:
        read()
    assert str(caught.value) == READ_FAULT
    assert isinstance(caught.value, OSError)
    # The operating system's error names the file; it does not travel along.
    assert caught.value.__cause__ is None and caught.value.__suppress_context__ is True


@pytest.mark.parametrize("name, read", [
    (ACTIVE_NAME, lambda s: s.load_active()), (STAGED_NAME, lambda s: s.load_staged()),
    (EPOCH_NAME, lambda s: s.epoch()), (NOTICE_NAME, lambda s: s.peek_notices(A)),
], ids=["active", "staged", "epoch", "notices"])
def test_a_directory_in_the_place_of_a_file_cannot_be_read(store, name, read):
    """A real read fault, with nothing replaced: the name exists and is not a
    file that can be read."""
    (store.dir / name).mkdir()
    with pytest.raises(SignInUnreadable):
        read(store)


@pytest.mark.parametrize("name, read", [
    (ACTIVE_NAME, lambda s: s.load_active()), (STAGED_NAME, lambda s: s.load_staged()),
    (NOTICE_NAME, lambda s: s.peek_notices(A)),
], ids=["active", "staged", "notices"])
@pytest.mark.parametrize("content", [b"", b"not json", b"\xff\xfe\x00", b"null", b"[]", b"4",
                                     b'{"v": 3, "refresh_token": "rt-old"}', b"[" * 100_000],
                         ids=["empty", "text", "bytes", "null", "list", "number", "older format",
                              "nested too deep"])
def test_content_that_is_not_in_the_current_format_reads_as_absent(store, name, read, content):
    (store.dir / name).write_bytes(content)
    assert not read(store)                      # None, or no notices


def test_a_slot_file_not_in_the_current_format_is_replaced_by_the_next_write(store):
    (store.dir / STAGED_NAME).write_text('{"v": 3, "refresh_token": "rt-old"}', encoding="utf-8")
    (store.dir / ACTIVE_NAME).write_text('{"refresh_token": "rt-older"}', encoding="utf-8")
    cred = _connect(store)
    assert store.load_active() == cred and _json(store, ACTIVE_NAME)["v"] == 4


def test_an_unreadable_epoch_stops_every_reader_and_writer_that_needs_it(store, monkeypatch):
    _connect(store)
    store.stage("rt-2", FLOW_B, MINTED + 30, SCOPES, A)
    store.queue_notice(f"{FLOW_B}:terminal", "Not connected.", A)
    notice = store.peek_notices(A)[0]
    before = _files(store)
    _fail_reads_of(monkeypatch, EPOCH_NAME)
    (store.dir / EPOCH_NAME).write_text("1", encoding="utf-8")
    before[EPOCH_NAME] = b"1"
    for step in (store.load_active, store.load_staged, store.bump_epoch,
                 lambda: store.is_current(0),
                 lambda: store.stage("rt-3", FLOW_C, MINTED + 60, SCOPES, A),
                 lambda: store.promote(FLOW_B, "a@example.com"),
                 lambda: store.record_verdict(FLOW_B, "terminal", "Not connected."),
                 lambda: store.notice_holds(notice),
                 lambda: store.queue_notice(f"{FLOW_C}:terminal", "Not connected.", A),
                 lambda: store.record_notices_offered(A)):
        with pytest.raises(SignInUnreadable):
            step()
    assert _files(store) == before


@pytest.mark.parametrize("rewrite", [
    lambda s: s.queue_notice(f"{FLOW_B}:terminal", "Not connected.", B),
    lambda s: s.record_notices_offered(B),
    lambda s: s.record_notices_offered(A),
], ids=["queue", "offered by another session", "offered by its session"])
def test_a_notice_file_that_cannot_be_read_is_never_rewritten(store, monkeypatch, rewrite):
    """A's notice is queued; the next session's read of the file fails. Read
    as "no notices", its write would replace the file and lose A's notice."""
    store.queue_notice(f"{FLOW_A}:wrong_account", "Not connected.", A)
    before = _files(store)
    _fail_reads_of(monkeypatch, NOTICE_NAME, OSError(5, "Input/output error"))
    with pytest.raises(SignInUnreadable):
        rewrite(store)
    assert _files(store) == before


def test_an_unreadable_active_record_stops_the_judging_of_a_connected_notice(store, monkeypatch):
    _connect(store)
    store.queue_notice(f"{FLOW_A}:connected", "Connected.", A)
    before = _files(store)
    _fail_reads_of(monkeypatch, ACTIVE_NAME)
    with pytest.raises(SignInUnreadable):
        store.record_notices_offered(A)
    with pytest.raises(SignInUnreadable):
        store.queue_notice(f"{FLOW_B}:terminal", "Not connected.", A)
    assert _files(store) == before


# ── Notices ──────────────────────────────────────────────────────────────────
# A sign-in can be settled with nobody listening (a recovery finishes a stage
# and acks it), so the sentence is queued, durably, before the ack. Delivery
# is at least once: nothing here can confirm that an answer was read, so each
# notice counts how often it was offered and is retired at the limit.

def _keys(store, owner=A):
    return [notice["key"] for notice in store.peek_notices(owner)]


def test_a_queued_notice_is_stored_with_the_epoch_and_owner(store):
    store.bump_epoch()
    store.queue_notice(f"{FLOW_A}:wrong_account", "Not connected.", A)
    assert _json(store, NOTICE_NAME) == {"v": 4, "notices": [{
        "key": f"{FLOW_A}:wrong_account", "message": "Not connected.", "offered": 0, "epoch": 1,
        "owner": {"address": "a@example.com", "client": "client-example"}}]}
    assert _reopen(store).peek_notices(A) == [{
        "key": f"{FLOW_A}:wrong_account", "message": "Not connected.", "offered": 0, "epoch": 1,
        "owner": A}]


def test_notices_are_kept_in_the_order_they_were_queued(store):
    for flow in (FLOW_B, FLOW_A, FLOW_C):
        store.queue_notice(f"{flow}:terminal", f"Not connected ({flow[:2]}).", A)
    assert _keys(store) == [f"{FLOW_B}:terminal", f"{FLOW_A}:terminal", f"{FLOW_C}:terminal"]


def test_queueing_the_same_key_twice_keeps_one_notice(store):
    store.queue_notice(f"{FLOW_A}:terminal", "Not connected.", A)
    before = _files(store)
    store.queue_notice(f"{FLOW_A}:terminal", "Not connected.", A)
    assert _files(store) == before


def test_requeueing_an_offered_notice_neither_duplicates_it_nor_resets_its_count(store):
    store.queue_notice(f"{FLOW_A}:terminal", "Not connected.", A)
    store.record_notices_offered(A)
    store.queue_notice(f"{FLOW_A}:terminal", "Not connected.", A)
    assert [n["offered"] for n in store.peek_notices(A)] == [1]


@pytest.mark.parametrize("key, message, owner", [
    ("connected", "Connected.", A), (f"{FLOW_A}:", "Connected.", A), (FLOW_A, "Connected.", A),
    (f"{FLOW_A}:terminal", "", A), (f"{FLOW_A}:terminal", None, A),
    (f"{FLOW_A}:terminal", "Not connected.", None),
    (f"{FLOW_A}:terminal", "Not connected.", {"address": "a@example.com", "client": "c"}),
], ids=["no flow", "no disposition", "flow only", "empty message", "no message", "no owner",
        "owner not an Owner"])
def test_a_notice_that_would_not_be_read_back_is_refused(store, key, message, owner):
    with pytest.raises(ValueError):
        store.queue_notice(key, message, owner)
    assert _files(store) == {}


def test_peeking_reads_only(store):
    store.queue_notice(f"{FLOW_A}:terminal", "Not connected.", A)
    before = _files(store)
    assert store.peek_notices(A) == store.peek_notices(A)
    assert _files(store) == before
    assert store.peek_notices(B) == []


def test_peeking_and_recording_with_nothing_queued_changes_nothing(store):
    assert store.peek_notices(A) == []
    store.record_notices_offered(A)
    assert _files(store) == {}


def test_a_notice_is_shown_only_to_the_session_it_belongs_to(store):
    store.queue_notice(f"{FLOW_A}:terminal", "For A.", A)
    store.queue_notice(f"{FLOW_B}:terminal", "For B.", B)
    store.queue_notice(f"{FLOW_C}:terminal", "For A on another client.", A_OTHER_CLIENT)
    assert _keys(store, A) == [f"{FLOW_A}:terminal"]
    assert _keys(store, B) == [f"{FLOW_B}:terminal"]
    assert _keys(store, A_OTHER_CLIENT) == [f"{FLOW_C}:terminal"]
    # An address is compared normalised, a client ID as it is.
    assert _keys(store, Owner(" A@Example.com", "client-example")) == [f"{FLOW_A}:terminal"]
    assert _keys(store, Owner("a@example.com", "CLIENT-EXAMPLE")) == []


def test_an_offer_counts_only_against_the_notices_of_that_session(store):
    store.queue_notice(f"{FLOW_A}:terminal", "For A.", A)
    store.queue_notice(f"{FLOW_B}:terminal", "For B.", B)
    store.record_notices_offered(A)
    assert [n["offered"] for n in store.peek_notices(A)] == [1]
    assert [n["offered"] for n in store.peek_notices(B)] == [0]


def test_a_notice_is_offered_at_most_the_limit_across_restarts_then_never_again(store):
    store.queue_notice(f"{FLOW_A}:terminal", "Not connected.", A)
    offers = 0
    for _ in range(NOTICE_OFFER_LIMIT + 2):
        session = _reopen(store)
        offers += len(session.peek_notices(A))
        session.record_notices_offered(A)
    assert offers == NOTICE_OFFER_LIMIT
    assert not (store.dir / NOTICE_NAME).exists()       # removed when empty, never left as []


def test_only_the_notices_an_answer_carried_are_counted(store):
    """A notice the pass withheld keeps its count: it was not offered."""
    store.queue_notice(f"{FLOW_A}:terminal", "First.", A)
    store.queue_notice(f"{FLOW_B}:terminal", "Second.", A)
    store.record_notices_offered(A, relayed=[f"{FLOW_B}:terminal"])
    assert {n["key"]: n["offered"] for n in store.peek_notices(A)} == {
        f"{FLOW_A}:terminal": 0, f"{FLOW_B}:terminal": 1}
    store.record_notices_offered(A, relayed=[])
    assert {n["key"]: n["offered"] for n in store.peek_notices(A)} == {
        f"{FLOW_A}:terminal": 0, f"{FLOW_B}:terminal": 1}
    # Naming another session's notice does not count against it.
    store.queue_notice(f"{FLOW_C}:terminal", "For B.", B)
    store.record_notices_offered(A, relayed=[f"{FLOW_C}:terminal"])
    assert [n["offered"] for n in store.peek_notices(B)] == [0]


def test_a_notice_already_at_the_limit_is_dropped_by_the_next_rewrite(store):
    store.queue_notice(f"{FLOW_A}:terminal", "Not connected.", A)
    raw = _json(store, NOTICE_NAME)
    raw["notices"][0]["offered"] = NOTICE_OFFER_LIMIT
    (store.dir / NOTICE_NAME).write_text(json.dumps(raw), encoding="utf-8")
    store.queue_notice(f"{FLOW_B}:terminal", "Not connected.", B)
    assert _keys(store, A) == [] and _keys(store, B) == [f"{FLOW_B}:terminal"]


def test_a_notice_file_not_in_the_current_format_is_replaced_by_the_next_queue(store):
    (store.dir / NOTICE_NAME).write_text(
        json.dumps({"v": 3, "notices": [{"key": "k", "message": "Old.", "offered": 0}]}),
        encoding="utf-8")
    assert store.peek_notices(A) == []
    store.queue_notice(f"{FLOW_A}:terminal", "Not connected.", A)
    assert _json(store, NOTICE_NAME)["v"] == 4 and _keys(store) == [f"{FLOW_A}:terminal"]


def test_a_new_notice_carries_the_epoch_in_force_when_it_was_queued(store):
    store.queue_notice(f"{FLOW_A}:terminal", "Before the erase.", A)
    store.bump_epoch()
    store.queue_notice(f"{FLOW_B}:terminal", "After the erase.", A)
    # The rewrite that queued the second retired the first.
    assert store.peek_notices(A) == [{"key": f"{FLOW_B}:terminal", "message": "After the erase.",
                                      "offered": 0, "epoch": 1, "owner": A}]


# ── The notice rule ──────────────────────────────────────────────────────────

def _connected_notice(store, flow=FLOW_A, owner=A) -> dict:
    return {"key": f"{flow}:connected", "message": "Connected.", "offered": 0,
            "epoch": store.epoch(), "owner": owner}


def _still_active(store):
    pass


def _erased(store):
    store.bump_epoch()
    store.remove_active()


def _erase_stopped_after_the_bump(store):
    store.bump_epoch()


def _replaced_by_another_owner(store):
    _connect(store, FLOW_B, B, token="rt-b", minted=MINTED + 30)


def _replaced_by_a_later_sign_in_of_the_same_owner(store):
    _connect(store, FLOW_B, A, token="rt-2", minted=MINTED + 30)


def _removed(store):
    store.remove_active()


def _same_flow_under_another_client(store):
    cred = store.load_active()
    store.write_active(dataclasses.replace(cred, owner=A_OTHER_CLIENT))


AFTERWARDS = {
    "still_active": (_still_active, True),
    "erased": (_erased, False),
    "erase_stopped_after_the_bump": (_erase_stopped_after_the_bump, False),
    "replaced_by_another_owner_same_epoch": (_replaced_by_another_owner, False),
    "replaced_by_a_later_sign_in_of_the_same_owner": (_replaced_by_a_later_sign_in_of_the_same_owner, False),
    "removed": (_removed, False),
    "same_flow_under_another_client": (_same_flow_under_another_client, False),
}


@pytest.mark.parametrize("sequence", list(AFTERWARDS))
def test_a_connected_notice_holds_only_while_its_record_is_the_active_one(store, sequence):
    """A "connected" sentence is true only of one stored sign-in. Once that
    record is gone or replaced, the sentence is never relayed, and the next
    rewrite of the notice file drops it."""
    happen, holds = AFTERWARDS[sequence]
    _connect(store)
    store.queue_notice(f"{FLOW_A}:connected", "Connected.", A)
    notice = store.peek_notices(A)[0]
    happen(store)
    assert store.notice_holds(notice) is holds
    store.record_notices_offered(B)             # a rewrite that counts nothing of A's
    assert _keys(store) == ([f"{FLOW_A}:connected"] if holds else [])


def test_a_connected_notice_holds_whatever_the_letter_case_of_the_stored_address(store):
    _connect(store, owner=Owner("A@Example.COM", "client-example"))
    assert store.notice_holds(_connected_notice(store))


@pytest.mark.parametrize("sequence", ["replaced_by_another_owner_same_epoch", "removed"])
def test_a_rejection_notice_holds_whatever_is_stored(store, sequence):
    """It reports an attempt that already failed; no later sign-in makes it untrue."""
    _connect(store)
    store.queue_notice(f"{FLOW_C}:wrong_account", "Not connected.", A)
    AFTERWARDS[sequence][0](store)
    assert store.notice_holds(store.peek_notices(A)[0])
    store.record_notices_offered(B)
    assert _keys(store) == [f"{FLOW_C}:wrong_account"]


def test_a_connected_notice_whose_record_is_not_stored_is_not_queued(store):
    store.queue_notice(f"{FLOW_A}:connected", "Connected.", A)
    assert _files(store) == {}
    _connect(store, FLOW_B)
    store.queue_notice(f"{FLOW_A}:connected", "Connected.", A)
    assert _keys(store) == []


def test_every_rewrite_drops_what_no_longer_holds_whoever_it_belongs_to(store):
    _connect(store, FLOW_A, A)
    store.queue_notice(f"{FLOW_A}:connected", "A connected.", A)
    store.queue_notice(f"{FLOW_C}:wrong_account", "A's other attempt was not connected.", A)
    _connect(store, FLOW_B, B, token="rt-b", minted=MINTED + 30)      # B replaces A's sign-in
    # B's own rewrite retires A's "connected" and leaves A's rejection alone.
    store.queue_notice(f"{FLOW_B}:connected", "B connected.", B)
    assert _keys(store, A) == [f"{FLOW_C}:wrong_account"]
    assert _keys(store, B) == [f"{FLOW_B}:connected"]
    assert [n["offered"] for n in store.peek_notices(A)] == [0]


def test_another_sessions_notice_that_holds_is_left_as_it_is(store):
    _connect(store, FLOW_B, B, token="rt-b")
    store.queue_notice(f"{FLOW_B}:connected", "B connected.", B)
    store.queue_notice(f"{FLOW_C}:terminal", "B's other attempt was not connected.", B)
    before = store.peek_notices(B)
    store.record_notices_offered(A)
    store.queue_notice(f"{FLOW_A}:terminal", "Not connected.", A)
    for _ in range(NOTICE_OFFER_LIMIT):
        store.record_notices_offered(A)
    assert store.peek_notices(B) == before
    assert _keys(store, A) == []
