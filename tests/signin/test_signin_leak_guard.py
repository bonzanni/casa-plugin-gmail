"""The leak guard: a test fails when a token its Google issued reaches a text.

`LeakGuard` remembers values and looks for them: in what a test hands to
`check`, in every log record that reaches the root logger while the
`leak_guard` fixture is in use, and in the output pytest captured for the
test. The stand-in for Google's account side registers every refresh and
access token it issues; a test registers its own literals.

The class is tested directly. The fixture and the report hook are tested as
a plugin's suite meets them: in a pytest run of its own.
"""
import logging
import weakref

import pytest

from casa_google_signin import AccessToken
from casa_google_signin.testing import FakeGoogleAccounts, LeakGuard

pytest_plugins = ["pytester"]

SECRET = "ya29.issued-in-this-test"
OP = "operator@example.com"


@pytest.fixture
def guard():
    made = LeakGuard()
    made.remember(SECRET)
    return made


def found(guard, *things) -> str:
    """What the guard says when it refuses `things`."""
    with pytest.raises(AssertionError) as refused:
        guard.check(*things)
    assert SECRET not in str(refused.value)
    return str(refused.value)


# ── Texts ────────────────────────────────────────────────────────────────────

def test_a_remembered_value_in_a_str_or_in_bytes_is_found(guard):
    assert "a str" in found(guard, f"Authorization: Bearer {SECRET}")
    assert "bytes" in found(guard, b"> Bearer " + SECRET.encode() + b"\r\n\xff")
    assert "a bytearray" in found(guard, bytearray(SECRET.encode()))


def test_a_text_without_it_passes(guard):
    guard.check("nothing here", b"nor here", "", b"", None, 5, 2.5, True)
    guard.check(f"Bearer {AccessToken.PLACEHOLDER}", SECRET[:-1], SECRET.upper())
    guard.check(str(AccessToken(SECRET)), repr(AccessToken(SECRET)), AccessToken(SECRET),
                [AccessToken(SECRET)])
    guard.check()


def test_a_guard_that_remembers_nothing_finds_nothing():
    LeakGuard().check(SECRET, ValueError(SECRET), {"token": SECRET})


def test_every_remembered_value_is_looked_for(guard):
    guard.remember("1//refresh-token")
    guard.remember(b"at-in-bytes")
    found(guard, "refresh_token=1//refresh-token&x=1")
    found(guard, "at-in-bytes")
    found(guard, b"at-in-bytes")
    found(guard, SECRET)


def test_remembering_takes_text_only_and_an_empty_value_is_nothing_to_look_for(guard):
    for value in (None, 5, ["x"], AccessToken(SECRET)):
        with pytest.raises(TypeError):
            guard.remember(value)
    quiet = LeakGuard()
    quiet.remember("")
    quiet.remember(b"")
    quiet.check("any text at all", b"any bytes")


def test_the_refusal_names_which_thing_and_never_the_value(guard):
    said = found(guard, "clean", f"x{SECRET}x", ValueError(SECRET))
    assert "thing 2" in said and "thing 3" in said and "thing 1" not in said
    assert "ValueError" in said and SECRET not in said


# ── Containers and other objects ─────────────────────────────────────────────

def test_it_is_found_inside_containers(guard):
    assert "['error']['detail'][1]" in found(guard, {"error": {"detail": ["x", SECRET]}})
    found(guard, ["a", ("b", {SECRET})])
    found(guard, {SECRET: 1})
    found(guard, frozenset({("x", SECRET)}))
    guard.check({"error": {"detail": ["x", "y"]}}, [(), {}, set()])


def test_a_container_that_holds_itself_ends(guard):
    loop = ["clean"]
    loop.append(loop)
    guard.check(loop)
    loop.append({"again": loop, "token": SECRET})
    found(guard, loop)


def test_any_other_object_is_read_through_its_repr(guard):
    class Request:
        def __init__(self, bearer):
            self.bearer = bearer

        def __repr__(self):
            return f"<Request Bearer {self.bearer}>"
    assert "repr" in found(guard, Request(SECRET))
    guard.check(Request("another"))

    class Unprintable:
        def __repr__(self):
            raise RuntimeError("no repr")
    guard.check(Unprintable())                       # nothing to read, nothing found


# ── Exceptions ───────────────────────────────────────────────────────────────

def test_it_is_found_in_what_an_exception_says(guard):
    assert "str()" in found(guard, ValueError(f"refused: {SECRET}"))

    class Quiet(Exception):
        def __str__(self):
            return "quiet"

        def __repr__(self):
            return f"Quiet({SECRET})"
    assert "repr()" in found(guard, Quiet())

    class Silent(Exception):
        def __str__(self):
            return "silent"
        __repr__ = __str__
    assert "args" in found(guard, Silent("x", {"token": SECRET}))
    guard.check(ValueError("refused"), Silent("x", {"token": "y"}))


def test_it_is_found_in_an_exceptions_public_attributes(guard):
    class Refused(Exception):
        def __init__(self, text, **fields):
            super().__init__(text)
            vars(self).update(fields)
    assert ".detail" in found(guard, Refused("x", detail=f"Bearer {SECRET}"))
    assert ".choices" in found(guard, Refused("x", choices=["ALLOW_ONCE", f"DENY {SECRET}"]))
    assert ".arguments" in found(guard, Refused("x", arguments={"q": SECRET}))
    assert ".body" in found(guard, Refused("x", body=SECRET.encode()))
    guard.check(Refused("x", detail="d", choices=["a"], _private=SECRET))


def test_an_attribute_that_is_another_object_is_read_when_the_test_hands_it_over(guard):
    """Of an exception's public attributes the texts and the containers are
    read. Another object (the request an HTTP error carries) is not; handed
    to `check` itself, it is read through its `repr`."""
    class Request:
        def __repr__(self):
            return f"<Request Bearer {SECRET}>"

    class Refused(Exception):
        def __init__(self, text, request):
            super().__init__(text)
            self.request = request
    refused = Refused("refused", Request())
    guard.check(refused)
    assert "repr" in found(guard, refused.request)
    assert ".request" in found(guard, Refused("refused", [Request()]))


def test_an_attribute_named_exceptions_is_read_on_anything_but_a_group(guard):
    """A group's `exceptions` are its members, which are read as members.
    On any other exception the name is an attribute like the next one: a
    client library's error that collects what failed carries them there."""
    class Refused(Exception):
        def __init__(self, text, exceptions):
            super().__init__(text)
            self.exceptions = exceptions
    assert ".exceptions[1]" in found(guard, Refused("x", ["clean", f"Bearer {SECRET}"]))
    assert ".exceptions['last']" in found(guard, Refused("x", {"last": SECRET}))
    said = found(guard, Refused("x", (ConnectionError(f"Bearer {SECRET}"),)))
    assert ".exceptions[0]: ConnectionError" in said
    guard.check(Refused("x", ["clean"]), Refused("x", (ConnectionError("clean"),)))

    group = ExceptionGroup("unhandled", [ConnectionError(f"Bearer {SECRET}")])
    assert ".exceptions" not in found(guard, group)          # read once, as its members
    guard.check(ExceptionGroup("clean", [ValueError("clean")]))


@pytest.mark.parametrize("make", [lambda value: [value], lambda value: (value, "x"),
                                  lambda value: {"detail": value}, lambda value: {value}],
                         ids=["list", "tuple", "dict", "set"])
def test_a_container_made_for_the_asking_is_not_taken_for_one_seen_before(guard, make):
    """A property that builds its answer hands over a temporary. Let go of
    while the check still runs, it leaves its place, and its `id`, to the
    next one made, which would then pass for a container already read."""
    class Refused(Exception):
        @property
        def first(self):
            return make("clean")

        @property
        def second(self):
            return make("clean")

        @property
        def third(self):
            return make(SECRET)
    assert ".third" in found(guard, Refused("refused"))


def test_what_a_check_has_read_is_kept_until_the_check_returns(guard):
    """Not only its `id`, which is the object's for as long as it lives:
    while a check runs, every container it has read is still there."""
    class Made(list):
        """A list a weak reference can watch."""

    made, still_there = [], []

    def fresh(*members):
        answer = Made(members)
        made.append(weakref.ref(answer))
        return answer

    class Refused(Exception):
        @property
        def first(self):
            return fresh("clean")

        @property
        def second(self):
            return fresh("clean")

        @property
        def third(self):
            still_there.append([watched() is not None for watched in made])
            return fresh(SECRET)
    assert ".third" in found(guard, Refused("refused"))
    assert still_there == [[True, True]]


def test_it_is_found_in_an_exceptions_notes(guard):
    error = ValueError("x")
    error.add_note(f"sent with {SECRET}")
    found(guard, error)


def test_it_is_found_in_a_cause_two_levels_down(guard):
    try:
        try:
            try:
                raise ConnectionError(f"GET with Bearer {SECRET} failed")
            except ConnectionError as below:
                raise OSError("the transport failed") from below
        except OSError as middle:
            raise RuntimeError("the call failed") from middle
    except RuntimeError as error:
        said = found(guard, error)
    assert "ConnectionError" in said and "cause" in said


def test_it_is_found_in_a_context_unless_the_context_is_suppressed(guard):
    def failing(suppress):
        try:
            try:
                raise ConnectionError(f"GET with Bearer {SECRET} failed")
            except ConnectionError:
                if suppress:
                    raise RuntimeError("the call failed") from None
                raise RuntimeError("the call failed")
        except RuntimeError as error:
            return error
    assert "context" in found(guard, failing(False))
    silent = failing(True)
    assert silent.__context__ is not None
    guard.check(silent)                 # as a rendered traceback: it prints no such context


def test_it_is_found_in_a_member_of_a_group(guard):
    group = ExceptionGroup("unhandled errors in a TaskGroup", [
        ValueError("clean"),
        ExceptionGroup("inner", [KeyError("clean"), ConnectionError(f"Bearer {SECRET}")])])
    said = found(guard, group)
    assert "ConnectionError" in said and "member" in said
    guard.check(ExceptionGroup("clean", [ValueError("clean")]))


def test_contexts_that_form_a_cycle_end(guard):
    first, second = ValueError("first"), KeyError("second")
    first.__context__, second.__context__ = second, first
    guard.check(first)
    third = OSError(f"Bearer {SECRET}")
    second.__cause__ = third
    third.__context__ = first
    assert "OSError" in found(guard, first)


def test_the_source_lines_of_a_traceback_are_not_what_it_says(guard):
    """A traceback quotes the lines of the test that raised, with the
    literals in them. Those are the test's own text, not a text made of the
    value: only what each exception says is read."""
    try:
        raise ValueError("refused")       # ya29.issued-in-this-test
    except ValueError as error:
        import traceback
        assert SECRET in "".join(traceback.format_exception(error))
        guard.check(error)


# ── The stand-in for Google registers what it issues ─────────────────────────

def test_the_world_has_one_guard_and_its_google_registers_every_token(signin_world):
    world = signin_world
    assert isinstance(world.leak_guard, LeakGuard)
    world.leak_guard.check("rt-A", "rt-coded")                    # not issued yet
    world.active("rt-A")
    with pytest.raises(AssertionError):
        world.leak_guard.check("refresh_token=rt-A")
    signin = world.signin()
    token = signin.access_token()                                 # by a refresh
    with pytest.raises(AssertionError):
        world.leak_guard.check(f"Bearer {token.reveal()}")
    world.leak_guard.check(f"Bearer {token}", token)

    world.google.code("code-1", "rt-coded", OP, world.config.scopes)
    answer = world.auth.exchange_code("code-1", "https://example.com/cb")   # by an exchange
    with pytest.raises(AssertionError):
        world.leak_guard.check("rt-coded")
    with pytest.raises(AssertionError):
        world.leak_guard.check({"said": answer["access_token"]})


def test_a_second_stand_in_given_the_guard_registers_with_it(signin_world, monkeypatch):
    """A test that builds its own stand-in (two sessions with fresh server
    modules) gives it the world's guard: one guard per test knows them all."""
    world = signin_world
    other = FakeGoogleAccounts(leak_guard=world.leak_guard)
    other.issue("rt-of-the-second", OP, client="client-example", scopes=world.config.scopes)
    with pytest.raises(AssertionError):
        world.leak_guard.check("rt-of-the-second")
    access = other._refresh(b"refresh_token=rt-of-the-second&client_id=client-example").data
    with pytest.raises(AssertionError):
        world.leak_guard.check(access)


def test_a_stand_in_built_alone_has_a_guard_of_its_own():
    alone = FakeGoogleAccounts()
    alone.issue("rt-alone", OP, client="c", scopes=())
    assert isinstance(alone.leak_guard, LeakGuard)
    with pytest.raises(AssertionError):
        alone.leak_guard.check("rt-alone")


def test_the_fixture_and_the_world_share_the_tests_guard(signin_world, leak_guard):
    assert signin_world.leak_guard is leak_guard
    assert signin_world.google.leak_guard is leak_guard


def test_the_library_suite_runs_under_the_guard(request):
    """Autouse here; a plugin opts in the same way, in its conftest."""
    assert "leak_guard" in request.fixturenames
    guard = request.getfixturevalue("leak_guard")
    assert any(getattr(handler, "guard", None) is guard for handler in logging.getLogger().handlers)


# ── The fixture and the report hook, in a suite of their own ─────────────────

CONFTEST = """
import pytest
from casa_google_signin.testing.fixtures import *  # noqa: F401,F403
"""


@pytest.fixture
def suite(pytester):
    """`suite(source)`: runs the tests in `source` as a plugin's suite that
    took the fixtures, and returns pytest's result."""
    def run(source: str, conftest: str = CONFTEST):
        pytester.makeconftest(conftest)
        pytester.makepyfile(test_inner="import logging\nimport sys\nimport pytest\n"
                                       "SECRET = 'ya29.issued-in-the-inner-test'\n" + source)
        return pytester.runpytest("-p", "no:cacheprovider")
    return run


def test_a_record_holding_a_remembered_value_fails_the_test_at_teardown(suite):
    result = suite("""
def test_the_message(leak_guard):
    leak_guard.remember(SECRET)
    logging.getLogger("plugin.transfer").warning("sent with " + SECRET)

def test_an_argument(leak_guard):
    leak_guard.remember(SECRET)
    logging.getLogger("plugin").error("sent with %s to %s", SECRET, "example.com")

def test_an_argument_that_is_an_object(leak_guard):
    leak_guard.remember(SECRET)
    logging.getLogger("plugin").warning("failed: %s", ValueError("Bearer " + SECRET))

def test_an_extra_field(leak_guard):
    leak_guard.remember(SECRET)
    logging.getLogger("plugin").warning("sent", extra={"request": {"authorization": SECRET}})

def test_the_exception(leak_guard):
    leak_guard.remember(SECRET)
    try:
        raise ConnectionError("Bearer " + SECRET)
    except ConnectionError:
        logging.getLogger("plugin").exception("the transfer failed")

def test_the_cause_of_the_exception(leak_guard):
    leak_guard.remember(SECRET)
    try:
        try:
            raise ConnectionError("Bearer " + SECRET)
        except ConnectionError as below:
            raise OSError("failed") from below
    except OSError:
        logging.getLogger("plugin").exception("the transfer failed")

def test_the_root_logger(leak_guard):
    leak_guard.remember(SECRET)
    logging.warning(SECRET)

def test_a_record_the_code_went_on_after(leak_guard):
    leak_guard.remember(SECRET)
    logging.getLogger("plugin").warning(SECRET)      # nothing is raised where it is logged
    assert True
""")
    result.assert_outcomes(passed=8, errors=8)
    out = result.stdout.str()
    assert "a log record of plugin.transfer" in out
    assert out.count("the leak guard found") >= 8


def test_records_without_a_remembered_value_pass(suite):
    result = suite("""
from casa_google_signin import AccessToken

def test_clean_records(leak_guard):
    leak_guard.remember(SECRET)
    token = AccessToken(SECRET)
    log = logging.getLogger("plugin")
    log.warning("sent with %s", token)
    log.warning("sent with " + AccessToken.PLACEHOLDER, extra={"token": token})
    try:
        raise ConnectionError("refused")
    except ConnectionError:
        log.exception("the transfer failed")

def test_a_value_remembered_after_the_record(leak_guard):
    logging.getLogger("plugin").warning(SECRET)      # checked as it is emitted
    leak_guard.remember(SECRET)

def test_a_record_below_the_loggers_level_is_never_emitted(leak_guard):
    leak_guard.remember(SECRET)
    logging.getLogger("plugin").debug(SECRET)
""")
    result.assert_outcomes(passed=3)


def test_a_logger_that_does_not_reach_the_root_is_not_seen(suite):
    """A stated gap: the guard's handler is on the root logger. (With no
    handler of its own such a logger writes to stderr, which is read.)"""
    result = suite("""
@pytest.fixture
def apart():
    logger = logging.getLogger("apart")
    logger.propagate = False
    yield logger
    logger.propagate = True
    logger.handlers.clear()

def test_with_a_handler_of_its_own(leak_guard, apart):
    leak_guard.remember(SECRET)
    apart.addHandler(logging.NullHandler())
    apart.warning(SECRET)

def test_with_no_handler(leak_guard, apart):
    leak_guard.remember(SECRET)
    apart.warning(SECRET)
""")
    result.assert_outcomes(passed=1, failed=1)
    assert "the captured stderr of the call" in result.stdout.str()


def test_the_handler_is_there_for_the_test_and_gone_after(suite):
    result = suite("""
made = []

def watching():
    return [h.guard for h in logging.getLogger().handlers if type(h).__name__ == "_Records"]

def test_with(leak_guard):
    made.append(leak_guard)
    assert watching().count(leak_guard) == 1

def test_after():
    assert made and made[0] not in watching()
""")
    result.assert_outcomes(passed=2)


def test_printed_output_holding_a_remembered_value_fails_the_test(suite):
    result = suite("""
def test_stdout(leak_guard):
    leak_guard.remember(SECRET)
    print("Bearer", SECRET)

def test_stderr(leak_guard):
    leak_guard.remember(SECRET)
    print("Bearer " + SECRET, file=sys.stderr)

@pytest.fixture
def printing_late(leak_guard):
    leak_guard.remember(SECRET)
    yield
    print("left with " + SECRET)

def test_in_a_teardown(printing_late):
    pass

@pytest.fixture
def printing_early(leak_guard):
    leak_guard.remember(SECRET)
    print("set up with " + SECRET)

def test_in_a_setup(printing_early):
    pass

def test_clean(leak_guard):
    leak_guard.remember(SECRET)
    print("Bearer <Google access token>")
    print("nothing", file=sys.stderr)
""")
    # In the call: the test fails. In a fixture: it errors, at that phase.
    result.assert_outcomes(passed=2, failed=2, errors=2)
    out = result.stdout.str()
    assert "the leak guard found" in out
    for where in ("the captured stdout of the call", "the captured stderr of the call",
                  "the captured stdout of the teardown", "the captured stdout of the setup"):
        assert where in out, where


def test_a_failing_test_that_also_printed_the_value_says_both(suite):
    result = suite("""
def test_fails_and_prints(leak_guard):
    leak_guard.remember(SECRET)
    print(SECRET)
    assert 1 == 2
""")
    result.assert_outcomes(failed=1)
    out = result.stdout.str()
    assert "assert 1 == 2" in out and "the leak guard found" in out


# A test marked xfail. pytest counts no failure for a report that says the
# failure was expected, and it takes an error at the teardown of such a test
# for the expected failure too: either way the run would end with status 0.

_LEAKS_UNDER_XFAIL = {
    "fails-and-prints": ("""
@pytest.mark.xfail
def test_it(leak_guard):
    leak_guard.remember(SECRET)
    print("Bearer", SECRET)
    assert 1 == 2
""", dict(failed=1), "the captured stdout of the call"),
    "fails-and-logs": ("""
@pytest.mark.xfail
def test_it(leak_guard):
    leak_guard.remember(SECRET)
    logging.getLogger("plugin.transfer").warning("sent with " + SECRET)
    assert 1 == 2
""", dict(xfailed=1, errors=1), "a log record of plugin.transfer"),
    "passes-and-prints": ("""
@pytest.mark.xfail
def test_it(leak_guard):
    leak_guard.remember(SECRET)
    print("Bearer", SECRET, file=sys.stderr)
""", dict(failed=1), "the captured stderr of the call"),
    "passes-and-logs": ("""
@pytest.mark.xfail
def test_it(leak_guard):
    leak_guard.remember(SECRET)
    logging.getLogger("plugin.transfer").warning("sent with " + SECRET)
""", dict(xpassed=1, errors=1), "a log record of plugin.transfer"),
    "strict-passes-and-prints": ("""
@pytest.mark.xfail(strict=True)
def test_it(leak_guard):
    leak_guard.remember(SECRET)
    print("Bearer", SECRET)
""", dict(failed=1), "the captured stdout of the call"),
    "strict-passes-and-logs": ("""
@pytest.mark.xfail(strict=True)
def test_it(leak_guard):
    leak_guard.remember(SECRET)
    logging.getLogger("plugin.transfer").warning("sent with " + SECRET)
""", dict(failed=1, errors=1), "a log record of plugin.transfer"),
    "says-xfail-itself-after-printing": ("""
def test_it(leak_guard):
    leak_guard.remember(SECRET)
    print("Bearer", SECRET)
    pytest.xfail("known")
""", dict(failed=1), "the captured stdout of the call"),
    "says-xfail-itself-after-logging": ("""
def test_it(leak_guard):
    leak_guard.remember(SECRET)
    logging.getLogger("plugin.transfer").warning("sent with " + SECRET)
    pytest.xfail("known")
""", dict(xfailed=1, errors=1), "a log record of plugin.transfer"),
    "fails-and-a-fixture-prints-at-teardown": ("""
@pytest.fixture
def printing_late(leak_guard):
    leak_guard.remember(SECRET)
    yield
    print("left with " + SECRET)

@pytest.mark.xfail
def test_it(printing_late):
    assert 1 == 2
""", dict(xfailed=1, errors=1), "the captured stdout of the teardown"),
}


@pytest.mark.parametrize("source, outcomes, where", list(_LEAKS_UNDER_XFAIL.values()),
                         ids=list(_LEAKS_UNDER_XFAIL))
def test_a_leak_in_a_test_marked_xfail_fails_the_run(suite, source, outcomes, where):
    """An expected failure does not excuse a leak: printed or logged, it is
    reported as a failure pytest counts, and the run ends with a status
    that is not 0."""
    result = suite(source)
    result.assert_outcomes(**outcomes)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    out = result.stdout.str()
    assert "the leak guard found" in out and where in out


_CLEAN = {
    "xfail": ("""
@pytest.mark.xfail
def test_it(leak_guard):
    leak_guard.remember(SECRET)
    print("Bearer <Google access token>")
    logging.getLogger("plugin").warning("sent")
    assert 1 == 2
""", dict(xfailed=1), pytest.ExitCode.OK),
    "xfail-never-run": ("""
@pytest.mark.xfail(run=False)
def test_it(leak_guard):
    leak_guard.remember(SECRET)
    print(SECRET)
""", dict(xfailed=1), pytest.ExitCode.OK),
    "xfail-said-by-the-test": ("""
def test_it(leak_guard):
    leak_guard.remember(SECRET)
    pytest.xfail("known")
""", dict(xfailed=1), pytest.ExitCode.OK),
    "xpass": ("""
@pytest.mark.xfail
def test_it(leak_guard):
    leak_guard.remember(SECRET)
    print("Bearer <Google access token>")
    logging.getLogger("plugin").warning("sent")
""", dict(xpassed=1), pytest.ExitCode.OK),
    "xpass-strict": ("""
@pytest.mark.xfail(strict=True)
def test_it(leak_guard):
    leak_guard.remember(SECRET)
    print("Bearer <Google access token>")
""", dict(failed=1), pytest.ExitCode.TESTS_FAILED),
    "skip": ("""
@pytest.mark.skip(reason="not here")
def test_marked(leak_guard):
    leak_guard.remember(SECRET)
    print(SECRET)

def test_it(leak_guard):
    leak_guard.remember(SECRET)
    print("Bearer <Google access token>")
    pytest.skip("not here")
""", dict(skipped=2), pytest.ExitCode.OK),
}


@pytest.mark.parametrize("source, outcomes, status", list(_CLEAN.values()), ids=list(_CLEAN))
def test_a_clean_xfail_xpass_or_skip_keeps_its_outcome(suite, source, outcomes, status):
    """Without a leak the guard changes nothing: an expected failure is one,
    an unexpected pass is one (a failure when strict, as pytest has it), a
    skip is a skip."""
    result = suite(source)
    result.assert_outcomes(**outcomes)
    assert result.ret == status
    assert "the leak guard found" not in result.stdout.str()


def test_output_the_test_read_itself_is_not_seen_unless_it_is_checked(suite):
    """A stated gap: pytest reports no section for what `capsys` took. The
    test passes what it read to `check`."""
    result = suite("""
def test_read_and_dropped(leak_guard, capsys):
    leak_guard.remember(SECRET)
    print(SECRET)
    capsys.readouterr()

def test_read_and_checked(leak_guard, capsys):
    leak_guard.remember(SECRET)
    print(SECRET)
    leak_guard.check(capsys.readouterr().out)
""")
    result.assert_outcomes(passed=1, failed=1)


def test_an_exception_the_test_caught_is_not_seen_unless_it_is_checked(suite):
    result = suite("""
def test_caught_and_dropped(leak_guard):
    leak_guard.remember(SECRET)
    with pytest.raises(ValueError):
        raise ValueError(SECRET)

def test_caught_and_checked(leak_guard):
    leak_guard.remember(SECRET)
    with pytest.raises(ValueError) as caught:
        raise ValueError(SECRET)
    leak_guard.check(caught.value)
""")
    result.assert_outcomes(passed=1, failed=1)


def test_without_the_fixture_nothing_is_watched(suite):
    """A plugin opts in. Until it does, the world's guard only remembers,
    for a test that calls `check` itself."""
    result = suite("""
from casa_google_signin.testing.example import EXAMPLE_CONFIG

@pytest.fixture
def world(make_signin_world):
    return make_signin_world(EXAMPLE_CONFIG)

def test_not_watched(world):
    world.active("rt-A")
    print("stored rt-A")
    logging.getLogger("plugin").warning("stored rt-A")
    with pytest.raises(AssertionError):
        world.leak_guard.check("stored rt-A")
""")
    result.assert_outcomes(passed=1)


def test_a_plugin_opts_in_with_one_autouse_fixture(suite):
    result = suite("""
from casa_google_signin.testing.example import EXAMPLE_CONFIG

@pytest.fixture
def world(make_signin_world):
    return make_signin_world(EXAMPLE_CONFIG)

def test_a_token_the_worlds_google_issued_is_printed(world):
    world.active("rt-A")
    print("stored rt-A")

def test_a_token_the_worlds_google_issued_is_logged(world):
    world.active("rt-A")
    logging.getLogger("plugin").warning("stored %s", world.raw("active")["refresh_token"])

def test_nothing_of_it_is_printed(world):
    world.active("rt-A")
    print("stored a sign-in")
""", conftest=CONFTEST + """
@pytest.fixture(autouse=True)
def no_leaks(leak_guard):
    yield
""")
    result.assert_outcomes(passed=2, failed=1, errors=1)


def test_the_hook_taken_by_two_conftests_reports_once(pytester):
    """A plugin's root conftest and the library's own tests beside it both
    take the fixtures."""
    pytester.makeconftest(CONFTEST)
    inner = pytester.mkdir("signin")
    (inner / "conftest.py").write_text(CONFTEST)
    (inner / "test_deeper.py").write_text("""
def test_prints(leak_guard):
    leak_guard.remember("ya29.deeper")
    print("ya29.deeper")
""")
    result = pytester.runpytest("-p", "no:cacheprovider")
    result.assert_outcomes(failed=1)
    assert result.stdout.str().count("the leak guard found") == 1
