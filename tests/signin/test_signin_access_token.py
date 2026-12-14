"""`AccessToken`: an access token that does not turn into text by accident.

A plugin that sends a Google access token somewhere itself (a download, an
upload) takes it from `SignIn.access_token()` as this object. The value
comes out through `reveal()` alone. Everything that makes a text of the
object gives the placeholder, everything that would copy or serialise it
refuses, and `scrub` takes the value out of a text that came back from
whatever was given the token.

It is a guard against the value reaching a text by accident, not a boundary:
`reveal()` is public.
"""
import copy
import gc
import json
import pickle
from unittest import mock

import pytest

import casa_google_signin
from casa_google_signin import AccessToken, access_token

VALUE = "ya29.a0-value-of-the-token"
PLACEHOLDER = "<Google access token>"


@pytest.fixture
def token():
    return AccessToken(VALUE)


def test_the_value_comes_out_through_reveal(token):
    assert token.reveal() == VALUE and type(token.reveal()) is str


def test_the_package_exports_it():
    assert casa_google_signin.AccessToken is access_token.AccessToken
    assert "AccessToken" in casa_google_signin.__all__
    assert AccessToken.PLACEHOLDER == PLACEHOLDER


# ── Every text of it is the placeholder ──────────────────────────────────────

@pytest.mark.parametrize("text", [
    str, repr, format, ascii,
    lambda token: f"{token}",
    lambda token: f"{token!r}",
    lambda token: f"{token!s}",
    lambda token: f"{token!a}",
    lambda token: "{}".format(token),
    lambda token: "{0!r}".format(token),
    lambda token: "%s" % token,
    lambda token: "%r" % token,
    lambda token: "%a" % token,
    lambda token: "%s" % (token,),
    lambda token: str([token]),
    lambda token: repr({"token": token}),
    lambda token: str(ValueError(token)),
    lambda token: repr(ValueError("failed", token)),
    lambda token: json.dumps(token, default=str),
    lambda token: json.dumps({"token": token}, default=repr),
], ids=["str", "repr", "format", "ascii", "f-string", "f-string-r", "f-string-s", "f-string-a",
        "str.format", "str.format-r", "percent-s", "percent-r", "percent-a", "percent-tuple",
        "in-a-list", "in-a-dict", "in-an-error", "in-an-errors-repr", "json-default-str",
        "json-default-repr"])
def test_a_text_made_of_it_holds_the_placeholder(token, text):
    made = text(token)
    assert PLACEHOLDER in made and VALUE not in made


@pytest.mark.parametrize("spec, made", [("", PLACEHOLDER), (">23", "  " + PLACEHOLDER),
                                        ("<22", PLACEHOLDER + " "), (".8", "<Google ")])
def test_a_format_spec_formats_the_placeholder(token, spec, made):
    assert format(token, spec) == made == f"{token:{spec}}"


def test_the_bound_method_that_reveals_it_does_not_print_it(token):
    assert VALUE not in repr(token.reveal) and PLACEHOLDER in repr(token.reveal)


# ── Nothing serialises or copies it ──────────────────────────────────────────

def test_json_refuses_it(token):
    with pytest.raises(TypeError):
        json.dumps(token)
    with pytest.raises(TypeError):
        json.dumps({"token": token})


@pytest.mark.parametrize("protocol", range(pickle.HIGHEST_PROTOCOL + 1))
def test_pickle_refuses_it_at_every_protocol(token, protocol):
    for thing in (token, [token], {"token": token}):
        with pytest.raises(TypeError, match="AccessToken"):
            pickle.dumps(thing, protocol)


@pytest.mark.parametrize("protocol", range(pickle.HIGHEST_PROTOCOL + 1))
def test_pickle_refuses_the_bound_method_that_reveals_it(token, protocol):
    """A bound method is pickled as its object and its name."""
    with pytest.raises(TypeError, match="AccessToken"):
        pickle.dumps(token.reveal, protocol)


@pytest.mark.parametrize("copier", [copy.copy, copy.deepcopy])
def test_it_is_not_copied(token, copier):
    for thing in (token, [token]) if copier is copy.deepcopy else (token,):
        with pytest.raises(TypeError, match="AccessToken"):
            copier(thing)


def test_it_is_not_bytes(token):
    with pytest.raises(TypeError):
        bytes(token)


def test_it_has_no_attributes_to_read(token):
    """No instance dictionary, and nothing reachable by name is the value
    or prints it."""
    with pytest.raises(TypeError):
        vars(token)
    assert not hasattr(token, "__dict__")
    for name in dir(token):
        try:
            attribute = getattr(token, name)
        except AttributeError:
            continue
        assert attribute != VALUE, name
        for text in (repr(attribute), str(attribute)):
            assert VALUE not in text, name
    assert VALUE not in repr(token.__getstate__())
    with pytest.raises(TypeError):
        token.__reduce__()
    with pytest.raises(TypeError):
        token.__reduce_ex__(pickle.HIGHEST_PROTOCOL)


def test_nothing_can_be_set_on_it(token):
    with pytest.raises(AttributeError):
        token.value = "x"
    with pytest.raises(AttributeError):
        token.note = "x"


def test_it_has_no_subclass():
    with pytest.raises(TypeError, match="AccessToken"):
        class Louder(AccessToken):          # noqa: F841
            def __repr__(self):
                return self.reveal()


def test_two_tokens_of_one_value_are_two_tokens(token):
    """Equality is identity: comparing never looks at the value."""
    other = AccessToken(VALUE)
    assert token == token and token != other and token != VALUE
    assert hash(token) != hash(VALUE) and len({token, other}) == 2
    assert type(token).__eq__ is object.__eq__ and type(token).__hash__ is object.__hash__


# ── What it is built from ────────────────────────────────────────────────────

@pytest.mark.parametrize("value", ["", "tökén", "ya29. ", "ya29.\x80"],
                         ids=["empty", "accented", "line-separator", "latin-1"])
def test_an_empty_or_non_ascii_value_is_refused(value):
    with pytest.raises(ValueError) as refused:
        AccessToken(value)
    assert not value or value not in str(refused.value)


class _Text(str):
    pass


@pytest.mark.parametrize("value", [None, 5, VALUE.encode(), bytearray(b"ya29"), [VALUE],
                                   _Text(VALUE), mock.Mock(spec=str)],
                         ids=["none", "number", "bytes", "bytearray", "list", "str-subclass",
                              "mock-of-str"])
def test_anything_but_a_str_is_refused(value):
    with pytest.raises(TypeError) as refused:
        AccessToken(value)
    assert VALUE not in str(refused.value)


def test_a_refused_value_leaves_nothing_behind():
    gc.collect()
    before = len(access_token._VALUES)
    for value in ("", "tökén", None):
        with pytest.raises((TypeError, ValueError)):
            AccessToken(value)
    assert len(access_token._VALUES) == before


# ── scrub ────────────────────────────────────────────────────────────────────

def test_scrub_replaces_the_value_in_a_str(token):
    said = f"curl: (22) GET https://example.com/f?access_token={VALUE} with Bearer {VALUE}: 403"
    assert token.scrub(said) == (f"curl: (22) GET https://example.com/f?access_token={PLACEHOLDER}"
                                 f" with Bearer {PLACEHOLDER}: 403")
    assert token.scrub("nothing of it") == "nothing of it" and token.scrub("") == ""
    assert type(token.scrub(said)) is str


def test_scrub_replaces_the_value_in_bytes(token):
    said = b"> Authorization: Bearer " + VALUE.encode() + b"\r\n\xff\xfe< HTTP/1.1 403"
    assert token.scrub(said) == (b"> Authorization: Bearer " + PLACEHOLDER.encode()
                                 + b"\r\n\xff\xfe< HTTP/1.1 403")
    assert token.scrub(b"") == b"" and type(token.scrub(said)) is bytes


def test_scrub_replaces_the_exact_value_only(token):
    """Not a pattern: another token, a part of this one and this one in
    other letters are left as they are."""
    for other in (VALUE[:-1], VALUE.upper(), "ya29.another-token"):
        assert token.scrub(f"Bearer {other}") == f"Bearer {other}"


def test_scrub_refuses_a_mock_of_a_str_and_gives_it_nothing(token):
    """Such an object passes for a str and records every call made on it:
    a replacement run on it would hand it the value."""
    text = mock.Mock(spec=str)
    assert isinstance(text, str)
    with pytest.raises(TypeError):
        token.scrub(text)
    assert text.mock_calls == [] and text.method_calls == []


def test_scrub_refuses_a_subclass_of_str_or_bytes_and_gives_it_nothing(token):
    given = []

    class Text(str):
        def replace(self, old, new, count=-1):
            given.append(old)
            return self

    class Bytes(bytes):
        def replace(self, old, new, count=-1):
            given.append(old)
            return self

    for text in (Text(f"Bearer {VALUE}"), Bytes(b"Bearer"), _Text("x")):
        with pytest.raises(TypeError):
            token.scrub(text)
    assert given == []


@pytest.mark.parametrize("text", [None, 5, bytearray(b"x"), memoryview(b"x"), ["x"], {"x": "y"},
                                  ValueError("x")],
                         ids=["none", "number", "bytearray", "memoryview", "list", "dict", "error"])
def test_scrub_refuses_anything_but_a_str_or_bytes(token, text):
    with pytest.raises(TypeError) as refused:
        token.scrub(text)
    assert VALUE not in str(refused.value)


def test_scrub_judges_the_text_before_it_looks_the_value_up(token, monkeypatch):
    looked_up = []

    class Watched(dict):
        def __getitem__(self, key):
            looked_up.append(key)
            return VALUE
    monkeypatch.setattr(access_token, "_VALUES", Watched())
    with pytest.raises(TypeError):
        token.scrub(None)
    assert looked_up == []
    assert token.scrub("x") == "x" and looked_up == [token]


# ── Where the value is kept ──────────────────────────────────────────────────

def _kept(value) -> int:
    """How many tokens of this value the module keeps now."""
    gc.collect()
    return list(access_token._VALUES.values()).count(value)


def test_the_value_is_forgotten_with_the_object():
    value = "ya29.kept-while-the-object-lives"
    token = AccessToken(value)
    assert _kept(value) == 1
    del token
    assert _kept(value) == 0
