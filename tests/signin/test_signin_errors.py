"""The exception types, and the lines between them that callers act on.

Every `except RefreshTerminal` means "this sign-in is dead" and removes it;
every `except ExchangeTerminal` means "this authorization code is dead" and
acks it. A configuration refusal must never be caught by either, so the
configuration errors are siblings of the terminal ones, never subclasses.
"""
import pytest

from casa_google_signin import errors

READ_FAULT = "An Example sign-in file could not be read just now, so this step stopped."


@pytest.mark.parametrize("config_error, terminal", [
    (errors.RefreshConfigError, errors.RefreshTerminal),
    (errors.RefreshScopeError, errors.RefreshTerminal),
    (errors.ExchangeConfigError, errors.ExchangeTerminal),
])
def test_a_configuration_refusal_is_never_a_dead_grant(config_error, terminal):
    assert not issubclass(config_error, terminal)
    with pytest.raises(config_error):
        try:
            raise config_error("invalid_client")
        except terminal:                 # pragma: no cover - the point of the test
            pytest.fail("a configuration refusal was caught as a dead grant")


def test_a_scope_refusal_is_a_configuration_refusal():
    assert issubclass(errors.RefreshScopeError, errors.RefreshConfigError)


def test_retryable_errors_are_neither_terminal_nor_configuration():
    for retryable in (errors.RefreshRetryable, errors.ExchangeRetryable):
        for other in (errors.RefreshTerminal, errors.RefreshConfigError,
                      errors.ExchangeTerminal, errors.ExchangeConfigError):
            assert not issubclass(retryable, other)


def test_an_unreadable_sign_in_is_an_os_error_that_says_the_configured_text():
    """Not "no sign-in": a caller that treats OSError as a fault stops, and
    what the agent reads is the plugin's sentence, whatever caused it."""
    exc = errors.SignInUnreadable(READ_FAULT)
    assert isinstance(exc, OSError)
    assert str(exc) == READ_FAULT


def test_not_connected_carries_its_reason():
    exc = errors.NotConnected("Run setup_example to connect Example.")
    assert isinstance(exc, ValueError)
    assert str(exc) == "Run setup_example to connect Example."


def test_callback_errors():
    assert issubclass(errors.MalformedCallback, ValueError)
    assert issubclass(errors.CallbackUnavailable, RuntimeError)
    assert issubclass(errors.StagedFlowMismatch, RuntimeError)


def test_a_confirmation_request_keeps_what_google_asked_and_says_the_given_text():
    exc = errors.ConfirmationRequired("create_event", {"summary": "x"}, ("once", "always"),
                                      "Google asked for a confirmation; nothing was done.")
    assert (exc.tool, exc.arguments, exc.choices) == ("create_event", {"summary": "x"},
                                                       ["once", "always"])
    assert str(exc) == "Google asked for a confirmation; nothing was done."


def test_a_sign_in_needed_error_carries_its_hint():
    exc = errors.GoogleSignInNeeded("Run setup_example to sign in again.")
    assert exc.hint == str(exc) == "Run setup_example to sign in again."


@pytest.mark.parametrize("name", ["ConfirmationRequired", "GoogleSignInNeeded",
                                  "GoogleQuotaExceeded", "GoogleUnavailable",
                                  "GoogleWriteUnconfirmed", "GoogleToolError"])
def test_every_google_mcp_error_is_a_value_error(name):
    """The plugins' tool wrappers pass a ValueError's text to the agent."""
    assert issubclass(getattr(errors, name), ValueError)
