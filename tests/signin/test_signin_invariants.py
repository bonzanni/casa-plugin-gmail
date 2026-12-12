"""Rules that must hold on every path at once, checked over one long run.

Each of these is a property of every write or every refresh, not of one
step, so each is checked by a spy over the whole run of
`every_sign_in_path` rather than step by step:

- Every write and removal of a sign-in file happens while this process
  holds the sign-in lock. One writer outside it, and two processes can each
  read a stage, decide, and write: a sign-in promoted twice or deleted by
  the pass that lost.
- Every file the library writes is a complete record of the current format.
  A record written without its epoch, its owner or its mint time reads back
  as "no sign-in", with nothing to show for it.
- Every link carries the epoch in force when it was made, and the setup
  tool makes its links under the lock, where no erase falls in between.
- No link is handed to Casa while the lock is held: Casa can take seconds,
  and every other process's calls would wait.
- No refresh token is used at Google after the erase that ended it.
"""
import json

from casa_google_signin import casa_broker, locks, records
from casa_google_signin.testing.scenario import every_sign_in_path
from casa_google_signin.token_store import ACTIVE_NAME, EPOCH_NAME, NOTICE_NAME, STAGED_NAME

SIGN_IN_FILES = {ACTIVE_NAME, STAGED_NAME, NOTICE_NAME, EPOCH_NAME}


def test_every_sign_in_write_holds_the_collect_lock(signin_world):
    world = signin_world
    with world.writes() as seen:
        every_sign_in_path(world)
    sign_in = [write for write in seen if write.name in SIGN_IN_FILES]
    outside = [(write.kind, write.name) for write in sign_in if not write.held]
    assert outside == []
    # The run wrote and removed each of the four files, so the list above is
    # empty because every writer held the lock, not because none ran.
    for name in SIGN_IN_FILES:
        assert any(write.kind == "write" and write.name == name for write in sign_in), name
    for name in (ACTIVE_NAME, STAGED_NAME, NOTICE_NAME):
        assert any(write.kind == "unlink" and write.name == name for write in sign_in), name
    assert not any(write.kind == "unlink" and write.name == EPOCH_NAME for write in sign_in)
    assert len(sign_in) > 60


def test_every_write_is_a_complete_v4_record(signin_world):
    world = signin_world
    with world.writes() as seen:
        every_sign_in_path(world)
    written = [write for write in seen if write.kind == "write" and write.name in SIGN_IN_FILES]
    kinds = set()
    for write in written:
        # What reaches the disk is what a reader gets back: through JSON.
        payload = json.loads(json.dumps(write.payload))
        if write.name == ACTIVE_NAME:
            record = records.parse_active(payload)
            assert record is not None, payload
            assert payload["v"] == 4 and type(payload["epoch"]) is int
            assert type(payload["generation"]) is float and payload["generation"] > 0
            assert set(payload["owner"]) == {"address", "client"} and payload["account"]
        elif write.name == STAGED_NAME:
            record = records.parse_staged(payload)
            assert record is not None, payload
            assert payload["v"] == 4 and type(payload["epoch"]) is int
            assert type(payload["generation"]) is float and payload["generation"] > 0
            assert set(payload["owner"]) == {"address", "client"} and "verdict" in payload
            kinds.add("verdict" if payload["verdict"] else "undecided")
        elif write.name == NOTICE_NAME:
            parsed = records.parse_notices(payload)
            assert payload["v"] == 4 and len(parsed) == len(payload["notices"]) >= 1, payload
            for notice in payload["notices"]:
                assert type(notice["epoch"]) is int and set(notice["owner"]) == {"address", "client"}
        else:
            assert type(payload) is int and payload >= 1, payload
        kinds.add(write.name)
    assert kinds == SIGN_IN_FILES | {"verdict", "undecided"}


def test_every_link_is_minted_with_a_complete_meta(signin_world):
    """And with the epoch in force at that moment; the setup tool makes its
    links under the sign-in lock, where no erase can fall between reading
    the epoch and making the link."""
    world = signin_world
    at_the_mint = []                       # (the link's epoch, the stored epoch, lock held)
    mint = world.cb.mint

    def minting(state, meta):
        at_the_mint.append((meta["epoch"], world.store.epoch(), locks.held(world.dir)))
        return mint(state, meta)
    with world.patched(world.cb, "mint", minting):
        every_sign_in_path(world)
    minted = world.casa.minted
    assert len(minted) == 10                                # three asked for directly, seven by setup
    for meta in minted:
        assert records.parse_link_meta(meta, world.config.slug) is not None, meta
        assert set(meta) == {"kind", "v", "epoch", "owner"}
    assert all(link_epoch == stored for link_epoch, stored, _held in at_the_mint)
    # Before the erases, between the last two, and after them.
    assert {meta["epoch"] for meta in minted} == {0, world.store.epoch() - 1, world.store.epoch()}
    # The three links the run asks for directly are made without the lock;
    # every link of the setup tool is made under it.
    assert [is_held for _link, _stored, is_held in at_the_mint].count(False) == 3


def test_no_link_is_handed_to_casa_under_the_sign_in_lock(signin_world):
    world = signin_world
    handed = []                            # (lock held, was the link refused)
    broker = casa_broker.deposit_link

    def deposit(slot, url, **kwargs):
        handed.append((locks.held(world.dir), world.casa.broker.refuse is not None))
        return broker(slot, url, **kwargs)
    with world.patched(casa_broker, "deposit_link", deposit):
        every_sign_in_path(world)
    assert [is_held for is_held, _refused in handed] == [False] * 7
    assert [refused for _held, refused in handed].count(True) == 1     # the refused one too


def test_no_refresh_token_is_used_after_the_erase_that_ended_it(signin_world):
    """Over the same run: every token stored or staged when a full erase
    raised the epoch is never refreshed again, by any session."""
    world = signin_world
    ended: dict[str, int] = {}                 # token -> how many refreshes had been asked by then
    real = type(world.store).bump_epoch

    def bump(store):
        for name in (ACTIVE_NAME, STAGED_NAME):
            if name in world.files():
                token = json.loads(world.files()[name])["refresh_token"]
                ended.setdefault(token, len(world.google.refreshes))
        return real(store)
    with world.patched(type(world.store), "bump_epoch", bump):
        every_sign_in_path(world)
    assert {"rt-last", "rt-last-stage", "rt-after"} <= set(ended)
    for token, asked_by_then in ended.items():
        later = [used for used, _client in world.google.refreshes[asked_by_then:]]
        assert token not in later, token
