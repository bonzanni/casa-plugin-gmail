"""`AccessToken`: a Google access token that does not turn into text by
accident.

`SignIn.access_token()` hands a plugin the access token of the grant in
service as this object, for a transfer the plugin sends itself. The value
comes out through `reveal()` alone. `str`, `repr` and `format` give the
placeholder; pickling and copying refuse; `scrub` replaces the value in a
text that came back from whatever was given the token.

This guards against the value reaching a log line, an error text or a tool
answer by accident. It is not a boundary: `reveal()` is public, and what is
done with the value after it is the caller's.

The value is not an attribute of the object. It is kept in a mapping of this
module, keyed by the object and held weakly, so it goes when the object
does and nothing that walks an object's attributes finds it.
"""
from __future__ import annotations

import weakref
from typing import final

__all__ = ["AccessToken"]

_VALUES: "weakref.WeakKeyDictionary[AccessToken, str]" = weakref.WeakKeyDictionary()


@final
class AccessToken:
    """One access token. Equality and hash are the object's own: two tokens
    are never compared by value."""

    __slots__ = ("__weakref__",)

    PLACEHOLDER = "<Google access token>"

    def __init__(self, value: str):
        if type(value) is not str:
            raise TypeError(f"an access token is a str, not {type(value).__name__}")
        if not value or not value.isascii():
            raise ValueError("an access token is not empty and is ASCII")
        _VALUES[self] = value

    def __init_subclass__(cls, **kwargs):
        raise TypeError("AccessToken has no subclass")

    def reveal(self) -> str:
        """The value: read where it is sent, in one place, and kept in no
        other name."""
        return _VALUES[self]

    def scrub(self, text):
        """`text` (a `str` or `bytes`, exactly) with every occurrence of
        the value replaced by the placeholder. Anything else is a TypeError,
        a subclass of either included: its own `replace` would be handed
        the value."""
        kind = type(text)
        if kind is not str and kind is not bytes:
            raise TypeError(f"scrub takes a str or bytes, not {kind.__name__}")
        if kind is str:
            return text.replace(_VALUES[self], self.PLACEHOLDER)
        return text.replace(_VALUES[self].encode("ascii"), self.PLACEHOLDER.encode("ascii"))

    def __repr__(self) -> str:
        return self.PLACEHOLDER

    def __str__(self) -> str:
        return self.PLACEHOLDER

    def __format__(self, spec: str) -> str:
        return format(self.PLACEHOLDER, spec)

    def __reduce_ex__(self, protocol):
        # Pickle, copy and deepcopy all come through here, and so does the
        # pickling of a bound method of the object.
        raise TypeError("an AccessToken is not pickled or copied")
