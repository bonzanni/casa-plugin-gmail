"""Casa's side of a sign-in, for tests: the callback spool and the broker.

`FakeCasa` runs the real `CasaCallback` over a spool in a temporary
directory. Casa's two protocol modules, which the plugin imports from Casa at
run time, are stood in for by modules that do the same file operations: a
mint leaves an attempt awaiting its redirect, a collect moves the result to a
held journal, an ack renames the attempt away. Every mint and ack is
recorded in order.

The rest is what Casa itself does between the plugin's calls, as methods a
test calls: `attempt` (a link was minted, and usually used), `redirect` (the
browser came back) and `claim` (Casa noticed a result that was picked up and
never acked).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import types
import urllib.parse
from pathlib import Path

from .. import casa_broker
from ..casa_broker import DepositFailed
from ..casa_callback import CALLBACK_NAME, CasaCallback

_HASH = re.compile(r"[0-9a-f]{64}")
_STATUSES = ("awaiting_redirect", "result_ready", "done")

# The first mint time the fake hands out, and the step between two. Casa's is
# the mtime of the link's file: a float.
FIRST_MINT_TS = 1800000010.0
MINT_STEP_S = 30.0


def state_hash(state: str) -> str:
    """Casa's name for a flow: the SHA-256 of the state the link carries."""
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


class FakeBroker:
    """Casa's deposit route, as `casa_broker.deposit_link` is called: it
    records each deposit and answers with a reference of Casa's shape, or
    refuses with `refuse`'s code as the real call raises it.

    `call_ids` holds, for each deposit it took, the id of the tool call
    being served at that moment (`casa_broker.call_id()`, None when none
    was): what the real call puts in the request as `tool_use_id`. A plugin
    reads it to check that its tool wrapper enters `SignIn.serving`. A
    refused deposit is in neither list."""

    def __init__(self):
        self.deposits: list[tuple[str, str, str, str]] = []    # (slot, url, label, caption)
        self.call_ids: list[str | None] = []                   # one per deposit, in order
        self.refuse: str | None = None

    def __call__(self, slot: str, url: str, *, label: str, caption: str) -> str:
        if self.refuse is not None:
            raise DepositFailed(self.refuse)
        self.deposits.append((slot, url, label, caption))
        self.call_ids.append(casa_broker.call_id())
        return "casa-cap-%032x" % len(self.deposits)


class FakeCasa:
    def __init__(self, root: Path, monkeypatch, *, product: str, plugin: str = "example"):
        self.plugin_root = Path(root) / "plugin"
        self.spool_root = Path(root) / "spool"
        self.spool = self.spool_root / plugin
        self.effective = f"plg-{plugin}--{CALLBACK_NAME}"
        self.redirect_uri = f"https://casa.example.com/callback/{self.effective}"
        self.calls: list[tuple] = []        # ("mint", state, meta) | ("collect", hash) | ("ack", hash), in order
        self.broker = FakeBroker()
        self._clock = FIRST_MINT_TS - MINT_STEP_S
        self.plugin_root.mkdir(parents=True)
        for name in ("attempts", "results", "pending"):
            (self.spool / name).mkdir(parents=True)
        self.open_route()
        self._install_protocol(monkeypatch)
        self.cb = CasaCallback(str(self.plugin_root), product=product,
                               spool_root=str(self.spool_root))

    # ── What the plugin did, in order ────────────────────────────────────────

    @property
    def mints(self) -> list[tuple[str, dict]]:
        """(state, meta) of every link minted through the callback."""
        return [(call[1], call[2]) for call in self.calls if call[0] == "mint"]

    @property
    def minted(self) -> list[dict]:
        return [meta for _state, meta in self.mints]

    @property
    def acked(self) -> list[str]:
        return [call[1] for call in self.calls if call[0] == "ack"]

    @property
    def collected(self) -> list[str]:
        return [call[1] for call in self.calls if call[0] == "collect"]

    # ── The callback route ───────────────────────────────────────────────────

    def _index(self) -> Path:
        key = hashlib.sha256(os.path.realpath(self.plugin_root).encode("utf-8")).hexdigest()
        return self.spool_root / ".index" / f"{key}.json"

    def open_route(self) -> None:
        index = self._index()
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_text(json.dumps({
            "v": 1, "base_url": "https://casa.example.com", "plugin_dir": self.spool.name,
            "callbacks": {CALLBACK_NAME: {"effective": self.effective,
                                          "redirect_uri": self.redirect_uri}}}))

    def close_route(self) -> None:
        """Casa closed the callback route: every use of it is unavailable."""
        self._index().unlink()

    # ── Casa's protocol modules ──────────────────────────────────────────────

    def _install_protocol(self, monkeypatch) -> None:
        spool = types.ModuleType("callback_spool")
        attempts = types.ModuleType("callback_attempts")

        def validate_attempt(obj, expect_hash=None):
            if not isinstance(obj, dict):
                return None
            h = obj.get("state_hash")
            if not isinstance(h, str) or not _HASH.fullmatch(h):
                return None
            if expect_hash is not None and h != expect_hash:
                return None
            if obj.get("status") not in _STATUSES:
                return None
            if (obj.get("outcome") is not None) != (obj.get("status") == "done"):
                return None
            if not isinstance(obj.get("claimed"), bool):
                return None
            ts = obj.get("minted_ts")
            if ts is not None and (isinstance(ts, bool) or not isinstance(ts, (int, float))):
                return None
            return dict(obj)

        def mint(plugin_dir, state, meta=None):
            self.calls.append(("mint", state, meta))
            self._write_attempt(state_hash(state), status="awaiting_redirect", meta=meta,
                                minted_ts=self.next_mint_time())

        def collect(plugin_dir, h):
            self.calls.append(("collect", h))
            results = Path(plugin_dir) / "results"
            held = results / f".collect-{h}-deadbeef"
            os.rename(results / f"{h}.json", held)            # FileNotFoundError: not published yet
            return json.loads(held.read_text()), held

        def ack(plugin_dir, h):
            self.calls.append(("ack", h))
            directory = Path(plugin_dir) / "attempts"
            try:
                os.rename(directory / f"{h}.json", directory / f".ack-{h}")
            except FileNotFoundError:
                pass                                           # already settled
            return True

        attempts.validate_attempt = validate_attempt
        spool.state_hash = state_hash
        spool.mint, spool.collect, spool.ack = mint, collect, ack
        monkeypatch.setitem(sys.modules, "callback_spool", spool)
        monkeypatch.setitem(sys.modules, "callback_attempts", attempts)

    def next_mint_time(self) -> float:
        """The next mint time of the fake's clock."""
        self._clock += MINT_STEP_S
        return self._clock

    def _attempt_path(self, h: str) -> Path:
        return self.spool / "attempts" / f"{h}.json"

    def _write_attempt(self, h: str, **fields) -> dict:
        record = {"v": 1, "state_hash": h, "minted_ts": None, "status": "awaiting_redirect",
                  "outcome": None, "claimed": False, "meta": None, "nudges": 0,
                  "last_nudge_ts": None, "next_nudge_ts": None, "deferrals": 0, "noted": False,
                  "ended_ts": None}
        record.update(fields)
        self._attempt_path(h).write_text(json.dumps(record))
        return record

    # ── What Casa does between the plugin's calls ────────────────────────────

    def record(self, h: str) -> dict:
        """The attempt as Casa holds it now, or as it was when it was acked."""
        path = self._attempt_path(h)
        if not path.exists():
            path = path.with_name(f".ack-{h}")
        return json.loads(path.read_text())

    def attempt(self, state: str, meta, *, minted_ts="next", query=None, outcome=None) -> str:
        """A link minted with `state` and `meta`, as Casa lists it. With
        `query` (the pairs the browser came back with) its result is ready;
        with `outcome` it ended without one; with neither it still awaits its
        redirect. `minted_ts` "next" is the fake's clock; None is a link Casa
        has no mint time for. Returns the flow's hash."""
        h = state_hash(state)
        self._write_attempt(h, meta=meta, minted_ts=self.next_mint_time() if minted_ts == "next" else minted_ts)
        if outcome is not None:
            self.end(h, outcome)
        elif query is not None:
            self.redirect(h, query)
        return h

    def awaits_redirect(self, h: str) -> bool:
        """Whether Casa still lists the flow `h` (not acked) and waits for
        the browser to come back to it."""
        path = self._attempt_path(h)
        return path.exists() and json.loads(path.read_text())["status"] == "awaiting_redirect"

    def redirect(self, h: str, query) -> None:
        """The browser came back to Casa's callback with `query`, a list of
        [key, value] pairs: Casa publishes the result."""
        record = self.record(h)
        self._attempt_path(h).write_text(json.dumps(dict(record, status="result_ready")))
        (self.spool / "results" / f"{h}.json").write_text(json.dumps({
            "v": 1, "plugin": self.spool.name, "effective": self.effective,
            "received_at": (record["minted_ts"] or self._clock) + 1.0,
            "raw_query": urllib.parse.urlencode([tuple(pair) for pair in query]),
            "query": [list(pair) for pair in query]}))

    def end(self, h: str, outcome: str) -> None:
        """Casa ended the attempt without a result to collect (it expired,
        was evicted, ...)."""
        self._attempt_path(h).write_text(json.dumps(
            dict(self.record(h), status="done", outcome=outcome)))

    def claim(self, h: str) -> dict:
        """Casa noticing a result that a collector picked up and never
        acked: the attempt now says so. Casa never moves the result itself,
        so the collector's journal must already be there."""
        results = self.spool / "results"
        assert (results / f".collect-{h}-deadbeef").exists(), "the result was never collected"
        assert not (results / f"{h}.json").exists()
        record = dict(self.record(h), claimed=True)
        self._attempt_path(h).write_text(json.dumps(record))
        return record

    def waiting(self) -> list[str]:
        """The flows Casa still lists (not acked), newest first."""
        return [rec["state_hash"] for rec in self.cb.attempts()]
