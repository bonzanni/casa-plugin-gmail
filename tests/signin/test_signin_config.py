"""The configuration a plugin builds: its shape checks, what is derived from
it, and the texts it gets when it names none."""
import dataclasses
import string
from contextlib import nullcontext

import pytest

from casa_google_signin import config as config_module
from casa_google_signin import records
from casa_google_signin.config import EraseConfig, McpConfig, PluginConfig, Texts, ToolNames
from casa_google_signin.testing.example import EXAMPLE_CONFIG, EXAMPLE_MCP, EXAMPLE_TOOLS


def _config(**changes):
    return dataclasses.replace(EXAMPLE_CONFIG, **{"texts": None, **changes})


def test_the_texts_default_to_the_library_wording_for_the_product():
    config = _config()
    assert config.texts == Texts.defaults("Example", EXAMPLE_TOOLS, "EXAMPLE", "Example Items")
    assert "setup_example" in config.texts.mcp_permissions


def test_a_plugin_may_replace_one_text():
    texts = dataclasses.replace(EXAMPLE_CONFIG.texts, mcp_quota="Example is busy.")
    assert _config(texts=texts).texts.mcp_quota == "Example is busy."


@pytest.mark.parametrize("changes", [
    {"scopes": ()},
    {"scopes": ("openid", "openid")},
    {"scopes": ["openid"]},
    {"env_prefix": "example"},
    {"env_prefix": "1EXAMPLE"},
    {"env_prefix": ""},
    {"env_prefix": "EXAMPLE\n"},
    {"env_prefix": None},
    {"slug": ""},
    {"slug": "Example"},
    {"slug": "ex ample"},
    {"slug": "ex_ample"},
    {"slug": "example\n"},
    {"slug": 5},
    {"identity": None},
    {"identity": "userinfo"},
    {"erase": None},
    {"erase": {"extra_keep": frozenset()}},
    {"product": ""},
    {"product": 3},
    {"scopes": ("openid", "")},
    {"texts": {"mcp_quota": "x"}},
    {"tools": "setup_example"},
    {"mcp": "https://mcp.example.com/mcp/v1"},
], ids=lambda c: next(iter(c)) + "=" + repr(next(iter(c.values()))))
def test_a_misshapen_configuration_is_refused(changes):
    with pytest.raises((TypeError, ValueError)):
        _config(**changes)


@pytest.mark.parametrize("value", ["", " ", None])
def test_a_text_a_plugin_replaces_must_still_say_something(value):
    with pytest.raises((TypeError, ValueError)):
        dataclasses.replace(EXAMPLE_CONFIG.texts, mcp_quota=value)


@pytest.mark.parametrize("changes", [
    {"url": ""},
    {"server_name": ""},
    {"maybe_done_tools": {"create_item"}},
    {"maybe_done_tools": frozenset({""})},
    {"check_suffix": ""},
    {"unconfirmed_text": " "},
], ids=lambda c: next(iter(c)))
def test_a_misshapen_mcp_configuration_is_refused(changes):
    with pytest.raises((TypeError, ValueError)):
        dataclasses.replace(EXAMPLE_MCP, **changes)


def test_the_two_options_of_the_mcp_client_default_to_what_it_always_did():
    """A plugin that names neither gets a write nobody answered reported as
    unavailable, and both confirm modes."""
    assert EXAMPLE_MCP.unanswered_write_is_unconfirmed is False
    assert EXAMPLE_MCP.confirm_modes == frozenset({"once", "always"})


@pytest.mark.parametrize("modes", [(), ("once",), ("always",), ("once", "always")],
                         ids=["none", "once", "always", "both"])
def test_a_plugin_allows_any_of_the_two_confirm_modes_or_neither(modes):
    config = dataclasses.replace(EXAMPLE_MCP, confirm_modes=frozenset(modes),
                                 unanswered_write_is_unconfirmed=True)
    assert config.confirm_modes == frozenset(modes)
    assert config.unanswered_write_is_unconfirmed is True


@pytest.mark.parametrize("changes", [
    {"unanswered_write_is_unconfirmed": 1},
    {"unanswered_write_is_unconfirmed": "yes"},
    {"unanswered_write_is_unconfirmed": None},
    {"confirm_modes": {"once"}},                        # a set, not a frozenset
    {"confirm_modes": ("once", "always")},
    {"confirm_modes": None},
    {"confirm_modes": "once"},
    {"confirm_modes": frozenset({"none"})},             # always allowed, never listed
    {"confirm_modes": frozenset({"once", "sometimes"})},
    {"confirm_modes": frozenset({1})},
], ids=["flag-int", "flag-text", "flag-none", "modes-set", "modes-tuple", "modes-none",
        "modes-text", "modes-none-mode", "modes-unknown-mode", "modes-not-text"])
def test_a_misshapen_option_of_the_mcp_client_is_refused(changes):
    with pytest.raises((TypeError, ValueError)):
        dataclasses.replace(EXAMPLE_MCP, **changes)


def test_missing_scopes_lists_what_the_grant_lacks_in_configured_order():
    scopes = EXAMPLE_CONFIG.scopes
    assert EXAMPLE_CONFIG.missing_scopes(scopes) == []
    assert EXAMPLE_CONFIG.missing_scopes(tuple(reversed(scopes))) == []
    assert EXAMPLE_CONFIG.missing_scopes(scopes[:1]) == list(scopes[1:])
    # A grant that recorded no scopes lacks all of them.
    assert EXAMPLE_CONFIG.missing_scopes(()) == list(scopes)


def test_a_brace_in_a_name_does_not_break_a_text():
    """Texts are filled twice: names when they are built, details such as
    Google's error when they are used. A name with a brace survives both."""
    config = _config(product="Ex{ample}")
    assert config.texts.mcp_dead.format(detail="x").startswith("The Ex{ample} sign-in")
    assert config.texts.mcp_permissions.startswith("Ex{ample} needs a permission")


def _placeholders(texts):
    """The names each text leaves to fill when it is used."""
    return {f.name: {n for _, n, _, _ in string.Formatter().parse(getattr(texts, f.name))
                     if n is not None}
            for f in dataclasses.fields(Texts)}


def _rendered(texts, placeholders):
    """Each text as the caller reads it: a text with placeholders is filled,
    every other text is given as it stands."""
    return {field: getattr(texts, field).format(**{n: "X" for n in names})
            if names else getattr(texts, field)
            for field, names in placeholders.items()}


def test_every_text_reads_a_braced_name_as_written():
    """Whether a text is formatted again when it is used or not, a name with
    braces reaches the reader exactly as the plugin wrote it: the product,
    Google's server, the prefix of the environment variables and each tool a
    text names."""
    names = {"PRODUCT": "Ex{ample}", "SERVER": "It{ems}", "ENVPREFIX": "EX{AMPLE}",
             "SETUP_TOOL": "set{up}", "COLLECT_TOOL": "col{lect}", "ERASE_TOOL": "er{ase}"}

    def texts(product, server, env_prefix, setup, collect, erase):
        tools = dataclasses.replace(EXAMPLE_TOOLS, setup=setup, collect=collect, erase=erase)
        return Texts.defaults(product, tools, env_prefix, server)
    plain_texts = texts(*names)
    placeholders = _placeholders(plain_texts)
    plain = _rendered(plain_texts, placeholders)
    braced = _rendered(texts(*names.values()), placeholders)
    for marker in names:
        assert any(marker in text for text in plain.values()), marker
    for field, text in plain.items():
        for marker, name in names.items():
            text = text.replace(marker, name)
        assert braced[field] == text, field


def test_the_configuration_is_frozen():
    for value in (EXAMPLE_CONFIG, EXAMPLE_MCP, EXAMPLE_TOOLS, EXAMPLE_CONFIG.texts,
                  EXAMPLE_CONFIG.erase):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(value, dataclasses.fields(value)[0].name, None)


def test_tool_names_are_plain_names():
    with pytest.raises(ValueError):
        dataclasses.replace(EXAMPLE_TOOLS, setup="")
    assert isinstance(EXAMPLE_TOOLS, ToolNames) and isinstance(EXAMPLE_MCP, McpConfig)
    assert isinstance(EXAMPLE_CONFIG, PluginConfig)


# ── What is derived from the configuration ───────────────────────────────────

def test_the_mint_kind_the_environment_names_and_the_log_prefix_are_derived():
    config = _config(product="Example Notes", slug="example-notes", env_prefix="EXAMPLE_NOTES")
    assert config.mint_kind == "example-notes-oauth"
    assert config.client_id_env == "EXAMPLE_NOTES_CLIENT_ID"
    assert config.client_secret_env == "EXAMPLE_NOTES_CLIENT_SECRET"
    assert config.user_email_env == "EXAMPLE_NOTES_USER_EMAIL"
    assert config.log_prefix == "Example Notes plugin"


def test_the_example_configuration():
    assert EXAMPLE_CONFIG.slug == "example" and EXAMPLE_CONFIG.mint_kind == "example-oauth"
    assert EXAMPLE_CONFIG.client_id_env == "EXAMPLE_CLIENT_ID"
    assert EXAMPLE_CONFIG.log_prefix == "Example plugin"
    assert callable(EXAMPLE_CONFIG.identity)
    assert EXAMPLE_CONFIG.erase == EraseConfig()


def test_the_mint_kind_is_the_kind_a_link_of_this_plugin_is_read_by():
    owner = records.Owner("a@example.com", "client-example")
    meta = records.link_meta_payload(EXAMPLE_CONFIG.slug, 0, owner)
    assert meta["kind"] == EXAMPLE_CONFIG.mint_kind
    assert records.parse_link_meta(meta, EXAMPLE_CONFIG.slug) == (0, owner)


def test_the_page_where_google_lists_an_accounts_apps():
    assert config_module.PERMISSIONS_PAGE == "https://myaccount.google.com/permissions"


# ── What a plugin adds to the erase ──────────────────────────────────────────

def test_an_erase_keeps_nothing_extra_and_has_no_hooks_unless_the_plugin_says_so():
    erase = EraseConfig()
    assert erase.extra_keep == frozenset()
    assert erase.outer_context is None and erase.walk_context is None
    assert erase.outer_busy_text == "" and erase.report_note == ""


def test_a_plugin_may_keep_its_own_locks_and_wrap_the_erase():
    erase = EraseConfig(
        extra_keep=frozenset({"example.lock"}),
        outer_context=lambda data_dir: nullcontext(True),
        outer_busy_text="an example is being saved right now",
        walk_context=lambda data_dir: nullcontext(),
        report_note="Saved examples are kept elsewhere.")
    assert _config(erase=erase).erase is erase


@pytest.mark.parametrize("changes", [
    {"extra_keep": {"example.lock"}},
    {"extra_keep": ["example.lock"]},
    {"extra_keep": frozenset({""})},
    {"extra_keep": frozenset({5})},
    {"extra_keep": frozenset({"sub/example.lock"})},
    {"extra_keep": frozenset({".."})},
    {"extra_keep": frozenset({"."})},
    {"outer_context": "no_send_running"},
    {"outer_context": lambda data_dir: nullcontext(True)},          # with no reason to give
    {"outer_context": lambda data_dir: nullcontext(True), "outer_busy_text": " "},
    {"outer_busy_text": None},
    {"walk_context": "log_lock"},
    {"report_note": None},
], ids=lambda c: "+".join(c) + "=" + repr(next(iter(c.values())))[:30])
def test_a_misshapen_erase_configuration_is_refused(changes):
    with pytest.raises((TypeError, ValueError)):
        EraseConfig(**changes)


@pytest.mark.parametrize("name", ["oauth_token.json", "oauth_token.staged.json",
                                  "pending_notices.json"])
def test_a_plugin_cannot_make_a_full_erase_keep_a_sign_in_file(name):
    """A full erase that reports complete has deleted the sign-in. A plugin's
    own keep list is for its locks, never for a file of the sign-in."""
    with pytest.raises(ValueError):
        EraseConfig(extra_keep=frozenset({"example.lock", name}))
