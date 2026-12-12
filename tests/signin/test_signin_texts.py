"""Every sentence the library gives the agent or the user, rendered for the
example configuration and compared with `golden/texts.json`.

A wording change updates the golden file in the same change, so the new
sentence is read where it is reviewed. Names (product, tool, environment
variable, Google's server) are filled when the texts are built; the only
placeholders left are the ones filled at the moment a text is used, listed in
RUNTIME below.
"""
import dataclasses
import json
import string
from pathlib import Path

from casa_google_signin.config import Texts
from casa_google_signin.testing.example import EXAMPLE_CONFIG

GOLDEN = Path(__file__).with_name("golden") / "texts.json"

# The placeholders each text keeps for the moment it is used.
RUNTIME = {
    "mcp_dead": {"detail"},
    "mcp_client": {"detail"},
    "mcp_refresh_later": {"detail"},
    "mcp_no_answer": {"detail"},
    "mcp_unavailable": {"status"},
    "mcp_tool_refused": {"tool", "status", "detail"},
    "other_session_address": {"address", "configured"},
    "missing_scopes_drop": {"names"},
    "terminal_drop": {"detail"},
    "wrong_account": {"account", "configured"},
    "stage_changed": {"detail"},
    "activation_failed": {"detail"},
    "connected": {"account"},
    "callback_unusable": {"detail"},
    "not_granted": {"error"},
    "exchange_terminal": {"detail"},
    "exchange_config": {"detail"},
    "exchange_retry": {"detail"},
    "require_kept": {"account"},
    "setup_already_connected": {"account"},
    "setup_not_in_service": {"account", "detail"},
    "setup_retryable": {"account", "detail"},
    "setup_configuration": {"account", "detail"},
    "setup_callback_closed": {"detail"},
    "setup_dead": {"detail"},
    "setup_dead_no_link": {"detail"},
    "setup_permissions": {"names"},
    "setup_permissions_no_link": {"names"},
    "setup_scope_refused": {"detail", "named"},
    "setup_scope_refused_no_link": {"detail", "named"},
    "setup_link_not_handed_over": {"code"},
    "erase_uninspectable": {"detail"},
    "erase_outer_busy": {"reason"},
    "erase_incomplete": {"items"},
    "erase_data_incomplete": {"items"},
}

# Every sentence that rejects one sign-in attempt. An earlier sign-in may
# still be working, so none of them asks for a new one: each says why this
# attempt was not connected and points at the setup tool, which knows.
REJECTIONS = ("missing_scopes_drop", "terminal_drop", "dropped", "wrong_account", "no_account",
              "no_mint_time", "result_lost", "exchange_terminal")
CHECK = "Run setup_example to check the connection: it says whether another sign-in is needed."


def _placeholders(text):
    return {name for _, name, _, _ in string.Formatter().parse(text) if name is not None}


def test_every_text_matches_the_golden_file():
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert dataclasses.asdict(EXAMPLE_CONFIG.texts) == golden


def test_no_text_is_empty_or_keeps_an_unfilled_name():
    for field in dataclasses.fields(Texts):
        text = getattr(EXAMPLE_CONFIG.texts, field.name)
        assert text.strip(), field.name
        assert _placeholders(text) == RUNTIME.get(field.name, set()), field.name
        filled = text.format(**{name: "X" for name in RUNTIME.get(field.name, ())})
        assert "{" not in filled and "}" not in filled, field.name


def test_a_rejected_attempt_points_at_setup_and_never_asks_for_a_new_sign_in():
    for name in REJECTIONS:
        text = getattr(EXAMPLE_CONFIG.texts, name)
        assert text.endswith(" " + CHECK), name
        for phrase in ("authorize again", "start authorization again", "start again",
                       "sign in with the configured account"):
            assert phrase not in text, (name, phrase)


def test_the_other_session_texts_name_what_differs():
    texts = EXAMPLE_CONFIG.texts
    by_address = texts.other_session_address.format(address="b@example.com",
                                                    configured="a@example.com")
    assert "b@example.com" in by_address and "a@example.com" in by_address
    assert "EXAMPLE_USER_EMAIL" in by_address and "EXAMPLE_CLIENT_ID" not in by_address
    assert "EXAMPLE_CLIENT_ID" in texts.other_session_client
    assert "EXAMPLE_USER_EMAIL" not in texts.other_session_client


def test_the_texts_name_the_plugins_own_tools():
    texts = EXAMPLE_CONFIG.texts
    assert "erase_example" in texts.read_fault
    assert "example_auth_collect" in texts.require_waiting
    assert "example_auth_collect" in texts.require_not_connected
    assert "setup_example" in texts.empty_pass


def test_no_erase_text_says_the_access_at_google_was_withdrawn():
    """No erase asks Google to end the access: the report says so, and where
    the user can do it."""
    texts = EXAMPLE_CONFIG.texts
    assert "was not withdrawn" in texts.erase_done
    assert "https://myaccount.google.com/permissions" in texts.erase_done
    assert "https://myaccount.google.com/permissions" in texts.erase_incomplete
    assert "permissions" not in texts.erase_data_incomplete


def test_the_text_of_a_refused_scope_reads_with_and_without_named_permissions():
    text = EXAMPLE_CONFIG.texts.setup_scope_refused
    assert "renew access (example). The link" in text.format(detail="invalid_scope", named=" (example)")
    assert "renew access. The link" in text.format(detail="invalid_scope", named="")
