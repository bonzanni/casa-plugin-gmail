"""A send or reply is made from `from_address` only when the account can
send from it (#45).

Gmail does not refuse a From that is not one of the account's send-as
addresses: it puts the default address in its place and sends. Up to 0.21.2
the plugin reported such a send as made. Now the address is looked up in the
account's send-as list first, and the send is refused when it is not there,
is still waiting for verification, or cannot be looked up.

Each test calls the served tool over the real GmailClient and transport,
with only the connection's socket replaced (`RestGoogle` in helpers.py), and
the real sent log on disk. A send without `from_address` after a refused one
is in test_server_google_send.py, which has the stand-in for Google's server.
"""
import base64
import json
from email import message_from_bytes, policy

import pytest

import sent_log
from helpers import call, call_error, http_answer
from test_pending_receipt import REFUSED, _receipts, _told
from test_rest_send_once import CALLS, UNCONFIRMED, rest  # noqa: F401  (a fixture)

TOOLS = sorted(CALLS)
NOT_USABLE = ('{address} cannot be used as sender (from_address); nothing was sent. The '
              "addresses that can: me@example.com (default), alias@example.com. To add or "
              'confirm one: Gmail, Settings, Accounts, "Send mail as".')


def _from(rest) -> str:
    raw = json.loads(rest.sends()[-1][3])["raw"]
    message = message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.default)
    return str(message["From"])


# ── Refused before anything is sent ────────────────────────────────────────

@pytest.mark.parametrize("address", [
    "billing@example.com", "Billing <billing@example.com>",
    "waiting@example.com", "Waiting <WAITING@example.com>",
    # The usable address is only the name; the mail would be from the other.
    '"alias@example.com" <billing@example.com>',
    # Two senders, whichever of them Gmail would take.
    "alias@example.com, billing@example.com", "me@example.com, alias@example.com",
])
@pytest.mark.parametrize("tool", TOOLS)
def test_an_address_the_account_cannot_send_from_is_refused(rest, tool, address):
    """0.21.2 posted it, Gmail sent it from the default address, and the
    answer said it was sent. Now Google is asked for the list and nothing
    else: no send, no draft, no receipt."""
    text = call_error(tool, CALLS[tool] | {"from_address": address})
    assert text == _told(tool, NOT_USABLE.format(address=address))
    assert rest.received == rest.listings() and len(rest.received) == 1
    assert _receipts(rest.log, "r-1") == []


@pytest.mark.parametrize("tool", TOOLS)
def test_a_from_address_that_is_no_address_is_refused_as_not_sent(rest, tool):
    """0.21.2 refused it too, but told the agent to check Sent."""
    text = call_error(tool, CALLS[tool] | {"from_address": "Billing"})
    assert 'from_address has an entry that is not an email address: "Billing"' in text
    assert text.endswith(" Nothing was sent.")
    assert rest.received == [] and _receipts(rest.log, "r-1") == []


# ── A usable address sends as before ───────────────────────────────────────

@pytest.mark.parametrize("address", [
    "me@example.com",               # the primary: listed with no verificationStatus
    "alias@example.com", "ALIAS@Example.com", "Accounts <Alias@example.com>",
    '"billing@example.com" <me@example.com>'])
@pytest.mark.parametrize("tool", TOOLS)
def test_a_usable_address_sends_from_it_once(rest, tool, address):
    arguments = CALLS[tool] | {"from_address": address}
    assert call(tool, arguments) == {"message_id": "m-1", "already_sent": False}
    assert len(rest.sends()) == 1 and _from(rest) == address
    assert len(rest.listings()) == 1
    assert [r["message_id"] for r in _receipts(rest.log, "r-1")] == ["m-1"]


def test_an_address_listed_in_capitals_is_usable(rest):
    rest.SEND_AS = [{"sendAsEmail": "Alias@Example.com", "verificationStatus": "accepted"}]
    assert call("send_message", CALLS["send_message"])["already_sent"] is False


# ── The list cannot be read ────────────────────────────────────────────────

NO_LIST = {
    "503": ([http_answer(503, '{"error": {"code": 503, "message": "backend"}}')],
            "Gmail API error 503"),
    "403": ([http_answer(403, '{"error": {"code": 403, "message": "Denied"}}')],
            "Gmail API error 403: Denied"),
    "no-answer": ([b""] * 4, ""),
    "not-json": ([http_answer(200, "{")], ""),
}


@pytest.mark.parametrize("fault", sorted(NO_LIST))
@pytest.mark.parametrize("tool", TOOLS)
def test_a_list_that_cannot_be_read_refuses_the_send(rest, tool, fault):
    """A mail from the wrong address cannot be taken back, a refused one can
    be sent again: the same call goes out, once, when the list is back."""
    answers, reason = NO_LIST[fault]
    rest.plan = {"send-as": answers}
    text = call_error(tool, CALLS[tool])
    assert text.startswith(_told(tool, "The sender (from_address) could not be checked ("))
    assert reason in text
    assert text.endswith("); nothing was sent. Try again in a moment.")
    assert rest.received == rest.listings() and rest.listings()
    assert _receipts(rest.log, "r-1") == []

    rest.plan = {}
    assert call(tool, CALLS[tool]) == {"message_id": "m-1", "already_sent": False}
    assert len(rest.sends()) == 1


# ── The refusal and the request_id ─────────────────────────────────────────

@pytest.mark.parametrize("tool", TOOLS)
def test_a_refused_send_leaves_its_request_id_free(rest, tool):
    """Nothing is recorded and no lock stays held, so the corrected call
    under the same request_id is sent, and sent once."""
    call_error(tool, CALLS[tool] | {"from_address": "billing@example.com"})
    assert not rest.log.exists()
    with sent_log.no_send_running(str(rest.log)) as free:
        assert free
    assert call(tool, CALLS[tool]) == {"message_id": "m-1", "already_sent": False}
    assert call(tool, CALLS[tool]) == {"message_id": "m-1", "already_sent": True}
    assert len(rest.sends()) == 1


@pytest.mark.parametrize("now", ["no longer listed", "list unreadable"])
@pytest.mark.parametrize("tool", TOOLS)
def test_a_repeat_of_a_sent_request_id_is_answered_from_the_log(rest, tool, now):
    """The sent log answers before the address is looked up: a refusal
    saying nothing was sent would be wrong for an email that went out."""
    call(tool, CALLS[tool])
    if now == "no longer listed":
        rest.SEND_AS = rest.SEND_AS[:1]
    else:
        rest.plan = {"send-as": [http_answer(503, "{}")] * 4}
    before = len(rest.received)
    assert call(tool, CALLS[tool]) == {"message_id": "m-1", "already_sent": True}
    assert len(rest.received) == before


def test_a_pending_request_id_is_refused_as_pending_whatever_the_address(rest):
    """An earlier send under it may have gone out, so "nothing was sent"
    would be wrong here too."""
    rest.plan = {"send": [b""]}
    send = CALLS["send_message"]
    assert call("send_message", send) == UNCONFIRMED
    before = len(rest.received)
    text = call_error("send_message", send | {"from_address": "billing@example.com"})
    assert text == _told("send_message", REFUSED)
    assert len(rest.received) == before


# ── What the agent is told ─────────────────────────────────────────────────

def test_list_send_as_says_which_addresses_can_be_used():
    """It said only aliases with verification_status='accepted' could be
    used; the primary address has none and can."""
    import asyncio
    import server
    [told] = [t.description for t in asyncio.run(server.mcp.list_tools())
              if t.name == "list_send_as"]
    assert "Only aliases" not in told
    assert "you can use the primary address, which has no verification_status" in told
    assert "one with 'pending' cannot be used" in told
