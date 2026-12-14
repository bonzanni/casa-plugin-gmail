"""`LeakGuard`: fails a test when a token its Google issued reaches a text.

A guard remembers values and looks for them, exactly as they are:

- in whatever a test hands to `check`: a text, an exception, a tool's
  answer;
- while the `leak_guard` fixture is in use, in every log record that
  reaches the root logger, as it is emitted;
- and in the output pytest captured for the test (see `fixtures`).

The stand-in for Google's account side registers every refresh token and
access token it issues with the guard it was given. A test registers the
literals it makes up itself.

What it does not see: output a test read itself (`capsys`), an exception a
test caught, a logger that does not propagate to the root, and warnings. A
test passes the first two to `check`.

A traceback is read for what each exception in it says, not for its source
lines: those quote the test's own code, the literals in it included.
"""
from __future__ import annotations

import contextlib
import logging
import traceback

__all__ = ["LeakGuard"]

_FOUND = "the leak guard found a value it remembers in "

# Renderings of a traceback or a stack, source lines included, that a
# formatter keeps on the record. The exception itself is read instead.
_RENDERED = frozenset({"exc_text", "stack_info"})

# What one look has read already, by `id`: each exception and container
# once, however they refer to each other. The object is kept beside its
# `id` until the look is over. An `id` names an object only while it lives,
# and a container a property built for the asking would otherwise be gone
# before the next one is made, perhaps in its place and under its `id`.
_Seen = dict[int, object]


class _Records(logging.Handler):
    """Hands every record it is given to its guard. It never raises where
    the record is logged: the code under test goes on as it would."""

    def __init__(self, guard: "LeakGuard"):
        super().__init__(level=logging.NOTSET)
        self.guard = guard

    def emit(self, record: logging.LogRecord) -> None:
        self.guard.leaks.extend(self.guard._in_record(record))


class LeakGuard:
    """One per test. `leaks` lists where a watched log record held a
    remembered value; the `leak_guard` fixture fails the test on any."""

    def __init__(self):
        self._texts: set[str] = set()
        self._bytes: set[bytes] = set()
        self.leaks: list[str] = []

    def remember(self, value) -> None:
        """Look for `value` (a `str` or `bytes`) from now on. An empty value
        is nothing to look for."""
        if isinstance(value, str):
            text, raw = value, value.encode("utf-8", "surrogateescape")
        elif isinstance(value, (bytes, bytearray)):
            raw = bytes(value)
            text = raw.decode("utf-8", "surrogateescape")
        else:
            raise TypeError(f"a guard remembers a str or bytes, not {type(value).__name__}")
        if text:
            self._texts.add(text)
            self._bytes.add(raw)

    def check(self, *things) -> None:
        """Raise AssertionError if a remembered value is in any of `things`,
        saying in which and where, never the value.

        A `str` or `bytes` is searched. An exception is read as a traceback
        shows it and as code reads it: its `str`, its `repr`, its `args`,
        its public attributes that are texts or containers, then its cause,
        its context unless suppressed, and the members of a group, each
        exception once. A dict, list, tuple or set is searched through. Any
        other object is read through its `repr`."""
        seen: _Seen = {}
        found = [where for number, thing in enumerate(things, 1)
                 for where in self._find(thing, f"thing {number}", seen)]
        if found:
            raise AssertionError(_FOUND + "; ".join(found))

    # ── Looking ──────────────────────────────────────────────────────────────

    def _holds(self, text: str) -> bool:
        return any(value in text for value in self._texts)

    def _find(self, thing, where: str, seen: _Seen) -> list[str]:
        if thing is None or not self._texts:
            return []
        kind = type(thing)
        if issubclass(kind, str):
            return [f"{where} (a str)"] if self._holds(thing) else []
        if issubclass(kind, (bytes, bytearray, memoryview)):
            raw = bytes(thing)
            return ([f"{where} (a {kind.__name__})"]
                    if any(value in raw for value in self._bytes) else [])
        if issubclass(kind, (bool, int, float)):
            return []
        if issubclass(kind, BaseException):
            return self._in_exception(thing, where, seen)
        if issubclass(kind, (dict, list, tuple, set, frozenset)):
            if id(thing) in seen:
                return []
            seen[id(thing)] = thing
            if issubclass(kind, dict):
                return self._in_dict(thing, where, seen)
            if issubclass(kind, (list, tuple)):
                return [found for index, member in enumerate(thing)
                        for found in self._find(member, f"{where}[{index}]", seen)]
            return [found for member in thing
                    for found in self._find(member, f"{where} (a member)", seen)]
        try:
            text = repr(thing)
        except Exception:
            return []                   # nothing to read
        return [f"{where} (the repr of a {kind.__name__})"] if self._holds(text) else []

    def _in_dict(self, thing: dict, where: str, seen: _Seen) -> list[str]:
        found = []
        for key, value in thing.items():
            in_key = self._find(key, f"{where} (a key)", seen)
            found += in_key
            # A key that holds the value is not named.
            found += self._find(value, f"{where}[...]" if in_key else f"{where}[{key!r}]", seen)
        return found

    def _in_exception(self, exc: BaseException, where: str, seen: _Seen) -> list[str]:
        if id(exc) in seen:
            return []
        seen[id(exc)] = exc
        where = f"{where}: {type(exc).__name__}"
        found = []
        for label, read in (("str()", str), ("repr()", repr),
                            ("what a traceback says of it", _said)):
            try:
                text = read(exc)
            except Exception:
                continue
            if self._holds(text):
                found.append(f"{where}, {label}")
        found += self._find(exc.args, f"{where}, args", seen)
        if exc.__cause__ is not None:
            found += self._in_exception(exc.__cause__, f"{where}, its cause", seen)
        if exc.__context__ is not None and not exc.__suppress_context__:
            found += self._in_exception(exc.__context__, f"{where}, its context", seen)
        if isinstance(exc, BaseExceptionGroup):
            for number, member in enumerate(exc.exceptions, 1):
                found += self._in_exception(member, f"{where}, member {number}", seen)
        for name in dir(exc):
            if name.startswith("_") or name == "args":
                continue
            if name == "exceptions" and isinstance(exc, BaseExceptionGroup):
                continue                # a group's members, read above
            try:
                value = getattr(exc, name)
            except Exception:
                continue                # a property that has nothing to give
            if isinstance(value, (str, bytes, bytearray, dict, list, tuple, set, frozenset)):
                found += self._find(value, f"{where}, .{name}", seen)
        return found

    # ── Log records ──────────────────────────────────────────────────────────

    def _in_record(self, record: logging.LogRecord) -> list[str]:
        """Where `record` holds a remembered value: its message as it would
        be written, and every field it carries (its arguments, the fields a
        caller added, the exception it was logged with)."""
        if not self._texts:
            return []
        where = f"a log record of {record.name}"
        found = []
        try:
            message = record.getMessage()
        except Exception:
            message = ""                # arguments that do not fit: read apart, below
        if self._holds(message):
            found.append(f"{where}, its message")
        seen: _Seen = {}
        for name, value in list(vars(record).items()):
            if name not in _RENDERED:
                found += self._find(value, f"{where}, {name}", seen)
        return found

    @contextlib.contextmanager
    def _watching(self):
        """While open, every record that reaches the root logger is read."""
        handler = _Records(self)
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            yield
        finally:
            root.removeHandler(handler)

    def _output(self, name: str, text: str) -> str | None:
        """What to say when captured output called `name` holds a
        remembered value; None when it does not."""
        return _FOUND + name if self._texts and self._holds(text) else None


def _said(exc: BaseException) -> str:
    """What a rendered traceback prints of `exc` itself: its type, its
    text, its notes."""
    return "".join(traceback.format_exception_only(exc))
