# tests/test_docs.py
"""Pins on the setup and troubleshooting prose.

The README is the only artifact a reader follows before the plugin can run at
all, so two classes of error in it are as breaking as a code bug: prescribing a
console option the reader cannot select, and quoting a diagnostic string the
code no longer emits. Both shipped. These tests are drift guards, not style
checks: the diagnostics are compared against the source that emits them. The
sign-in sentences are the shared sign-in library's, made with this plugin's
configuration (`signin_config.CONFIG.texts`).
"""
import ast
import dataclasses
import re
from pathlib import Path

import pytest

from signin_config import CONFIG

T = CONFIG.texts
# The three settings the server reads once, when it starts.
_SETTINGS = [CONFIG.client_id_env, CONFIG.client_secret_env, CONFIG.user_email_env]

_ROOT = Path(__file__).parent.parent


def _read(*parts):
    return (_ROOT.joinpath(*parts)).read_text()


README = "README.md"

_CASA_SECTION = "### 3. Configure the casa deployment"
# The one step (3.5) whose preferred redirect-URI discovery route calls the
# setup tool; `setup_gmail` itself also appears in step 3.4, so it cannot
# serve as the step marker.
_DISCOVERY_ROUTE = "**Preferred:** ask the agent to connect Gmail"


def _casa_steps():
    """The top-level numbered items of "3. Configure the casa deployment",
    indexed from 1 the way the README's own "Step 3.N" pointers count them."""
    section = _read(README).split(_CASA_SECTION)[1].split("\n####")[0]
    # Each item runs to the next top-level number, so its indented sub-bullets
    # count as part of it.
    return [part.strip() for part in re.split(r"^\d+\. ", section, flags=re.M)[1:]]


def _step_number(marker):
    hits = [i for i, step in enumerate(_casa_steps(), 1) if marker in step]
    assert len(hits) == 1, f"{marker!r} identifies {len(hits)} steps, need exactly 1"
    return hits[0]


# ── The OAuth client type a personal account can actually create ───────

def test_readme_does_not_prescribe_an_internal_only_client():
    """"Internal" is selectable only inside a Workspace organization. Requiring
    it blocks a personal-account reader before authorization is even reached."""
    text = _read(README)
    assert "An Internal OAuth 2.0 client" not in text
    assert "set the User Type to **Internal**" not in text


def test_readme_explains_both_consent_screen_user_types():
    text = _read(README)
    assert "**External**" in text
    assert "Test users" in text
    # ...without ever contradicting the Web-application requirement.
    assert "must still be **Web application**" in text


# ── The redirect URI must be discoverable, not guessed ─────────────────

def test_readme_gives_a_concrete_way_to_obtain_the_redirect_uri():
    """The old text said to read `/data/callbacks/<plugin-name>/ready.json`
    while warning that a scoped install has a different effective name — i.e.
    it asked the reader to guess the very path it told them not to guess."""
    text = _read(README)
    assert "/data/callbacks/<plugin-name>/ready.json" not in text
    assert "grep -o '\"redirect_uri\":[^,}]*' /data/callbacks/*/ready.json" in text
    assert "the tool returns a `redirect_uri` field" in text


# ── Every quoted diagnostic must be a string the code emits ────────────

def test_readme_no_longer_quotes_the_obsolete_token_diagnostic():
    assert "stored token invalid or expired" not in _read(README)


def test_every_quoted_message_is_one_the_plugin_says():
    """Each sentence the README quotes whole is the sentence the plugin says,
    so rewording one without touching the docs fails here."""
    readme = _read(README)
    quoted = [T.require_busy, T.dropped, T.read_fault, T.old_sign_in, T.no_mint_time, T.busy,
              T.confirmation, T.stage_retry, T.other_session_client,
              T.other_session_address.format(address="b@example.com",
                                             configured="operator@example.com"),
              T.wrong_account.format(account="jo@example.org", configured="operator@example.com"),
              T.not_granted.format(error="access_denied"),
              T.setup_link_not_handed_over.format(code="…"),
              T.erase_data_done.split(" Google lists")[0],
              "Run setup_gmail to check the connection: it says whether another sign-in is needed."]
    for sentence in quoted:
        assert sentence in readme, f"{sentence!r} missing from README"
    # The full erase's report is quoted in two parts: what it did, then what
    # it left at Google.
    done, at_google = T.erase_done.split(". ", 1)
    assert f'"{done}."' in readme and f'"{at_google}"' in readme


def test_every_quoted_fragment_is_part_of_what_the_plugin_says():
    """A message quoted in part (its start, or with `…` where a detail goes)
    is still a message the plugin has."""
    readme = _read(README)
    fragments = [
        (T.require_not_connected, "Gmail is not authenticated. Run setup_gmail"),
        (T.require_waiting, "Gmail is not connected yet: a completed Gmail authorization "
                            "is waiting to be confirmed"),
        (T.require_kept, "is kept, but Google did not confirm it just now."),
        (T.empty_pass, "No authorization result was waiting"),
    ]
    for text, fragment in fragments:
        assert fragment in text, f"{fragment!r} is not what the plugin says"
        assert fragment in readme, f"{fragment!r} missing from README"
    # The lines the sign-in library writes to the server log.
    logged = _read("server", "casa_google_signin", "auth.py")
    for line in ("the stored sign-in is no longer valid (", "); it was removed.",
                 "the OAuth client configuration was rejected (",
                 "could not refresh right now (", "the stored sign-in is kept."):
        assert line in logged, f"{line!r} is not logged"
        assert line in readme, f"{line!r} missing from README"
    assert CONFIG.log_prefix == "Gmail plugin" and "`Gmail plugin: " in readme


# ── A step cannot depend on configuration a later step performs ────────

def test_the_env_vars_are_configured_before_the_tool_that_needs_them():
    """The redirect URI is discovered by calling `setup_gmail`, and the
    server exits in `read_env()` unless all three variables are set. A reader
    following the numbered steps in order must have set them first."""
    env_step = _step_number("GMAIL_CLIENT_SECRET")
    discovery_step = _step_number(_DISCOVERY_ROUTE)
    assert env_step < discovery_step, (
        "the tool-based redirect-URI discovery route cannot run before the "
        "step that sets the environment it needs"
    )


def test_the_env_vars_the_readme_names_are_the_ones_the_server_demands():
    """The claim above is only load-bearing if these are really the variables
    whose absence exits the process (test_busy_startup.py starts the server
    without each of them)."""
    assert _SETTINGS == ["GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_USER_EMAIL"]
    step = _casa_steps()[_step_number("GMAIL_CLIENT_SECRET") - 1]
    for name in _SETTINGS:
        assert f"`{name}`" in step, f"{name} is required but the step omits it"


def test_the_host_side_route_is_the_one_that_needs_no_running_server():
    step = _casa_steps()[_step_number(_DISCOVERY_ROUTE) - 1]
    assert "without a running server" in step


def test_the_readme_says_casa_holds_setup_until_the_variables_resolve():
    """Casa withholds a plugin whose required variables are unresolved and holds
    its setup run until they resolve, so approving consent first loses nothing.
    An expired consent DM reads as declined, so the README must not tell the
    reader to sit on it."""
    step = _casa_steps()[_step_number("callback-consent DM") - 1]
    assert "in whichever order" in step
    assert "dispatches it **once**" not in step
    assert "no automatic retry" not in _read(README)
    env_step = _casa_steps()[_step_number("GMAIL_CLIENT_SECRET") - 1]
    assert "Casa withholds the plugin" in env_step


def test_redirect_uri_registration_follows_consent_because_casa_forces_it():
    """Consent cannot simply be moved to the very end. Casa publishes a
    plugin's `ready.json`/`.index` only for a ROUTED callback, and an unacked
    callback is never routed (callback_reconcile.py: an "unacked" plugin's
    published pair is retired as an orphan) — so before consent the redirect
    URI does not exist to be read, by either documented route. Registration
    therefore has to come after consent, and the README must say why rather
    than leave a reader to "fix" the order back into a dead end."""
    consent_step = _step_number("callback-consent DM")
    register_step = _step_number("Authorized redirect URIs")
    assert consent_step < register_step
    step = _casa_steps()[register_step - 1]
    assert "only once its callback is *routed*" in step
    assert "the value does not exist to be read" in step


def test_the_consent_step_warns_that_approval_is_what_dispatches_setup():
    """The reader has to know WHY the order matters, or they will reorder it."""
    step = _casa_steps()[_step_number("callback-consent DM") - 1]
    assert "releases the setup run" in step
    # ...and that the link it produces must not be opened before 3.5.
    assert "finish Step 3.5 before opening it" in step


def test_the_missing_link_advice_bounds_the_wait_and_names_an_unhealthy_server():
    """"If no link arrives" gave no wait bound — leaving the reader to guess how
    long "automatic" takes — and omitted the very failure the old step order
    encouraged: a server that exited at startup for want of its env vars."""
    text = _read(README)
    assert "within about two minutes" in text
    assert "MCP server is not running or not healthy" in text
    assert "Step 3.3" in text          # points at the env step by number


def test_every_step_3_pointer_names_the_step_it_means():
    """A renumbering that leaves a stale `Step 3.N` behind is the same class of
    bug as the ordering it fixes — it sends the reader to the wrong place."""
    text = _read(README)
    for marker, pointer in [
        ("`public_url`", "`public_url` (Step 3.{n})"),
        ("assigned role", "assigned role (Step 3.{n})"),
        ("callback-consent DM", "Consent DM not approved (Step 3.{n})"),
        ("Authorized redirect URIs", "re-check Step 3.{n} above"),
        ("Authorized redirect URIs", "discovery command in Step 3.{n}"),
    ]:
        expected = pointer.format(n=_step_number(marker))
        assert expected in text, f"stale cross-reference: expected {expected!r}"

    numbered = len(_casa_steps())
    for ref in re.findall(r"Step 3\.(\d+)", text):
        assert 1 <= int(ref) <= numbered, f"Step 3.{ref} does not exist"


# ── External + Testing expires the connection weekly ───────────────────

def test_readme_documents_the_testing_status_refresh_token_expiry():
    """An earlier README told personal-account readers to use External and leave
    the app unpublished. Google expires refresh tokens issued by an External app in
    Testing after 7 days, so that advice breaks the connection weekly."""
    text = _read(README)
    assert "7 days" in text
    assert "publishing status" in text
    assert "In production" in text
    # ...and no longer claims the unpublished Testing path is equivalent.
    assert "which works the same here" not in text
    assert "while the app stays unpublished" not in text


def test_readme_is_honest_about_what_production_entails():
    """These scopes are sensitive/restricted, so "just publish it" must not
    read as a formality — nor as though verification were mandatory."""
    text = _read(README)
    assert "restricted" in text and "sensitive" in text
    assert "Google hasn't verified this app" in text
    assert "security assessment" in text
    assert "does **not** require passing Google verification first" in text


# ── The skill must relay an empty result honestly ──────────────────────

def test_skill_tells_the_agent_an_empty_collect_is_not_a_success():
    text = _read("skills", "gmail", "SKILL.md")
    assert "Nothing waiting" in text
    assert "never\n  report `status: \"ok\"` on its own as confirmation" in text


# ── v0.5.1: casa auto-runs the declared setup tool after consent ───────────

def test_docs_name_the_setup_tool_the_manifest_declares():
    """Casa dispatches whatever `casa.setupTool` names, and nothing else. Docs
    naming a different tool would describe a flow that never happens; a name the
    server does not define would fail the episode at the agent."""
    import json
    name = json.loads(_read(".claude-plugin", "plugin.json"))["casa"]["setupTool"]
    assert f"`{name}`" in _read(README), f"README never names {name}"
    assert f"`{name}`" in _read("skills", "gmail", "SKILL.md"), \
        f"SKILL.md never names {name}"
    assert f"def {name}(" in _read("server", "server.py"), \
        "the manifest declares a setup tool the server does not define"


def test_readme_documents_the_automatic_setup_dispatch():
    """The v0.5.0 walkthrough ended with the operator asking the agent to connect
    Gmail — the manual step the consent gate was supposed to replace."""
    text = _read(README)
    assert "dispatches `setup_gmail` automatically" in text
    assert "without being asked" in text
    assert "ask the agent to connect Gmail and it will call `setup_gmail`" in text


def test_skill_tells_the_agent_already_connected_is_not_a_new_authorization():
    text = _read("skills", "gmail", "SKILL.md")
    assert "casa may dispatch `setup_gmail`" in text
    assert "do not report it as a new authorization" in text


def test_skill_says_a_permissions_update_is_not_a_broken_connection():
    """`permissions_update_needed` is a real link, and the stored sign-in is
    kept: the agent must not report the connection as lost."""
    text = " ".join(_read("skills", "gmail", "SKILL.md").split())
    assert "`permissions_update_needed`" in text
    assert "`missing_permissions`" in text
    item = text.split("`status` of `permissions_update_needed`")[1].split("`status` of")[0]
    assert "the stored sign-in is kept" in item
    assert "Do not call the connection broken or revoked" in item


# ── Google refuses OAuth in an embedded (in-app) browser ──────────────────
#
# Confirmed by a controlled bisect on the operator's phone: same device, same
# Google account, same URL. Tapping the link in the chat client fails with
# Google's "Something went wrong" after sign-in; long-pressing the SAME link
# and opening it in Chrome reaches the consent screen and completes. The only
# variable that changed is the browser context. Casa's callback endpoint
# received zero requests from the failing attempts, so nothing is redirected
# back and the flow stops silently — which is why the instruction has to be in
# the skill: it is the only thing standing between the operator and a dead end.

def test_the_skill_tells_the_agent_to_send_the_operator_to_a_real_browser():
    """The hands-free flow delivers the link on the one surface where tapping
    it cannot work, so this is the highest-value line in the file."""
    text = _read("skills", "gmail", "SKILL.md")
    assert "open it in a real browser" in text
    assert "Google refuses OAuth sign-in" in text


def test_the_skill_says_casa_posts_the_link_and_the_receipt_is_the_only_claim():
    """The agent no longer composes the link message — casa
    posts it (with the browser note as its caption) and replaces the result
    with a receipt. So the old "put the warning before the link" placement
    rule has nothing to place; what must hold instead is that the agent never
    writes the link, claims delivery only on the receipt, and still repeats the
    browser warning."""
    text = " ".join(_read("skills", "gmail", "SKILL.md").split())
    assert "You never hold the link and you never send it." in text
    assert "casa, which posts it in the user's chat itself" in text
    assert "`casa_delivery` with `status` equal to `delivered`" in text
    assert "means the link is unconfirmed" in text
    assert "When `auth_url` is `null`, `setup_gmail` made no link" in text
    assert "do not write out a Google URL" in text
    assert "even though casa's message carries the same note" in text


def test_the_skill_names_the_signature_and_the_remedy():
    """"Something went wrong" AFTER sign-in is the tell; retrying the tap is
    not the remedy, and neither is a fresh link."""
    text = _read("skills", "gmail", "SKILL.md")
    assert "Something went wrong" in text
    assert "after signing in" in text
    assert "reopen the *same* link" in text


def test_the_readme_records_the_embedded_browser_constraint_in_both_places():
    """Once in the walkthrough (where it prevents the failure) and once in
    troubleshooting (where it is looked up after the failure)."""
    text = _read(README)
    walkthrough = text.split("### 4. Run the authorization flow")[1].split("\n## ")[0]
    troubleshooting = text.split("## Troubleshooting")[1]
    claim = "Google refuses to run OAuth sign-in in an embedded browser"
    assert claim in walkthrough, "the walkthrough does not warn about it"
    assert claim in troubleshooting, "troubleshooting does not explain it"
    assert "Something went wrong" in troubleshooting


def test_the_embedded_browser_claim_is_not_overstated():
    """We observed one chat client's in-app browser and never captured Google's
    underlying error code, so the docs must name neither — and must not imply
    the plugin can detect a browser it cannot see."""
    for text in (_read(README), _read("skills", "gmail", "SKILL.md")):
        assert "Telegram" not in text
        for code in ("disallowed_useragent", "invalid_request", "403"):
            assert code not in text, f"names a Google error code we never saw: {code}"
    assert "cannot see which browser" in _read(README)
    assert "cannot detect" in _read(README)


def test_the_skill_no_longer_calls_an_unavailable_setup_a_non_failure():
    """`unavailable` means automatic setup did NOT complete — actionable and
    retryable. And the skill must not attribute a cause: casa dispatches only
    after consent is approved AND a live route check, so "usually the consent
    DM or the plugin's role" is wrong on its face. Relay the returned reason."""
    text = _read("skills", "gmail", "SKILL.md")
    assert "automatic setup did not complete" in text
    assert "neither is a failure" not in text
    assert "usually the consent" not in text
    assert "Do not guess at the cause" in text


# Every status the setup tool answers with. The sign-in library decides them.
_SETUP_STATUSES = {"already_connected", "permissions_update_needed", "reauthorization_needed",
                   "retry_later", "configuration_error", "unavailable", "link_not_handed_over"}


def _statuses_setup_can_return():
    source = _read("server", "casa_google_signin", "service.py")
    return (set(re.findall(r'_no_link\(\s*"(\w+)"', source))
            | set(re.findall(r'_Link\(\s*"(\w+)"', source))
            | set(re.findall(r'"status": "(\w+)"', source)))


def test_the_skill_covers_every_status_the_setup_tool_can_return():
    """Drift guard: a status the setup tool answers with but the skill never
    mentions is a result the agent has no instruction for."""
    assert _statuses_setup_can_return() == _SETUP_STATUSES
    skill = _read("skills", "gmail", "SKILL.md")
    for status in _SETUP_STATUSES:
        assert f"`{status}`" in skill, f"setup returns {status!r} but SKILL.md never mentions it"


def test_no_document_names_a_status_setup_no_longer_returns():
    """`already_pending` went with the rule that one outstanding link blocks
    the next. The README names it once, where it says the answer is gone."""
    assert "already_pending" not in _read("skills", "gmail", "SKILL.md")
    assert "already_pending" not in _read("server", "server.py")
    readme = _read(README)
    assert readme.count("already_pending") == 1
    assert "The `already_pending` answer is gone" in readme


# ── The README must not promise what the code cannot keep ──────────────

def test_the_readme_says_what_re_running_setup_does():
    """The README once promised that re-running `setup_gmail` was "always
    safe". What it does is narrower, and said as such: no link over a sign-in
    that is there, and a fresh link each time one is needed, so two can be
    out at once."""
    text = _read(README)
    assert "Re-running `setup_gmail` is always safe" not in text
    assert "Re-running `setup_gmail` will not leave you with two live sign-ins" in text
    assert "reads the stored sign-in once more" in text
    assert "two link messages can reach the chat" in text
    assert "a sign-in made through an older link never replaces one made through a newer link" in text
    assert "`pending/`" not in text and "force-a-fresh-link" not in text


def test_the_redirect_uri_step_says_a_second_ask_makes_a_fresh_link():
    """Step 3.5's preferred route asks the agent to call `setup_gmail` while
    the link from the consent step may still be in chat. The reader must know
    that this makes another link, that it carries the same redirect_uri, and
    which of the two to open."""
    step = _casa_steps()[_step_number(_DISCOVERY_ROUTE) - 1]
    assert "already_pending" not in step
    assert "Asking again while a link is out makes a fresh one" in step
    assert "carries the same `redirect_uri`" in step
    assert "the newest link is the one to open" in step


def test_no_artifact_still_names_the_removed_direct_minter():
    """0.7.0 removed gmail_auth_start. A dangling mention in the skill, the
    README or the server would send the agent or the reader to a tool casa
    would refuse as undeclared."""
    for parts in (("README.md",), ("skills", "gmail", "SKILL.md"),
                  ("server", "server.py"), ("server", "signin_config.py"),
                  (".claude-plugin", "plugin.json")):
        assert "gmail_auth_start" not in _read(*parts), "/".join(parts)


def test_the_skill_quotes_the_status_the_setup_tool_actually_returns():
    """Same drift guard as the diagnostics above: the status the skill tells the
    agent to recognise must be the one the setup tool answers with."""
    assert "already_connected" in _statuses_setup_can_return()
    assert "`already_connected`" in _read("skills", "gmail", "SKILL.md")


# ── configuration_error recovery must not promise same-session success ────
#
# GMAIL_CLIENT_ID/SECRET are read once into process memory by read_env() and
# cached there; casa's env reload only re-sources plugin-env.conf into casa's
# own process, never the live MCP server subprocess. So re-running
# `setup_gmail` in the same session probes with the stale secret forever. The
# MCP server is per-session, so a new session (lighter than a full restart)
# is what actually picks up the fix.

def _configuration_error_entry():
    return _read(README).split("the OAuth client configuration was rejected")[1] \
                        .split("\n\n**`")[0]


def test_the_configuration_error_recovery_does_not_promise_same_session_fix():
    """The troubleshooting entry for `configuration_error` must not tell the
    reader that re-running `setup_gmail` alone recovers — that only works
    after a new session (or a restart) re-reads the corrected env vars.

    Banning the one phrase that shipped is not enough on its own: any
    rewording of it is the same lie. `_same_session_promises` is what holds
    that line; the literal ban below stays only as a regression pin."""
    entry = _configuration_error_entry()
    assert "brings it straight back into service without a restart" not in entry
    assert "same" in entry and "session" in entry
    assert "new session" in entry
    assert "restart" in entry
    assert _same_session_promises(entry) == []


# ── The relayed payload is documentation too ──────────────────────────────
#
# SKILL.md tells the agent to relay a `configuration_error`'s `instructions`
# VERBATIM ("Relay the `instructions` verbatim (they name what to check)"), so
# that string is operator-facing prose that merely happens to live in code.
# Every guard above reads only docs, and that is precisely how the last fix
# went half-done: the README's same-session promise was corrected while the
# identical promise survived in the server — the one the operator actually
# hears. So these two guards run over the docs AND over the strings the docs
# mandate relaying, and they are written as conditions on a SHAPE of claim
# rather than on any one wording, so a future string making the same promise
# somewhere else is caught wherever it lives.
#
# The relayed strings are the server's own literals and every sentence of the
# sign-in library as this plugin's configuration makes it.

_RELAYED_SOURCES = ["server/server.py", "server/signin_config.py"]


def _sign_in_sentences():
    """(where, sentence) for every sentence the sign-in library says for
    this plugin."""
    return [(f"CONFIG.texts.{field.name}", getattr(T, field.name))
            for field in dataclasses.fields(T)]


def _relayed_strings(rel):
    """Every string literal `rel` can put in front of the operator.

    Docstrings are excluded — they address maintainers. Adjacent literal
    concatenation is folded by the parser into ONE node, so a multi-line
    `instructions` value arrives whole; checking its fragments separately
    would let a qualifier in one line excuse a promise in another. f-string
    placeholders collapse to "…" — their values are runtime detail.
    """
    tree = ast.parse(_read(*rel.split("/")))
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef,
                             ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }
    found = []

    class Collect(ast.NodeVisitor):
        def visit_Constant(self, node):
            if isinstance(node.value, str) and id(node) not in docstrings:
                found.append(node.value)

        def visit_JoinedStr(self, node):    # deliberately does not descend
            found.append("".join(
                part.value if isinstance(part, ast.Constant) else "…"
                for part in node.values))

    Collect().visit(tree)
    return found


def _troubleshooting_entries():
    """The README's troubleshooting entries, one per symptom — checked
    individually, since the file as a whole trivially satisfies any
    vocabulary test."""
    section = _read(README).split("## Troubleshooting")[1].split("\n## ")[0]
    return [e for e in re.split(r"\n\n(?=\*\*)", section) if e.strip()]


def _operator_texts():
    """(where, passage) for everything an operator is told about recovery."""
    texts = [(README, e) for e in _troubleshooting_entries()]
    for rel in _RELAYED_SOURCES:
        texts += [(rel, s) for s in _relayed_strings(rel)]
    return texts + _sign_in_sentences()


# "re-run setup_gmail", "run setup_gmail again", "call setup_gmail" — the
# instruction, however it is phrased. `[^.;:]` keeps a match inside one clause.
_RERUN = re.compile(r"\b(?:re-?run|run|call)\w*\b[^.;:]{0,60}?setup_gmail"
                    r"|setup_gmail\b[^.;:]{0,60}?\bagain", re.I)

# The claim that no session change is needed — the load-bearing falsehood.
_NO_SESSION_CHANGE = re.compile(
    r"without (?:a |any )?(?:full |plugin )?(?:restart|restarting|new session)"
    r"|no (?:restart|new session) (?:is )?(?:needed|required)"
    r"|(?:in|from|within) the same session"
    r"|\bimmediately\b|right away|straight away|\bon its own\b|\balone\b", re.I)

# ...unless the passage is DENYING it, which is what the correct prose does.
_DENIED = re.compile(r"\bnot\b|\bnever\b|\bno matter\b|\bcannot\b|can't|won't"
                     r"|\bkeeps? reporting\b|\bstill\b|\buntil\b", re.I)

# A denial only excuses the claim it actually denies. Exempting a whole
# sentence because a negation appears anywhere in it is how this guard was
# defeated: "Do not start a new authorization, but run setup_gmail again in
# the same session and it will recover Gmail." negates *starting an
# authorization*, not the recovery, and the promise walked straight through.
# So the denial is looked for only over the span a negation can actually
# reach the claim from:
#
#   to the left  — negation scopes rightward, so a "not" standing before the
#                  claim reaches it only from inside the same clause ("do NOT
#                  re-run setup_gmail in the same session"). Punctuation ends
#                  a clause, and so do "but" and "then", which hand the
#                  following clause back to positive polarity ("do not start
#                  one, but run it again…", "…, then run it again"). "and" /
#                  "or" are deliberately NOT breaks: a negation genuinely
#                  distributes over them ("never correct the values and
#                  re-run setup_gmail in the same session").
#   to the right — the outcome carries the polarity and is often stated later
#                  in the passage ("…will keep reporting this", "…does not
#                  restart it"), so everything after the claim counts.
#
# Residual, accepted: a negation planted *after* the claim on an unrelated
# verb ("run setup_gmail again immediately, and do not wait for an
# administrator") still exempts. Telling that apart from a genuine negative
# outcome ("…will not help") needs to know WHICH verb is negated, which no
# regex here can do; dropping the rightward reach instead would fire on the
# `denies-the-outcome` case below, and a guard that fires on correct prose is
# one the next author deletes.
_CLAUSE_BREAK = re.compile(r"[,;:(\n—–]|\bbut\b|\bthen\b", re.I)


def _denies_the_claim(passage, claim_start):
    """Whether `passage` denies the recovery claim starting at `claim_start`,
    as opposed to merely containing a negation somewhere."""
    breaks = [m.end() for m in _CLAUSE_BREAK.finditer(passage[:claim_start])]
    return bool(_DENIED.search(passage[breaks[-1] if breaks else 0:]))


def _promises_same_session(passage):
    """A re-run instruction and a no-session-change claim in one passage, with
    nothing denying the claim."""
    rerun = _RERUN.search(passage)
    claim = _NO_SESSION_CHANGE.search(passage)
    if not (rerun and claim):
        return False
    return not _denies_the_claim(passage, min(rerun.start(), claim.start()))


def _same_session_promises(text):
    """Passages telling the operator to re-run `setup_gmail` while asserting
    that no new session is needed. Markdown emphasis is stripped first, so
    `*same*` cannot hide a claim from the match.

    Sentences are checked one at a time and then in adjacent pairs: putting
    the instruction and the immediate-effect claim in two sentences ("…then
    run setup_gmail again. It comes straight back into service immediately.")
    makes exactly the same promise while neither half carries it alone. The
    pair window stops at two because that is where the corpus stays quiet —
    no legitimate passage in it pairs a re-run instruction with a
    no-session-change claim — and a wider window would start joining
    unrelated advice into a promise nobody made.
    """
    flat = re.sub(r"[`*]", "", text)
    sentences = re.split(r"(?<=[.;])\s+", flat)
    offenders = [s for s in sentences if _promises_same_session(s)]
    split_across = [f"{a} {b}" for a, b in zip(sentences, sentences[1:])
                    if a not in offenders and b not in offenders
                    and _promises_same_session(f"{a} {b}")]
    return offenders + split_across


def test_no_operator_facing_text_promises_recovery_without_a_session_change():
    """The general form of the bug, over docs and relayed strings alike."""
    for where, text in _operator_texts():
        offenders = _same_session_promises(text)
        assert offenders == [], \
            f"{where} promises a same-session recovery: {offenders}"


# ── What the detector itself is pinned against ────────────────────────────
#
# The corpus test above can only ever prove that TODAY's prose is clean; it
# says nothing about whether the detector would still see the promise in
# tomorrow's. These two tables are the detector's own tests, and they are the
# reason it can be changed safely: every wording that has actually got past
# it, or been proposed to, is kept here verbatim.

_MUST_BE_CAUGHT = [
    # The wording that shipped, and that the literal ban in the entry test
    # was written for.
    ("shipped-wording",
     "Check `GMAIL_CLIENT_ID` / `GMAIL_CLIENT_SECRET` in casa's plugin "
     "environment against the Google OAuth client, then run `setup_gmail` "
     "again — it re-checks the stored credential and, if the fix worked, "
     "brings it straight back into service without a restart or a "
     "re-authorization (the credential is tied to the client **ID**, so "
     "rotating only the secret costs nothing)."),
    # A rewording of it that the literal ban cannot see.
    ("reworded",
     "Just re-run `setup_gmail` in the *same* session — it re-checks the "
     "stored credential and, if the fix worked, brings it straight back into "
     "service without a re-authorization (the credential is tied to the "
     "client **ID**, so rotating only the secret costs nothing)."),
    # The same promise relocated into a different runtime string.
    ("relocated",
     "run setup_gmail again in the same session and it will work."),
    # An unrelated negation ("do not WAIT") in the same sentence used to
    # disarm a sentence-wide denial exemption.
    ("unrelated-negation-do-not-wait",
     "Do not wait for an administrator: correct your OAuth client settings, "
     "then run setup_gmail again immediately."),
    # The same trick, and the promise made twice over — "in the same
    # session" AND "it will recover".
    ("unrelated-negation-do-not-start",
     "Do not start a new authorization, but run setup_gmail again in the "
     "same session and it will recover Gmail."),
    # The instruction and the immediate-effect claim split across a
    # full stop, so that neither sentence carries the promise alone.
    ("split-across-sentences",
     "Correct `GMAIL_CLIENT_SECRET` in casa's plugin environment, then run "
     "`setup_gmail` again. It brings the stored credential back into service "
     "immediately."),
]

# The other half of the trade-off. A guard that fires on correct prose gets
# weakened or deleted by the next person to touch it, so these pin that the
# scoping above did not simply become "any negation is ignored".
_MUST_NOT_BE_CAUGHT = [
    # The negation governs the re-run itself.
    ("denies-the-rerun",
     "Do not re-run `setup_gmail` in the *same* session."),
    # The negation is the outcome, stated after the claim.
    ("denies-the-outcome",
     "Re-running `setup_gmail` in the same session, however, will not help."),
    # The shape the corrected README uses: claim, then its refutation, in one
    # sentence, across a colon.
    ("refutes-in-the-same-sentence",
     "Check `GMAIL_CLIENT_ID` / `GMAIL_CLIENT_SECRET` in casa's plugin "
     "environment against the Google OAuth client — but re-running "
     "`setup_gmail` in the *same* session will keep reporting "
     "`configuration_error` no matter how many times you call it: the "
     "running MCP server read those variables once at startup."),
]


@pytest.mark.parametrize("passage", [p for _, p in _MUST_BE_CAUGHT],
                         ids=[i for i, _ in _MUST_BE_CAUGHT])
def test_the_detector_catches_every_wording_that_has_beaten_it(passage):
    """Each of these promises a same-session recovery. Two of them were
    written specifically to slip past this detector, by putting a
    negation that denies something else into the sentence; a third splits the
    promise over two sentences. If one of them stops failing here, the guard
    has a hole of exactly the kind it exists to close."""
    assert _same_session_promises(passage) != [], \
        f"the detector no longer sees the promise in: {passage!r}"


@pytest.mark.parametrize("passage", [p for _, p in _MUST_NOT_BE_CAUGHT],
                         ids=[i for i, _ in _MUST_NOT_BE_CAUGHT])
def test_the_detector_leaves_prose_that_denies_the_promise_alone(passage):
    """None of these promises anything — they deny it. A detector that fires
    on them is one the next author has to disable to say something true."""
    assert _same_session_promises(passage) == [], \
        f"the detector fired on prose that denies the promise: {passage!r}"


def test_advice_to_fix_a_startup_cached_env_var_names_the_session_requirement():
    """The server reads its three settings into process memory once, when it
    starts, and every later check uses that copy. So correcting them in
    casa's plugin environment changes nothing for the running server, and
    any text that tells the operator to fix one AND to re-run `setup_gmail`
    is a dead end unless it also says a new session (or a restart) has to
    come first.

    Stated as a condition on the pair, not on a wording, so it holds for a
    variable or a string that does not exist yet."""
    cached = _SETTINGS

    checked = 0
    for where, text in _operator_texts():
        if not any(name in text for name in cached):
            continue
        if not _RERUN.search(re.sub(r"[`*]", "", text)):
            continue
        checked += 1
        lowered = text.lower()
        assert "new session" in lowered and "restart" in lowered, (
            f"{where} tells the operator to correct a variable this process "
            f"cached at startup and then re-run setup_gmail, without saying a "
            f"new session is needed first: {text!r}"
        )
    assert checked, "the guard matched nothing — it has stopped guarding"


# ── An update must acknowledge the authorization it did not touch ──────
#
# Observed on a real install: the configurator handed back
# "The integration is not live until `setup_gmail` runs", the resident relayed
# it as fact and asked the operator whether to run setup — while Gmail was
# connected and serving. One minute later `search_emails` returned the inbox.
#
# The deadness claim came from generic update guidance, written for a
# webhook-repointing plugin that must re-publish its URL and key. It is not
# a fact about this plugin: the refresh token lives in
# CLAUDE_PLUGIN_DATA, outside the versioned artifact, and this plugin declares
# a callback and no triggers, so an update re-mints no secret that could reach
# the stored grant. Only the store knows, and `setup_gmail` is what asks it.

_SETUP_BLOCK_MARKER = "**When something else asks for Gmail setup"


def _setup_block():
    """The SKILL.md block covering setup the operator did not ask for — casa's
    post-consent dispatch AND a turn that merely reports an update. Extracted
    so the assertions below hold of that passage and not of the file as a
    whole, which trivially satisfies any vocabulary test."""
    text = _read("skills", "gmail", "SKILL.md")
    assert _SETUP_BLOCK_MARKER in text, "SKILL.md has no unprompted-setup block"
    return text.split(_SETUP_BLOCK_MARKER)[1].split("\n## ")[0]


def test_the_skill_description_triggers_on_a_plugin_update_report():
    """The load-bearing half of the fix. Casa runs `skills="all"` — ordinary
    description-gated loading — and the failure above involved no `Skill`
    invocation naming `gmail`: the body was not in
    context on the turn that relayed the false claim, nor even on the turn that
    called `setup_gmail`. A description covering only reading, searching,
    sending and managing email never matches a turn that reports a DEPLOYMENT,
    so guidance in the body below is unreachable without this."""
    description = re.search(r"^description:\s*(.+?)\n(?=\w+:|---)",
                            _read("skills", "gmail", "SKILL.md"),
                            re.S | re.M).group(1).lower()
    assert "updated" in description, \
        "the description never mentions an update, so the body will not load on one"
    assert "reload" in description or "restart" in description
    assert "authorization" in description or "setup" in description


def test_the_skill_tells_the_agent_an_update_cannot_revoke_the_authorization():
    """The invariant, scoped. For a role-assigned install the data directory is
    on casa's persistent volume; for an executor engagement it is scratch. This
    plugin requires a role assignment, so the scoped claim is the true one and
    the unscoped claim would be the same class of overstatement as the bug."""
    block = _setup_block()
    assert "role-assigned install" in block
    assert "never revokes it" in block
    assert "data directory" in block


def test_the_skill_forbids_relaying_someone_elses_verdict_on_the_connection():
    """The observed failure in one assertion. Stated as a class, not as casa's
    sentence: casa may reword that sentence, and
    an instruction pinned to the old wording would stop matching what the agent
    sees."""
    block = _setup_block()
    assert "do not relay" in block.lower()
    assert "is not evidence" in block


def test_the_skill_does_not_ask_the_operator_whether_to_run_setup():
    """What the resident actually did wrong — "Want me to kick that off?" —
    asked about a tool that is argument-free, idempotent and needs no approval.
    The question also can't be answered honestly: nobody knows yet whether
    anything needs doing, which is what the call determines."""
    block = _setup_block()
    flat = re.sub(r"[`*]", "", block)
    offenders = re.findall(
        r"ask (?:the )?(?:user|operator)[^.;]{0,40}whether|want me to",
        flat, re.I)
    # Prohibitions are allowed to quote the shape they forbid; an instruction
    # to perform it is not. Only a match that is not being denied counts.
    offenders = [m for m in offenders
                 if not re.search(r"\bdo not\b|\bdon't\b|\bnever\b|\bwithout\b",
                                  flat[:flat.index(m)].rsplit(".", 1)[-1], re.I)]
    assert offenders == [], \
        f"SKILL.md tells the agent to ask instead of checking: {offenders}"
    assert "no arguments" in block


_README_UPDATE_HEADING = "### Updating an already-connected install"


def test_the_readme_tells_a_working_operator_an_update_changes_nothing():
    """Placed with "Rotating credentials" — both answer "what happens to the
    stored credential when X changes" — and deliberately NOT in
    Troubleshooting: nothing is broken, so an operator with a working install
    never looks there."""
    text = _read(README)
    assert _README_UPDATE_HEADING in text, "the README never covers an update"
    section = text.split(_README_UPDATE_HEADING)[1].split("\n### ")[0].split("\n## ")[0]
    assert "setup_gmail" in section, \
        "the section never names the tool that answers the question"
    assert "no triggers" in section, \
        "the section does not say why no secret an update re-mints can reach the grant"
    assert "already_connected" in section


def test_the_readme_update_section_sits_outside_troubleshooting():
    """Guard on the placement, not the prose: inside `## Troubleshooting` the
    section would join the `_same_session_promises` corpus, where a passage
    pairing "run `setup_gmail`" with a no-session-change word fails a detector
    written for an unrelated falsehood."""
    troubleshooting = _read(README).split("## Troubleshooting")[1]
    assert _README_UPDATE_HEADING not in troubleshooting


# ── v0.13.0: the README lists every tool the server serves ─────────────────

def test_readme_lists_every_served_tool():
    import asyncio
    import server
    served = {t.name for t in asyncio.run(server.mcp.list_tools())}
    tools = _read(README).split("## Tools")[1].split("\n## ")[0]
    missing = [t for t in sorted(served) if f"| `{t}`" not in tools]
    assert not missing, f"README Tools table is missing {missing}"
    assert "all forty-three tools" in tools
    assert "all fourteen" not in tools


# ── v0.17.0: what still goes by the Gmail API is stated, not implied ───────

_REST_SECTION = "### What still uses the Gmail API"
_REST_TOOLS = [
    "download_attachment", "send_attachment_to_chat", "save_attachment",
    "list_attachments", "list_send_as", "bulk_manage", "search_emails",
    "list_filters", "delete_filter", "delete_label",
    "trash_message", "trash_thread", "mark_message_spam", "mark_thread_spam",
    "unmark_message_spam", "unmark_thread_spam",
    "erase_gmail", "erase_gmail_data", "setup_gmail", "gmail_auth_collect",
]


def test_readme_lists_rest_exceptions():
    text = _read(README)
    assert _REST_SECTION in text, "the README has no 'What still uses the Gmail API' section"
    section = text.split(_REST_SECTION)[1].split("\n## ")[0].split("\n### ")[0]
    missing = [t for t in _REST_TOOLS if f"`{t}`" not in section]
    assert not missing, f"the section does not name {missing}"
    assert "from_address" in section


# ── final review A3: the request_id recipe keeps one ID per email ──────────

def test_the_skill_request_id_is_made_once_per_email_and_kept_for_retries():
    """A recipe that hashed recipients, subject and the plain body gave two
    different HTML-only emails (empty body) the same ID, so the second was
    answered already_sent and never went out."""
    text = " ".join(_read("skills", "gmail", "SKILL.md").split())
    assert "keep that exact ID for every retry of that same email" in text
    assert "never derived from its content" in text
    assert "A different email gets a new ID" in text
    for recipe in ("hashlib", "body[:50]", "timestamp_minute"):
        assert recipe not in text


def test_readme_binds_a_link_to_its_address_only_with_both_ends_on_0_18_1():
    text = " ".join(_read(README).split())
    assert "Once every session runs 0.18.1 or later, a link created by 0.18.1" in text
    assert "collected by a session still running 0.18.0" in text


def test_readme_says_one_send_per_request_id_needs_every_session_on_0_18_2():
    """A session still running 0.18.1 takes no request lock, so beside it two
    sessions can still send one request_id twice (#29)."""
    text = " ".join(_read(README).split())
    section = text.split(_README_UPDATE_HEADING)[1].split(" ### ")[0]
    assert ("restart every casa session that uses Gmail, or let it finish: one send "
            "per `request_id` across sessions holds only once every session runs "
            "0.18.2 or later") in section
    assert "does not take the lock the others wait on" in section
    row = text.split("| `send_message` ⚠️ |")[1].split(" | `reply`")[0]
    assert "`request_id` stops a retry from sending twice, in this session or another" in row


def test_readme_says_an_erase_waits_out_an_attachment_save():
    """#31: the README used to say a save in another session could write its
    file after an erase."""
    text = " ".join(_read(README).split())
    assert "can still write its file after an erase" not in text
    uninstalling = text.split("### Uninstalling")[1].split(" ## ")[0]
    assert ("An erase does not run while an email is being sent or an attachment is "
            "being saved or handed over (`download_attachment`, "
            "`send_attachment_to_chat`), in any casa session") in uninstalling
    assert "A session still running a version before 0.18.2" in uninstalling


def test_readme_says_a_refused_permission_is_not_a_working_connection():
    text = " ".join(_read(README).split())
    row = text.split("`permissions_update_needed` (")[1].split("), or `unavailable`")[0]
    assert "Google refused the refresh" in row and "re-consent is needed to renew access" in row
    assert "only the permissions known to be missing" in row
    assert "cannot be used" not in row
    skill = " ".join(_read("skills", "gmail", "SKILL.md").split())
    assert "Google refused the refresh" in skill and "cannot be used" not in skill


def test_skill_says_a_lost_link_is_replaced_by_asking_again():
    skill = " ".join(_read("skills", "gmail", "SKILL.md").split())
    assert "it makes a fresh one whenever one is needed" in skill
    assert "does not cancel an earlier link that has not expired" in skill
    item = skill.split("`status` of `link_not_handed_over`")[1].split("`status` of")[0]
    assert "running `setup_gmail` again makes a fresh one" in item
    assert "how long" not in item


def test_skill_says_what_a_sign_in_left_as_it_is_means():
    """The sentence every tool and setup give for another session's sign-in
    names the setting; the agent relays it instead of asking for a new
    sign-in at once."""
    skill = " ".join(_read("skills", "gmail", "SKILL.md").split())
    assert '"was left as it is"' in skill
    assert "was left as it is" in T.other_session_client
    assert "was left as it is" in T.other_session_address
    item = skill.split("`status` of `reauthorization_needed`")[1].split("`status` of")[0]
    assert "another address or OAuth client" in item


def test_skill_covers_an_empty_missing_permissions_list():
    skill = " ".join(_read("skills", "gmail", "SKILL.md").split())
    item = skill.split("`status` of `permissions_update_needed`")[1].split("`status` of")[0]
    assert "If `missing_permissions` is empty, Google did not say which permission it refused" in item


def test_readme_says_to_restart_every_session_after_changing_the_oauth_client():
    text = " ".join(_read(README).split())
    assert ("restart every casa session that uses Gmail: a session still running with "
            "the old client cannot use the new client's sign-in") in text
    assert ("leaves a sign-in made with the new client as it is: it neither refreshes "
            "nor deletes it") in text


def test_readme_empty_collect_entry_carries_the_erase_condition():
    text = " ".join(_read(README).split())
    entry = text.split("**`No authorization result was waiting …`**")[1].split("**`")[0]
    assert "only if Gmail has not been erased since it was created" in entry
    assert "If the link is gone, run `setup_gmail` to check whether another link is needed." in entry
    assert "already_pending" not in entry and "fresh one" not in entry


# ── 0.19.0: the sign-in comes from the shared library ──────────────────────

def test_readme_names_the_changes_of_0_19_0():
    """Each change of behaviour in 0.19.0 has its sentence under "Updating to
    0.19.0"; tests/test_changed_in_0_19.py holds the test of each."""
    readme = _read(README)
    start = readme.index("#### Updating to 0.19.0")
    section = readme[start:readme.index("#### Earlier updates", start)]
    for phrase in ("does not read the sign-in files an earlier version wrote", "one new sign-in",
                   "The sent log and saved attachments are not sign-in files",
                   "another address or OAuth client", "neither collects, confirms, uses nor deletes",
                   "`reauthorization_needed` with that sentence first",
                   "An erased sign-in stays erased", "is never used again",
                   "waits up to 5 seconds",
                   "no file was deleted, but the current sign-in may already have stopped working here",
                   "no longer lists the files it deleted",
                   "stops serving at its next call", "taken over where it stands",
                   "cannot be read for a moment", "names `erase_gmail`",
                   "goes on serving", "that call fails and the next one is served",
                   "kept for five minutes, then dropped", "dropped at once",
                   "makes a fresh link every time one is needed", "The `already_pending` answer is gone",
                   "Two link messages can reach the chat",
                   "makes no link over a sign-in another session completed meanwhile",
                   "Run setup_gmail to check the connection: it says whether another sign-in is needed.",
                   "with spaces around it works", "in lower case",
                   "Casa 0.397.0 is the minimum",
                   "Sending is unchanged"):
        assert phrase in section, phrase
    assert "**Casa 0.397.0 or later.**" in readme
    assert "Casa 0.395.0 or later" not in readme


# ── 0.19.1: the sign-in is checked again under the sends lock ──────────────

def test_readme_names_the_changes_of_0_19_1():
    """Each change of behaviour in 0.19.1 has its sentence under "Updating to
    0.19.1", and the uninstall section says the same;
    tests/test_erase_meets_work_in_flight.py holds the tests."""
    readme = _read(README)
    start = readme.index("#### Updating to 0.19.1")
    section = readme[start:readme.index("#### Updating to 0.19.0", start)]
    for phrase in ("needs no new sign-in when it replaces 0.19.0",
                   "restart every casa session that uses Gmail, or let it finish",
                   "Nothing is sent, saved or handed over after Erase everything reported complete",
                   "check the sign-in a second time",
                   "An erase does not run while an attachment is being handed over",
                   "that erase keeps the sign-in"):
        assert phrase in section, phrase
    # What an erase answers while such work is running, quoted whole.
    busy = T.erase_outer_busy.format(reason=CONFIG.erase.outer_busy_text)
    assert f'"{busy.split(" Google lists")[0]}"' in section
    text = " ".join(readme.split())
    uninstalling = text.split("### Uninstalling")[1].split(" ## ")[0]
    assert ("is refused as not authenticated: nothing is sent, saved or handed over "
            "after that erase reported complete") in uninstalling
    assert "A session still running a version before 0.19.1" in uninstalling


# ── 0.20.0: release 0.2.0 of the sign-in library ───────────────────────────

def _updating_to_0_20_0():
    readme = _read(README)
    start = readme.index("#### Updating to 0.20.0")
    return readme[start:readme.index("#### Updating to 0.19.1", start)]


def test_readme_names_the_changes_of_0_20_0():
    """Each change of behaviour in 0.20.0 has its sentence under "Updating to
    0.20.0", and every message quoted there is the one the code says;
    tests/test_changed_in_0_20.py holds the test of each change."""
    from casa_google_signin import AccessToken
    section = _updating_to_0_20_0()
    for phrase in ("A send whose answer does not say whether the email went out is `sent_unconfirmed`",
                   "neither is a result nor says the request was not run",
                   "`send_message`, `reply` or `forward`",
                   "a retry with it sends again, so check Sent first",
                   "An answer that says the request was not run is a refusal, as before",
                   "A send is judged by Google's last answer",
                   "a prompt that could not be read decides nothing",
                   "is refreshed and the send is made once",
                   "a request limit and a refusal are reported as what they are, with nothing sent",
                   "a server that is unavailable or does not answer is reported as that",
                   "An answer whose lines end in a bare carriage return is read",
                   "An error message does not quote the access token of the call",
                   "no longer carries the error beneath it",
                   "shows the sign-in's own message only",
                   "A send Google did not answer at all (no answer in time, or a 5xx) is reported as before",
                   "A send with `from_address` goes through the Gmail API and is unchanged",
                   "The sent log, the locks and the erase are unchanged"):
        assert phrase in section, phrase
    # The messages, quoted whole, as the configuration and the library said
    # them in 0.20.0 (the first two changed in 0.21.0).
    for said in ("Google may have sent it, but its answer could not be read; "
                 "check Sent before trying again.",
                 "Nothing confirms whether it went out: check Sent before trying again.",
                 T.mcp_unreadable,
                 T.mcp_tool_refused.format(tool="send_message", status=200, detail="..."),
                 T.mcp_no_answer.format(detail="..."), T.mcp_unavailable.format(status=503)):
        assert f'"{said}"' in section, said
    assert f"`{AccessToken.PLACEHOLDER}`" in section
    # The one sentence of a refresh that names google-auth's error by its type.
    auth = _read("server", "casa_google_signin", "auth.py")
    assert "could not be taken as a " in auth
    assert "refreshed grant ({type(failure).__name__})" in auth
    assert '"could not be taken as a refreshed grant (RefreshError)"' in section


def test_the_update_to_0_20_0_asks_for_no_new_sign_in():
    """The library's on-disk format is the one 0.19.0 wrote: the note says
    so, sends nobody to `setup_gmail`, and leaves 0.19.0 the one update that
    needs a sign-in."""
    readme = _read(README)
    section = _updating_to_0_20_0()
    assert "**No new sign-in is needed when it replaces 0.19.0 or 0.19.1**" in section
    assert "the sign-in files are read as they were written" in section
    assert "An install on an earlier version follows *Updating to 0.19.0* below." in section
    for asked in ("needs one new sign-in", "setup_gmail", "Open the link", "grant access",
                  "re-authoriz", "reauthoriz", "sign in again", "restart every"):
        assert asked not in section, asked
    assert "the update to 0.19.0 is the one exception (below)" in readme


def test_the_newest_update_note_is_for_the_version_the_manifest_states():
    """The plugin's version is stated in the manifest and in the heading of
    the newest note; the note of 0.20.0 names the library release it carried
    (the release carried now: test_the_plugin_carries_release_0_3_0)."""
    import json

    readme = _read(README)
    newest = re.search(r"^#### Updating to (\d+\.\d+\.\d+)$", readme, flags=re.M).group(1)
    manifest = json.loads(_read(".claude-plugin", "plugin.json"))
    assert newest == manifest["version"] == "0.21.3"
    assert "carries release 0.2.0 of the sign-in library" in _updating_to_0_20_0()


# ── 0.21.0: one rule confirms a send; changes Google did not confirm ───────

def _updating_to_0_21_0():
    readme = _read(README)
    start = readme.index("#### Updating to 0.21.0")
    return readme[start:readme.index("#### Updating to 0.20.0", start)]


def _quoted(text):
    """`text` as a quote in prose: each placeholder of a template is the
    ellipsis the README writes for a detail that varies."""
    return re.sub(r"\{[a-z_]*\}", "…", text)


def _the_new_texts():
    import server
    texts = {server.SEND_UNCONFIRMED, server.SEND_UNCONFIRMED_RETRY,
             server.SEND_MAY_HAVE_GONE_OUT, server.PENDING_NOT_LOGGED,
             server.SENT_NOT_LOGGED, server.FILTER_UNCONFIRMED, server.SEND_TOOL_ERROR,
             server.FILTER_LABEL_UNCONFIRMED, CONFIG.mcp.check_suffix,
             CONFIG.mcp.unconfirmed_text}
    return {_quoted(t) for t in texts | set(server._UNCONFIRMED_CHANGES.values())}


def test_the_update_to_0_21_0_says_to_stop_older_sessions_before_a_send():
    """An older session that records a same send drops the pending receipt
    0.21.0 keeps, so the next send under that request_id goes out: the
    update note puts stopping them before the first send."""
    section = " ".join(_updating_to_0_21_0().split())
    assert ("**Before anything is sent on 0.21.0, stop every casa session that runs an "
            "older version**") in section
    assert ("Before the first send, end every casa session that has the plugin loaded, "
            "or restart Casa") in section
    assert "drops the pending receipt" in section
    assert "**No new sign-in is needed when it replaces 0.19.0 or later**" in section


def test_readme_names_the_changes_of_0_21_0():
    """Each change of 0.21.0 has its sentence under "Updating to 0.21.0",
    and the messages quoted there are the ones the code says."""
    import server
    section = " ".join(_updating_to_0_21_0().split())
    for phrase in ("Attachments whose content Gmail sends inside the message are listed",
                   "A send is confirmed only by a message ID in Google's answer",
                   "on the Gmail API path, also only when the answer carries no error beside it",
                   "and on the Gmail API path a redirect",
                   "Every other error of a send stays an error, and nothing is recorded",
                   "On both paths the error now ends",
                   "unless Google refuses its token with a 401",
                   "a second 401 is Google's refusal: after a 401 the token is refreshed once at most",
                   "the library adds \"The request was not run",
                   "a send's error then ends with the sentence on Sent",
                   "(at least 90 days, or until an erase)",
                   "keeps a pending receipt under its `request_id`",
                   "every send under that `request_id` is refused, whatever its recipients or subject",
                   "still answers `already_sent`",
                   "A receipt with an empty `message_id`",
                   "A send with `from_address` is posted once**, by `send_message` and `reply` alike",
                   "A change Google did not confirm says so",
                   "The two sentences the sign-in library adds are worded for any tool"):
        assert phrase in section, phrase
    for said in (server.SEND_UNCONFIRMED, server.SEND_UNCONFIRMED_RETRY,
                 server.SEND_MAY_HAVE_GONE_OUT, server.PENDING_NOT_LOGGED, server.SEND_TOOL_ERROR,
                 server.SENT_NOT_LOGGED, CONFIG.mcp.check_suffix, CONFIG.mcp.unconfirmed_text):
        assert f'"{_quoted(said)}"' in section, said
    assert f'"{server.FILTER_LABEL_MADE.format(name="…").strip()}"' in section
    for tool in sorted(server._UNCONFIRMED_CHANGES) + ["create_filter"]:
        assert f"`{tool}`" in section, tool


def test_troubleshooting_quotes_every_new_text_of_0_21_0():
    import server
    readme = " ".join(_read(README).split())
    trouble = readme.split("## Troubleshooting")[1].split(" ## Tools")[0]
    for said in _the_new_texts():
        assert said in trouble, said
    made = server.FILTER_LABEL_MADE.format(name="…")
    assert f"**`{made}Creating the filter failed: …`**" in trouble
    assert f"**`{made}{server.FILTER_NOT_ASKED}`**" in trouble


def test_the_skill_says_what_a_pending_request_id_does():
    """The agent's guide says what is known about an unconfirmed send and
    names how long its request_id is refused, without predicting more."""
    skill = " ".join(_read("skills", "gmail", "SKILL.md").split())
    assert ("**A send that comes back `sent_unconfirmed`:** Google did not confirm whether "
            "the email went out. Do not send it again; check Sent first (or ask the user to). "
            "It may still arrive: check Sent again after a few minutes, and only if it is "
            "still not there send it with a new request_id. Unless the answer carries a "
            "`note`, further sends under the old request_id are refused while its pending "
            "receipt is in the sent log (at least 90 days, or until an erase), and a send it already "
            "confirmed answers `already_sent`; a send made without a request_id is not "
            "guarded at all") in skill
    assert "from then on" not in skill
    assert "could not be read" not in skill
    assert ("After a send under that `request_id` came back `sent_unconfirmed` without a "
            "`note`, every send under it is refused while its pending receipt is in the sent "
            "log, except that a send it already confirmed still answers `already_sent`.") in skill
    assert "then every send under it is refused." not in skill
    assert ("A call with a `request_id`, recipients (`to`, `cc`, `bcc`) and subject that "
            "Google confirmed sending is answered `already_sent` without sending, while that "
            "confirmation is in the sent log (if the answer carries a `note` that the sent "
            "log could not be written, do not send that email again)") in skill
    assert "not guarded:" not in skill
    assert "and subject already sent is answered" not in skill


def test_send_message_says_when_its_request_id_refuses_a_send():
    """The tool's description scopes the refusal as the guide does, and
    promises already_sent only for a send Google confirmed."""
    import server
    described = " ".join(server.send_message.__doc__.split())
    assert ("calling again with the same request_id and recipients and subject answers "
            "already_sent: true instead of sending it twice, while the sent log holds "
            "Google's confirmation of that send; if the answer carries a note that the sent "
            "log could not be written, do not send that email again. "
            "After a send came back sent_unconfirmed without a note, every send under its "
            "request_id is refused while its pending receipt is in the sent log.") in described
    assert "does not send it twice" not in described
    assert "once Google confirmed it" not in described
    assert "not guarded" not in described


def test_troubleshooting_scopes_the_sentence_on_sent_to_the_send_itself():
    """The sentence on Sent ends the errors that come out of the send itself,
    not a refusal made before anything is sent; and a request limit is no
    reason given to wait and send again."""
    import server
    readme = " ".join(_read(README).split())
    trouble = readme.split("## Troubleshooting")[1].split(" ## Tools")[0]
    entry = trouble.split(f"**`… {server.SEND_TOOL_ERROR}`**")[1].split(" **`")[0]
    assert "Every error that comes out of the send itself ends with this sentence" in entry
    assert "a refusal made before anything is sent" in entry
    assert "does not carry it" in entry
    assert "Otherwise, a request limit included, look in Sent first" in entry
    assert "or wait" not in entry and "a size, a request limit)" not in entry
    t7 = trouble.split(f"**`{server.CONFIG.mcp.check_suffix}`**")[1].split(" **`")[0]
    assert t7.startswith(" (added to the error of a send or a change")


def test_the_texts_of_an_unconfirmed_send_say_it_may_still_arrive():
    """An email may still be going through at Google after a timeout: no text
    tells the agent to send again as soon as Sent is empty."""
    import server
    for said in (server.SEND_UNCONFIRMED, server.SEND_UNCONFIRMED_RETRY,
                 server.SEND_MAY_HAVE_GONE_OUT):
        assert "may still arrive; check Sent again after a few minutes" in said, said
    readme = " ".join(_read(README).split())
    new = readme.split("#### Updating to 0.21.0")[1].split("#### Updating to 0.20.0")[0]
    trouble = readme.split("## Troubleshooting")[1].split(" ## Tools")[0]
    assert "90 days" not in new.replace("at least 90 days", "")
    assert "90 days" not in trouble.replace("at least 90 days", "")


def test_readme_says_what_an_erase_leaves_and_how_long_it_waits():
    text = " ".join(_read(README).split())
    uninstalling = text.split("### Uninstalling")[1].split(" ## ")[0]
    for name in ("`sign_in_epoch`", "`collect.lock`", "`sent_log.lock`", "`sends.lock`"):
        assert name in uninstalling, name
    assert "waits up to 5 seconds for a sign-in step that is running in another session" in uninstalling
    assert "A complete report lists no files" in uninstalling
    assert "Deleted attachments" not in text


# ── 0.21.1: release 0.3.0 of the sign-in library ───────────────────────────

def _updating_to_0_21_1():
    readme = _read(README)
    start = readme.index("#### Updating to 0.21.1")
    return readme[start:readme.index("#### Updating to 0.21.0", start)]


def test_the_plugin_carries_release_0_3_0():
    import casa_google_signin
    assert casa_google_signin.__version__ == "0.3.0"
    assert _read("server", "casa_google_signin", "VERSION").strip() == "0.3.0"
    assert "carries release 0.3.0 of the sign-in library" in _updating_to_0_21_1()


def test_the_update_to_0_21_1_asks_for_no_new_sign_in():
    """Nothing on disk changes in library 0.3.0: the note says so, sends
    nobody to `setup_gmail`, and leaves an install before 0.21.0 to the
    0.21.0 note."""
    section = " ".join(_updating_to_0_21_1().split())
    assert ("**No new sign-in is needed when it replaces 0.19.0 or later, and nothing on "
            "disk changes**") in section
    assert "An install on a version before 0.21.0 also follows *Updating to 0.21.0* below" in section
    for asked in ("needs one new sign-in", "setup_gmail", "Open the link", "grant access",
                  "re-authoriz", "reauthoriz", "sign in again"):
        assert asked not in section, asked


def test_readme_names_the_changes_of_0_21_1():
    """Each change of 0.21.1 has its sentence under "Updating to 0.21.1",
    and the messages quoted there are the ones the code says;
    tests/test_changed_in_0_21_1.py holds the test of two of them."""
    section = " ".join(_updating_to_0_21_1().split())
    for phrase in ("A send or a change whose answer does not settle it is reported unconfirmed "
                   "in more cases",
                   "only a plain completed result settles the call",
                   "the string `\"false\"`",
                   "a send answers `sent_unconfirmed` and keeps a pending receipt",
                   "A send or change that may have run is never reported as refused or over "
                   "the request limit",
                   "a result on HTTP 201 or 202",
                   "only when its status is exactly `RESOURCE_EXHAUSTED`",
                   "An HTTP 429, and an error result whose text names `RESOURCE_EXHAUSTED`, "
                   "are still the request limit",
                   "No call is posted twice",
                   "the tool listing that checks the result of a send already made",
                   "a header-mismatch error answered to the call itself is a refusal",
                   "Redirects are not followed",
                   "a 307 or 308 redirect to the same server",
                   "A read whose answer could not be understood says so",
                   "a send with `from_address` goes through the Gmail API and is unchanged",
                   "No message is new or reworded"):
        assert phrase in section, phrase
    for said in (T.mcp_unreadable,
                 T.mcp_tool_refused.format(tool="<tool>", status=200, detail="...")):
        assert f'"{said}"' in section, said
    for tool in ("send_message", "reply", "forward"):
        assert f"`{tool}`" in section, tool


# ── 0.21.2: a delete or bulk label change is made once (#41) ───────────────

def _updating_to_0_21_2():
    readme = _read(README)
    start = readme.index("#### Updating to 0.21.2")
    return readme[start:readme.index("#### Updating to 0.21.1", start)]


def test_the_update_to_0_21_2_asks_for_no_new_sign_in():
    section = " ".join(_updating_to_0_21_2().split())
    assert ("**No new sign-in is needed when it replaces 0.19.0 or later, and nothing on "
            "disk changes**") in section
    assert "An install on a version before 0.21.0 also follows *Updating to 0.21.0* below" in section
    for asked in ("needs one new sign-in", "setup_gmail", "Open the link", "grant access",
                  "re-authoriz", "reauthoriz", "sign in again"):
        assert asked not in section, asked


def test_readme_names_the_changes_of_0_21_2():
    """Each change of 0.21.2 has its sentence under "Updating to 0.21.2", the
    messages quoted there are the ones the code says, and Troubleshooting
    explains each; tests/test_rest_change_once.py holds their tests."""
    import gmail_client
    section = " ".join(_updating_to_0_21_2().split())
    for phrase in ("`delete_label` and `delete_filter` make their delete once, and report "
                   "Google's answer to it",
                   "for a delete it had made",
                   "The label changes of `create_filter` with `apply_to_existing` and of "
                   "`bulk_manage` count only what Google confirmed",
                   "`processed` counts the messages of the batches Google confirmed",
                   "trashing with `bulk_manage` is unchanged",
                   # "once" has one exception, in both notes: a 401 is refreshed once.
                   "The one exception is a 401: Google refused the token, so it is refreshed "
                   "and the delete made once more, and a second 401 is Google's refusal "
                   "(one refresh at most; before, two)",
                   "sent once, with the same exception for a 401 (one refresh, then the "
                   "batch once more)",
                   'a 5xx was reported as Google\'s error, for example "Gmail API error 503: …"',
                   "A token refresh Google refuses, or a connection that cannot be opened, "
                   "while a batch is being sent also ends the run with `processed` and the "
                   "error",
                   "The same failure while the matching messages are listed, before any "
                   "batch is sent, still fails the call, as before"):
        assert phrase in section, phrase
    readme = " ".join(_read(README).split())
    trouble = readme.split("## Troubleshooting")[1].split(" ## Tools")[0]
    for said in (gmail_client.LABEL_DELETE_UNCONFIRMED, gmail_client.FILTER_DELETE_UNCONFIRMED,
                 gmail_client.BATCH_UNCONFIRMED):
        assert f'"{_quoted(said)}"' in section, said
        assert _quoted(said) in trouble, said


# ── 0.21.3: a from_address the account cannot send from is refused (#45) ───

def _updating_to_0_21_3():
    readme = _read(README)
    start = readme.index("#### Updating to 0.21.3")
    return readme[start:readme.index("#### Updating to 0.21.2", start)]


def test_the_update_to_0_21_3_asks_for_no_new_sign_in():
    section = " ".join(_updating_to_0_21_3().split())
    assert ("**No new sign-in is needed when it replaces 0.19.0 or later, and nothing on "
            "disk changes**") in section
    assert "An install on a version before 0.21.0 also follows *Updating to 0.21.0* below" in section


def test_readme_names_the_changes_of_0_21_3():
    """Each change of 0.21.3 has its sentence under "Updating to 0.21.3", the
    messages quoted there are the ones the code says, and Troubleshooting
    explains each; tests/test_from_address_usable.py holds their tests."""
    import server
    section = " ".join(_updating_to_0_21_3().split())
    for phrase in ("A `from_address` the account cannot send from is refused before anything "
                   "is sent",
                   "Gmail sent the email from the account's default address",
                   "When the list cannot be read, the send is refused too",
                   "A refused send leaves its `request_id` free",
                   "The sent log answers first and by its own rules, which this version does "
                   "not change",
                   "The sender is checked only for a send that would go to Google",
                   "A send without `from_address` is unchanged, and does not read the list"):
        assert phrase in section, phrase
    readme = " ".join(_read(README).split())
    trouble = readme.split("## Troubleshooting")[1].split(" ## Tools")[0]
    assert "names more than one address gets this refusal too" in trouble
    for said in (server.SENDER_NOT_USABLE, server.SENDER_NOT_CHECKED):
        assert f'"{_quoted(said)}"' in section, said
        assert f"**`{_quoted(said)}`**" in trouble, said
