"""What 0.21.1 does differently from 0.21.0, as the agent meets it.

0.21.1 carries release 0.3.0 of the shared sign-in library. No line of the
server changes; two of the library's changes reach the agent through a send
to Google's Gmail MCP server (send_message, reply, forward without
from_address):

1. A completed result whose `isError` is no boolean (`"false"`) settles
   nothing: the send is "sent_unconfirmed" with a pending receipt, and a
   retry under the same request_id is refused. 0.21.0 took it for an error
   result and reported a refusal, with nothing recorded, so a retry sent the
   email again.
2. A call is posted once per attempt. When the tools/list that validates a
   completed result is answered with a header-mismatch error, 0.21.0 had the
   send posted a second time, and the email went out twice.

Each test runs the served tool over the library's real client against the
stand-in for Google of helpers.py, with the real sent log on disk.
"""
import json

import pytest
from mcp_types import HEADER_MISMATCH

from helpers import call, call_error
from test_changed_in_0_20 import (CALLS, REFUSED, SENDS, UNCONFIRMED,  # noqa: F401
                                  _google_server, _log, _told, google, served)


def _is_error_a_string(answered):
    answered["result"]["isError"] = "false"
    return answered


@pytest.mark.parametrize("tool", SENDS)
def test_a_send_whose_is_error_is_a_string_is_unconfirmed(served, google, server_world, tool):
    """Google sent the email and its result says `"isError": "false"`. The
    SDK reads success; nothing on record does. 0.21.0 answered with a tool
    error and recorded nothing, so a retry with the request_id sent again.
    Now the send is sent_unconfirmed with a pending receipt, and the retry is
    refused without reaching Google."""
    google.fault("tools/call", "rewrite", skip=1, fn=_is_error_a_string)
    out = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert out == UNCONFIRMED
    assert google.sent == [tool]
    assert len(google.calls(tool)) == 2             # the prompt and the answered round
    assert [r.get("pending") for r in _log(server_world)["r-1"]["receipts"]] == [True]

    assert call_error(tool, CALLS[tool] | {"request_id": "r-1"}) == _told(tool, REFUSED)
    assert google.sent == [tool]
    assert len(google.calls(tool)) == 2


def _mismatch(request_id):
    return json.dumps({"jsonrpc": "2.0", "id": request_id,
                       "error": {"code": HEADER_MISMATCH,
                                 "message": "Header does not match the body"}}).encode()


@pytest.mark.parametrize("tool", SENDS)
def test_a_send_is_posted_once_after_a_header_mismatch_on_the_listing(
        served, google, server_world, tool):
    """The tools/list that validates the send's completed result is answered
    with a header-mismatch error. 0.21.0 had the SDK post the send again,
    and the email went out twice. Now it goes out once, and is recorded."""
    served_at = []                  # what was sent when the mismatch was served

    def mismatch(request_id):
        served_at.append(list(google.sent))
        return _mismatch(request_id)

    google.fault("tools/list", "status", status=400, body=mismatch)
    out = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert served_at == [[tool]]    # served once, after the send was made
    assert out == {"message_id": "sent-1", "already_sent": False}
    assert google.sent == [tool]
    assert len(google.calls(tool)) == 2             # the prompt and the answered round
    assert _log(server_world)["r-1"]["message_id"] == "sent-1"

    again = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert again == {"message_id": "sent-1", "already_sent": True}
    assert google.sent == [tool]
