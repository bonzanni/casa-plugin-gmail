"""The store: one active record, one stage, the sign-in epoch and the queued
notices, all in the plugin's data directory.

Two slots exist because the account a code authorizes is only known after the
exchange. Committing before that check would let a consent by the wrong
account destroy a working sign-in; checking before any durable write would
lose a grant whose one-use code is already spent. So: stage durably, verify,
promote.

The sign-in epoch is a counter a full erase raises. Every record carries the
epoch it was made in, and one function, `is_current`, judges every kind of
record by it: a record of another epoch is never acted on as current, so
nothing made before an erase is served, promoted or relayed after it.

A file that is there and cannot be read is never treated as an absent one:
the readers raise SignInUnreadable, so no step writes a new file over it or
starts a new sign-in beside it. A file whose content is not in the current
format (see `records`) is not a sign-in and reads as absent; the next write
replaces it.

The store takes no lock. Every write and removal here, and every read that
decides one, is the caller's to make under `locks.collect_lock`.
"""
from __future__ import annotations

import dataclasses
import json
import time
from pathlib import Path

from . import durable, records
from .errors import SignInUnreadable, StagedFlowMismatch
from .records import Credential, Owner

ACTIVE_NAME = "oauth_token.json"
STAGED_NAME = "oauth_token.staged.json"
NOTICE_NAME = "pending_notices.json"
EPOCH_NAME = "sign_in_epoch"          # a bare integer; 0 when absent; no erase deletes it

# How many answers may carry a queued notice before it is retired. Three
# covers a retried collect within one process and a restart or two, without
# letting a sentence repeat for ever.
NOTICE_OFFER_LIMIT = 3

_ABSENT = object()        # no such file
_GARBLED = object()       # a file whose content is not JSON


class TokenStore:
    def __init__(self, data_dir: str, *, read_fault_text: str):
        self._dir = Path(data_dir)
        self._read_fault_text = read_fault_text
        self._active = self._dir / ACTIVE_NAME
        self._staged = self._dir / STAGED_NAME
        self._notices = self._dir / NOTICE_NAME
        self._epoch = self._dir / EPOCH_NAME

    @property
    def dir(self) -> Path:
        return self._dir

    def _read(self, path: Path):
        """The JSON value `path` holds; _ABSENT when there is no such file,
        _GARBLED when its content is not JSON. A file that is there and
        cannot be read raises SignInUnreadable."""
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return _ABSENT
        except OSError as exc:
            raise SignInUnreadable(self._read_fault_text) from None
        try:
            return json.loads(data)
        except (ValueError, RecursionError):      # not JSON, or nested too deep to be a record
            return _GARBLED

    # ── The sign-in epoch ────────────────────────────────────────────────────

    def epoch(self) -> int:
        """The current sign-in epoch; 0 when the file is absent.

        SignInUnreadable when the file is there and does not hold an integer
        of 0 or more. Guessing 0 would bring a sign-in from before an erase
        back into use, and accepting a negative number would hide a working
        sign-in while every new link is rejected.
        """
        value = self._read(self._epoch)
        if value is _ABSENT:
            return 0
        if not records.is_epoch(value):
            raise SignInUnreadable(self._read_fault_text)
        return value

    def bump_epoch(self) -> int:
        """Raise the epoch, durably. Returns the new one."""
        value = self.epoch() + 1
        self._dir.mkdir(parents=True, exist_ok=True)
        durable.durable_write(self._epoch, value)
        return value

    def is_current(self, record_epoch: int) -> bool:
        """The epoch rule, for every kind of record: an active record, a
        stage, a notice and a link's meta are current only when they were
        made in the epoch in force now."""
        return record_epoch == self.epoch()

    # ── The two slots ────────────────────────────────────────────────────────

    def _current(self, cred: Credential | None) -> Credential | None:
        if cred is None or not self.is_current(cred.epoch):
            return None
        return cred

    def load_active(self) -> Credential | None:
        """The stored sign-in; None when there is none in the current format
        or its epoch is not the current one."""
        return self._current(records.parse_active(self._read(self._active)))

    def load_staged(self) -> Credential | None:
        """The stage; None when there is none in the current format or its
        epoch is not the current one."""
        return self._current(records.parse_staged(self._read(self._staged)))

    def stage(self, refresh_token: str, flow: str, minted_ts: float, scopes, owner: Owner) -> None:
        """Write a just-exchanged grant to the staged slot, stamped with the
        current epoch.

        `minted_ts` is Casa's mint time of the attempt's link. It orders
        sign-ins, so a stage without one is refused (ValueError): written as
        0 it could later be replaced by an older link.
        """
        if not records.is_mint_time(minted_ts):
            raise ValueError(f"a stage needs the mint time of its link, a float above 0; got {minted_ts!r}")
        cred = Credential(
            refresh_token=refresh_token, flow=flow, generation=minted_ts, account=None,
            scopes=tuple(scopes), epoch=self.epoch(), owner=owner, staged_ts=time.time())
        payload = records.staged_payload(cred)
        self._dir.mkdir(parents=True, exist_ok=True)
        durable.durable_write(self._staged, payload)

    def promote(self, expected_flow: str, account: str) -> Credential:
        """Make the stage the active record for `account`, and return the
        record as it is stored. Refuses unless the slot still holds
        `expected_flow`, and then changes nothing.

        Binding the promotion to a flow stops a slot replaced by a concurrent
        pass from being promoted under another flow's verified account. The
        record keeps the stage's epoch and owner.
        """
        staged = self._staged_flow(expected_flow)
        cred = self._write_active(Credential(
            refresh_token=staged.refresh_token, flow=staged.flow, generation=staged.generation,
            account=account, scopes=staged.scopes, epoch=staged.epoch, owner=staged.owner))
        self.discard_staged()
        return cred

    def record_verdict(self, flow: str, disposition: str, message: str,
                       account: str | None = None) -> Credential:
        """Write on the stage the decision not to connect it; every other
        field stays. Refuses as `promote` does, and then changes nothing.

        The verdict is written before anything is done about it, so a process
        stopped part-way finishes the same decision and never asks Google
        again, whose second answer could differ.
        """
        staged = self._staged_flow(flow)
        cred = dataclasses.replace(staged, verdict={
            "disposition": disposition, "message": message, "account": account})
        durable.durable_write(self._staged, records.staged_payload(cred))
        return cred

    def _staged_flow(self, flow: str) -> Credential:
        staged = self.load_staged()
        if staged is None or staged.flow != flow:
            raise StagedFlowMismatch("the staged sign-in is absent or belongs to a different flow")
        return staged

    def write_active(self, cred: Credential) -> None:
        """Write `cred` as the active record, stamped with the time of this
        write. Refuses (ValueError) a record that would not be read back."""
        self._write_active(cred)

    def _write_active(self, cred: Credential) -> Credential:
        cred = dataclasses.replace(cred, committed_ts=time.time(), staged_ts=0.0, verdict=None)
        payload = records.active_payload(cred)
        self._dir.mkdir(parents=True, exist_ok=True)
        durable.durable_write(self._active, payload)
        return cred

    def discard_staged(self) -> None:
        durable.unlink_durably(self._staged)

    def remove_active(self) -> None:
        durable.unlink_durably(self._active)

    # ── Queued notices ───────────────────────────────────────────────────────
    # A sign-in can be settled with nobody listening: a recovery finishes a
    # stage and acks it, and Casa's ack tears the attempt down, so the next
    # collect finds nothing left to report. The sentence is queued here,
    # before the ack it describes, for that collect to relay.
    #
    # Delivery is at least once. Returning a sentence from a tool is no proof
    # that anybody read it, so a notice is not removed when it is relayed:
    # it counts how many answers carried it and is retired at
    # NOTICE_OFFER_LIMIT. The count is durable, so a restart neither resets
    # it nor exempts anything.
    #
    # A notice is keyed by flow and disposition, so queueing the same outcome
    # again (a settlement whose ack failed, settled again by the next
    # recovery) adds nothing.

    def notice_holds(self, notice: dict) -> bool:
        """The notice rule. A notice holds while it is of the current epoch
        and, when it announces a completed sign-in, while that sign-in is the
        active record: present, same owner, same flow.

        So a "connected" sentence does not hold after an erase, after another
        session's sign-in replaced the record, after a later sign-in of the
        same session replaced it, or after the record was removed. A notice
        that does not hold is never relayed, and every rewrite of the notice
        file drops it. Every other notice reports an attempt that has already
        failed, which nothing later makes untrue.
        """
        if not self.is_current(notice["epoch"]):
            return False
        flow = records.connected_flow(notice["key"])
        if flow is None:
            return True
        active = self.load_active()
        return active is not None and active.flow == flow and active.owner.same(notice["owner"])

    def _stays(self, notice: dict) -> bool:
        return notice["offered"] < NOTICE_OFFER_LIMIT and self.notice_holds(notice)

    def queue_notice(self, key: str, message: str, owner: Owner) -> None:
        """Durably record a sentence for the session `owner`, at most once
        per `key`, stamped with the current epoch. The rewrite drops every
        notice, whoever's, that no longer holds.

        Call it before the ack it describes: the ack tears the attempt down,
        so a notice written after it would be lost by a stop in between.
        """
        notice = {"key": key, "message": message, "offered": 0, "epoch": self.epoch(), "owner": owner}
        records.notices_payload([notice])            # ValueError unless it would be read back
        queued = self._load_records()
        kept = [item for item in queued if self._stays(item)]
        if all(item["key"] != key for item in kept) and self._stays(notice):
            kept.append(notice)
        self._write_records(queued, kept)

    def peek_notices(self, owner: Owner) -> list[dict]:
        """The queued notices of the session `owner`, in the order they were
        queued. Reads only: it removes nothing, counts nothing and does not
        say whether a notice still holds."""
        return [dict(item) for item in self._load_records() if item["owner"].same(owner)]

    def record_notices_offered(self, owner: Owner, relayed=None) -> None:
        """Count one offer against each notice of `owner` that an answer
        carried, and rewrite the notice file: a notice that reached
        NOTICE_OFFER_LIMIT is dropped, and so is every notice, whoever's,
        that no longer holds.

        `relayed` names the keys the answer carried; None means every notice
        of `owner` that holds. A notice that holds and was withheld keeps its
        count, and a notice of another session that holds is left as it is.

        Call it only once the answer is complete: counting earlier would let
        a later failure of the pass use up an offer nobody read.
        """
        relayed = None if relayed is None else set(relayed)
        queued = self._load_records()
        kept = []
        for item in queued:
            if not self.notice_holds(item):
                continue
            if item["owner"].same(owner) and (relayed is None or item["key"] in relayed):
                item = {**item, "offered": item["offered"] + 1}
            if item["offered"] < NOTICE_OFFER_LIMIT:
                kept.append(item)
        self._write_records(queued, kept)

    def _load_records(self) -> list[dict]:
        """Only a missing file is "no notices". A file that cannot be read
        raises, so no rewrite ever replaces notices it could not read."""
        return records.parse_notices(self._read(self._notices))

    def _write_records(self, queued: list[dict], kept: list[dict]) -> None:
        if kept == queued:
            return
        if not kept:
            durable.unlink_durably(self._notices)
            return
        self._dir.mkdir(parents=True, exist_ok=True)
        durable.durable_write(self._notices, records.notices_payload(kept))
