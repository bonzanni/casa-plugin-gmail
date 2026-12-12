"""The on-disk format of a sign-in, in one place.

Four kinds of record carry a sign-in's state: the active record
(`oauth_token.json`), the stage (`oauth_token.staged.json`), the queued
notices (`pending_notices.json`) and the meta of a sign-in link minted at
Casa. Each names the sign-in epoch it was made in and the session that made
it, so no reader has to guess either.

There is one format, schema 4 (link meta 2), and it is read strictly: a
record with a key missing, a value of the wrong type, or a value of the right
type that the format excludes is not a record, and the parser answers None.
Unknown extra keys are ignored. Nothing here reads any earlier format.

The writers write every key, and refuse (ValueError) to produce a payload its
own parser would not read back: a sign-in is never stored in a shape that
would hide it from the next reader.

The one thing a reader does not hold a stored value to is the letter case of
an address: it is read as stored, and compared normalised (`Owner.same`).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

SCHEMA_VERSION = 4          # the three files
LINK_META_VERSION = 2       # the meta of a link minted at Casa

# The disposition of the notice that announces a completed sign-in. Its key
# names the flow of the record it announces.
CONNECTED = "connected"

_FLOW = re.compile(r"[0-9a-f]{64}")
_NOTICE_KEY = re.compile(r"([0-9a-f]{64}):(\S+)")
_MISSING = object()
_BAD = object()


def normalise(address: str) -> str:
    """An address as it is compared: stripped and lower-cased."""
    return address.strip().lower()


@dataclass(frozen=True)
class Owner:
    """The session configuration that made a record: its configured address
    and its OAuth client ID."""
    address: str
    client: str

    def same(self, other) -> bool:
        """Whether `other` is this owner. Addresses are compared normalised,
        so a record is never another session's for its letter case alone; a
        client ID is compared as it is."""
        return (isinstance(other, Owner) and self.client == other.client
                and normalise(self.address) == normalise(other.address))


@dataclass(frozen=True)
class Credential:
    """An active record or a stage. Epoch and owner have no default: no
    record exists without them."""
    refresh_token: str
    flow: str                 # the sign-in attempt's state hash
    generation: float         # Casa's mint time of the attempt's link, > 0
    account: str | None       # active: the address Google verified; stage: None
    scopes: tuple[str, ...]
    epoch: int
    owner: Owner
    staged_ts: float = 0.0          # stage only
    verdict: dict | None = None     # stage only: {"disposition", "message", "account"}
    committed_ts: float = 0.0       # active only


# ── Shapes ───────────────────────────────────────────────────────────────────

def _is_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_flow(value) -> bool:
    return isinstance(value, str) and _FLOW.fullmatch(value) is not None


def _is_time(value) -> bool:
    # A float, never an integer or a bool: the writers write nothing else.
    return type(value) is float and math.isfinite(value) and value > 0


def is_mint_time(value) -> bool:
    """Casa's mint time of a sign-in link, as a record carries it: a float
    above 0. A link without one is never staged."""
    return _is_time(value)


def is_epoch(value) -> bool:
    """A sign-in epoch, or a notice's offer count: an integer of any width,
    0 or more, never a bool."""
    return type(value) is int and value >= 0


def _has_version(raw, version: int) -> bool:
    return isinstance(raw, dict) and type(raw.get("v")) is int and raw["v"] == version


def _owner(raw) -> Owner | None:
    if not isinstance(raw, dict):
        return None
    address, client = raw.get("address"), raw.get("client")
    if not _is_text(address) or not _is_text(client):
        return None
    return Owner(address, client)


def _scopes(raw, *, at_least_one: bool) -> tuple[str, ...] | None:
    if not isinstance(raw, list) or not all(_is_text(scope) for scope in raw):
        return None
    if at_least_one and not raw:
        return None
    return tuple(raw)


def _verdict(raw):
    """None (undecided), the verdict's three keys, or _BAD."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return _BAD
    disposition, message = raw.get("disposition"), raw.get("message")
    account = raw.get("account", _MISSING)
    if not _is_text(disposition) or not _is_text(message):
        return _BAD
    if account is not None and not _is_text(account):
        return _BAD
    return {"disposition": disposition, "message": message, "account": account}


# ── Readers ──────────────────────────────────────────────────────────────────

def parse_active(raw) -> Credential | None:
    """The active record `raw` holds, or None unless it is exactly one."""
    if not _has_version(raw, SCHEMA_VERSION):
        return None
    owner = _owner(raw.get("owner"))
    scopes = _scopes(raw.get("scopes"), at_least_one=True)
    if owner is None or scopes is None:
        return None
    if not (_is_text(raw.get("refresh_token")) and _is_flow(raw.get("flow"))
            and _is_time(raw.get("generation")) and _is_text(raw.get("account"))
            and is_epoch(raw.get("epoch")) and _is_time(raw.get("committed_ts"))):
        return None
    return Credential(
        refresh_token=raw["refresh_token"], flow=raw["flow"], generation=raw["generation"],
        account=raw["account"], scopes=scopes, epoch=raw["epoch"], owner=owner,
        committed_ts=raw["committed_ts"])


def parse_staged(raw) -> Credential | None:
    """The stage `raw` holds, or None unless it is exactly one."""
    if not _has_version(raw, SCHEMA_VERSION):
        return None
    owner = _owner(raw.get("owner"))
    scopes = _scopes(raw.get("scopes"), at_least_one=False)
    verdict = _verdict(raw.get("verdict", _BAD))
    if owner is None or scopes is None or verdict is _BAD:
        return None
    if not (_is_text(raw.get("refresh_token")) and _is_flow(raw.get("flow"))
            and _is_time(raw.get("generation")) and is_epoch(raw.get("epoch"))
            and _is_time(raw.get("staged_ts"))):
        return None
    return Credential(
        refresh_token=raw["refresh_token"], flow=raw["flow"], generation=raw["generation"],
        account=None, scopes=scopes, epoch=raw["epoch"], owner=owner,
        staged_ts=raw["staged_ts"], verdict=verdict)


def _notice(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    owner = _owner(raw.get("owner"))
    key = raw.get("key")
    if owner is None or not isinstance(key, str) or _NOTICE_KEY.fullmatch(key) is None:
        return None
    if not (_is_text(raw.get("message")) and is_epoch(raw.get("offered"))
            and is_epoch(raw.get("epoch"))):
        return None
    return {"key": key, "message": raw["message"], "offered": raw["offered"],
            "epoch": raw["epoch"], "owner": owner}


def parse_notices(raw) -> list[dict]:
    """The queued notices `raw` holds, in order: each a dict with `key`,
    `message`, `offered`, `epoch` and `owner` (an Owner). [] unless `raw` is
    a notice file of the current format; an entry that is not a complete
    notice is skipped."""
    if not _has_version(raw, SCHEMA_VERSION) or not isinstance(raw.get("notices"), list):
        return []
    return [notice for notice in map(_notice, raw["notices"]) if notice is not None]


def mint_kind(slug: str) -> str:
    """The kind a plugin's sign-in links carry at Casa."""
    return f"{slug}-oauth"


def parse_link_meta(meta, slug: str) -> tuple[int, Owner] | None:
    """(epoch, owner) of a sign-in link the plugin `slug` minted, or None
    unless `meta` is exactly such a link's meta."""
    if not _has_version(meta, LINK_META_VERSION) or meta.get("kind") != mint_kind(slug):
        return None
    owner = _owner(meta.get("owner"))
    if owner is None or not is_epoch(meta.get("epoch")):
        return None
    return meta["epoch"], owner


# ── Notice keys ──────────────────────────────────────────────────────────────

def notice_key(flow: str, disposition: str) -> str:
    return f"{flow}:{disposition}"


def connected_flow(key: str) -> str | None:
    """The flow whose completed sign-in the notice `key` announces; None for
    every other notice."""
    match = _NOTICE_KEY.fullmatch(key)
    if match is None or match.group(2) != CONNECTED:
        return None
    return match.group(1)


# ── Writers ──────────────────────────────────────────────────────────────────

def _owner_payload(owner):
    if not isinstance(owner, Owner):
        return None
    return {"address": owner.address, "client": owner.client}


def _list(value):
    return list(value) if isinstance(value, (tuple, list)) else value


def active_payload(cred: Credential) -> dict:
    """The active record as it is written: every key, nothing else."""
    payload = {
        "v": SCHEMA_VERSION,
        "refresh_token": cred.refresh_token,
        "flow": cred.flow,
        "generation": cred.generation,
        "account": cred.account,
        "scopes": _list(cred.scopes),
        "epoch": cred.epoch,
        "owner": _owner_payload(cred.owner),
        "committed_ts": cred.committed_ts,
    }
    if parse_active(payload) is None:
        raise ValueError("not a complete active record: it would not be read back")
    return payload


def staged_payload(cred: Credential) -> dict:
    """The stage as it is written: every key, nothing else. An undecided
    stage carries a null verdict."""
    payload = {
        "v": SCHEMA_VERSION,
        "refresh_token": cred.refresh_token,
        "flow": cred.flow,
        "generation": cred.generation,
        "scopes": _list(cred.scopes),
        "staged_ts": cred.staged_ts,
        "epoch": cred.epoch,
        "verdict": cred.verdict,
        "owner": _owner_payload(cred.owner),
    }
    if parse_staged(payload) is None:
        raise ValueError("not a complete stage: it would not be read back")
    return payload


def notices_payload(items: list[dict]) -> dict:
    """The notice file as it is written. Never for an empty list: the file is
    removed when nothing is queued."""
    payload = {"v": SCHEMA_VERSION, "notices": [
        {"key": item.get("key"), "message": item.get("message"), "offered": item.get("offered"),
         "epoch": item.get("epoch"), "owner": _owner_payload(item.get("owner"))}
        for item in items]}
    if not items or len(parse_notices(payload)) != len(items):
        raise ValueError("not a complete notice list: it would not be read back")
    return payload


def link_meta_payload(slug: str, epoch: int, owner: Owner) -> dict:
    """The meta a sign-in link is minted with at Casa."""
    payload = {"kind": mint_kind(slug), "v": LINK_META_VERSION, "epoch": epoch,
               "owner": _owner_payload(owner)}
    if not _is_text(slug) or parse_link_meta(payload, slug) is None:
        raise ValueError("not a complete link meta: it would not be read back")
    return payload
