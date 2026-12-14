"""`delete_label`, `delete_filter` and the backfill of `create_filter`
(`apply_to_existing`) are made once each through the Gmail API, and are
reported by Google's answer to that one request (#41).

The vendored httplib2 sends a request again when the connection drops
before a status line comes back. A delete Google had run then got 404 on
the second request, and the tool answered "not found" for its own delete;
a batchModify Google applied but answered with a 5xx was reported as
`processed: 0`. Now each request is made once, on the transport a send
with `from_address` uses (test_rest_send_once.py): a 2xx confirms it, a 4xx
is what it says (a 404 is "not found"), and anything else that may have
reached Google (no answer, a 5xx) says Google did not confirm it.

Each test calls the served tool over the real GmailClient,
googleapiclient, google_auth_httplib2 and httplib2, with only the
connection's socket replaced by the stand-in of helpers.py (`RestGoogle`).
Counted: the DELETE and batchModify requests Google received.
"""
import json

import pytest

import gmail_client
from helpers import RestGoogle, call, call_error, http_answer, rest_credentials
from test_server_google_filters import _filter_server, google, served  # noqa: F401

LABELS = http_answer(200, json.dumps({"labels": [
    {"id": "INBOX", "name": "INBOX", "type": "system"},
    {"id": "Label_1", "name": "News", "type": "user"}]}))
FILTER = http_answer(200, json.dumps({
    "id": "F5", "criteria": {"from": "news@example.com"},
    "action": {"addLabelIds": ["Label_1"], "removeLabelIds": ["INBOX"]}}))
FILTER_DESCRIPTION = "from=news@example.com → label News, skip inbox"
MATCHED = http_answer(200, json.dumps({"messages": [{"id": "m1"}, {"id": "m2"}]}))
DONE = http_answer(204)
GONE = http_answer(404, '{"error": {"code": 404, "message": "Not Found"}}')

LABEL_UNCONFIRMED = ("Google did not confirm whether it deleted the label; check "
                     "list_labels before trying again.")
FILTER_UNCONFIRMED = ("Google did not confirm whether it deleted the filter; check "
                      "list_filters before trying again.")
BATCH_UNCONFIRMED = ("Google did not confirm whether it changed the other 2 messages; "
                     "check the current state before making the change again.")

# Each delete: its tool's arguments, the reads before the DELETE, and what
# it says when Google deleted, did not find, or did not confirm.
DELETES = {
    "delete_label": ({"name": "News"}, [LABELS], {"deleted": True, "name": "News"},
                     {"deleted": False, "reason": "not found (already deleted?)"},
                     LABEL_UNCONFIRMED),
    "delete_filter": ({"filter_id": "F5", "description": FILTER_DESCRIPTION}, [FILTER, LABELS],
                      {"deleted": True, "description": FILTER_DESCRIPTION},
                      {"deleted": False, "reason": "not found"}, FILTER_UNCONFIRMED),
}

# Google's answer to the one change request, lost or not settling it. The
# second answer is what a request sent again would get: a 404 for a delete
# Google already ran, a 204 for a batchModify (adding a label twice is no
# change).
LOST = {
    "closed-without-a-status-line": [b""],
    "no-answer-in-time": [RestGoogle.HANG],
    "503": [http_answer(503, '{"error": {"code": 503, "message": "backend"}}')],
}


def _rest(monkeypatch) -> RestGoogle:
    """The server's Gmail API client, the real one over the stand-in. A
    change's own wait for an answer is cut to half a second."""
    import server
    google = RestGoogle()
    google.install(monkeypatch)
    monkeypatch.setattr(gmail_client, "SEND_TIMEOUT_SECONDS", 0.5, raising=False)
    monkeypatch.setattr(server, "_client", gmail_client.GmailClient(rest_credentials()))
    return google


@pytest.fixture
def rest(in_service, monkeypatch):
    """The server in service, over the stand-in."""
    return _rest(monkeypatch)


@pytest.fixture
def rest_filters(served, monkeypatch):
    """The server in service, create_filter on the fake Google of
    test_server_google_filters.py, and the backfill over the stand-in."""
    return _rest(monkeypatch)


def _changes(rest) -> list:
    """The DELETE and batchModify requests Google received."""
    return [r for r in rest.of_kind("other") if r[1] == "DELETE" or "batchModify" in r[2]]


# ── delete_label, delete_filter ────────────────────────────────────────────

@pytest.mark.parametrize("lost", sorted(LOST))
@pytest.mark.parametrize("tool", sorted(DELETES))
def test_a_delete_whose_answer_is_lost_is_not_confirmed(rest, tool, lost):
    """0.21.1 sent the DELETE again when the connection closed without a
    status line (also after waiting for one in vain), and answered "not
    found" from the 404 of that second request, for its own delete; a 503
    was a tool error naming the status. Now one DELETE, and the tool says
    Google did not confirm the delete and where to look."""
    arguments, reads, _, _, unconfirmed = DELETES[tool]
    rest.plan = {"get": reads, "other": LOST[lost] + [GONE]}
    assert call_error(tool, arguments) == f"Error executing tool {tool}: {unconfirmed}"
    assert len(_changes(rest)) == 1


@pytest.mark.parametrize("tool", sorted(DELETES))
def test_a_404_on_the_one_delete_is_not_found(rest, tool):
    arguments, reads, _, not_found, _ = DELETES[tool]
    rest.plan = {"get": reads, "other": [GONE]}
    assert call(tool, arguments) == not_found
    assert len(_changes(rest)) == 1


@pytest.mark.parametrize("tool", sorted(DELETES))
def test_control_a_confirmed_delete_is_deleted(rest, tool):
    """Regression control (0.21.1 did the same)."""
    arguments, reads, deleted, _, _ = DELETES[tool]
    rest.plan = {"get": reads, "other": [DONE]}
    assert call(tool, arguments) == deleted
    assert len(_changes(rest)) == 1


@pytest.mark.parametrize("tool", sorted(DELETES))
def test_control_a_401_refreshes_and_deletes(rest, tool):
    """Regression control (0.21.1 did the same): a 401 is an answer; the
    token is refreshed and the DELETE made again."""
    arguments, reads, deleted, _, _ = DELETES[tool]
    rest.plan = {"get": reads, "other": [http_answer(401, "{}"), DONE]}
    assert call(tool, arguments) == deleted
    assert len(_changes(rest)) == 2 and len(rest.tokens()) == 1


# ── create_filter's backfill ───────────────────────────────────────────────

BACKFILL = {"criteria": {"from": "news@example.com"}, "action": {"addLabelIds": ["STARRED"]},
            "apply_to_existing": True}


@pytest.mark.parametrize("lost", sorted(LOST))
def test_a_backfill_batch_whose_answer_is_lost_is_not_confirmed(rest_filters, google, lost):
    """0.21.1 sent the batchModify again when the connection closed without
    a status line, and reported a 503 as `processed: 0` with the status as
    its error, for messages Google may have changed. Now one batchModify:
    the filter is created, `processed` counts what Google confirmed, and the
    error says the rest were not confirmed."""
    rest_filters.plan = {"get": [MATCHED], "other": LOST[lost] + [DONE]}
    out = call("create_filter", BACKFILL)
    assert out["created"] is True
    assert out["applied_to_existing"] == {"matched": 2, "processed": 0, "more_remaining": False,
                                          "error": BATCH_UNCONFIRMED}
    assert len(_changes(rest_filters)) == 1


def test_control_a_confirmed_backfill_is_processed(rest_filters, google):
    """Regression control (0.21.1 did the same)."""
    rest_filters.plan = {"get": [MATCHED], "other": [DONE]}
    out = call("create_filter", BACKFILL)
    assert out["applied_to_existing"] == {"matched": 2, "processed": 2, "more_remaining": False}
    assert len(_changes(rest_filters)) == 1
    assert json.loads(_changes(rest_filters)[0][3]) == {"ids": ["m1", "m2"],
                                                        "addLabelIds": ["STARRED"]}


def test_control_a_refused_backfill_batch_says_why(rest_filters, google):
    """Regression control (0.21.1 did the same): a 4xx is Google's refusal."""
    rest_filters.plan = {"get": [MATCHED],
                         "other": [http_answer(400, '{"error": {"code": 400, "message": "Invalid label"}}')]}
    out = call("create_filter", BACKFILL)
    assert out["applied_to_existing"] == {"matched": 2, "processed": 0, "more_remaining": False,
                                          "error": "Gmail API error 400: Invalid label"}
    assert len(_changes(rest_filters)) == 1


# ── A failure between batches keeps what Google confirmed ──────────────────

def _pages(n: int) -> list:
    """The message list Google pages through for `n` matching messages, 500
    to a page."""
    ids = [f"m{i}" for i in range(1, n + 1)]
    pages = [ids[i:i + 500] for i in range(0, n, 500)]
    return [http_answer(200, json.dumps({"messages": [{"id": m} for m in page],
                                         **({"nextPageToken": f"p{k + 2}"}
                                            if k + 1 < len(pages) else {})}))
            for k, page in enumerate(pages)]


DEAD_GRANT = http_answer(400, '{"error": "invalid_grant", '
                              '"error_description": "Token has been expired or revoked."}')


def test_a_refused_refresh_on_the_second_batch_keeps_the_first(rest_filters, google):
    """2001 messages: Google confirms the first batch of 1000, answers the
    second with 401, and refuses the refresh (`invalid_grant`). 0.21.2 lost
    both the confirmed 1000 and the created filter to the refresh's error.
    Now the filter is reported created, `processed` is 1000, the error is
    the refresh's, as the tool would have said it, and the third batch is
    not sent."""
    rest_filters.plan = {"get": _pages(2001), "other": [DONE, http_answer(401, "{}")],
                         "token": [DEAD_GRANT]}
    out = call("create_filter", BACKFILL)
    assert out["created"] is True
    applied = out["applied_to_existing"]
    assert {k: applied[k] for k in ("matched", "processed", "more_remaining")} == {
        "matched": 2001, "processed": 1000, "more_remaining": False}
    assert "invalid_grant" in applied["error"]
    assert len(_changes(rest_filters)) == 2 and len(rest_filters.tokens()) == 1


def test_a_connection_refused_before_the_second_batch_keeps_the_first(rest_filters, google,
                                                                      monkeypatch):
    """The same when the second batch's connection cannot be opened: nothing
    of it reached Google, the first 1000 did."""
    import httplib2
    connect = httplib2.HTTPSConnectionWithTimeout.connect

    def refuse_after_one_change(conn):
        if _changes(rest_filters):
            raise ConnectionRefusedError(111, "Connection refused")
        connect(conn)
    monkeypatch.setattr(httplib2.HTTPSConnectionWithTimeout, "connect", refuse_after_one_change)
    rest_filters.plan = {"get": _pages(1001), "other": [DONE]}
    out = call("create_filter", BACKFILL)
    assert out["created"] is True
    assert out["applied_to_existing"] == {"matched": 1001, "processed": 1000,
                                          "more_remaining": False,
                                          "error": "[Errno 111] Connection refused"}
    assert len(_changes(rest_filters)) == 1


def test_bulk_manage_keeps_the_first_batch_when_the_refresh_is_refused(rest):
    """bulk_manage shares the batch loop: 2001 messages, the run ends at the
    second batch."""
    rest.plan = {"get": _pages(2001), "other": [DONE, http_answer(401, "{}")],
                 "token": [DEAD_GRANT]}
    out = call("bulk_manage", {"query": "from:news@example.com", "action": "archive",
                               "max_messages": 5000})
    assert (out["matched"], out["processed"]) == (2001, 1000)
    assert "invalid_grant" in out["error"]
    assert len(_changes(rest)) == 2 and len(rest.tokens()) == 1


# ── The edges of a confirmation: a 200 confirms, a redirect does not ───────

OK_200 = http_answer(200, "{}")
REDIRECTS = {
    "303": http_answer(303, headers=["Location: https://gmail.googleapis.com/elsewhere"]),
    "308": http_answer(308, headers=["Location: https://gmail.googleapis.com/elsewhere"]),
}


@pytest.mark.parametrize("tool", sorted(DELETES))
def test_a_200_on_the_one_delete_is_deleted(rest, tool):
    """Any 2xx is Google's confirmation, not only a 204."""
    arguments, reads, deleted, _, _ = DELETES[tool]
    rest.plan = {"get": reads, "other": [OK_200]}
    assert call(tool, arguments) == deleted
    assert len(_changes(rest)) == 1


@pytest.mark.parametrize("redirect", sorted(REDIRECTS))
@pytest.mark.parametrize("tool", sorted(DELETES))
def test_a_redirected_delete_is_not_confirmed(rest, tool, redirect):
    """A redirect is no confirmation, and is not followed: httplib2 would
    make a 308 again and follow a 303 with a GET."""
    arguments, reads, _, _, unconfirmed = DELETES[tool]
    rest.plan = {"get": reads, "other": [REDIRECTS[redirect], DONE]}
    assert call_error(tool, arguments) == f"Error executing tool {tool}: {unconfirmed}"
    assert len(_changes(rest)) == 1 and len(rest.gets()) == len(reads)


def test_a_200_on_a_backfill_batch_is_processed(rest_filters, google):
    rest_filters.plan = {"get": [MATCHED], "other": [OK_200]}
    out = call("create_filter", BACKFILL)
    assert out["applied_to_existing"] == {"matched": 2, "processed": 2, "more_remaining": False}
    assert len(_changes(rest_filters)) == 1


@pytest.mark.parametrize("redirect", sorted(REDIRECTS))
def test_a_redirected_backfill_batch_is_not_confirmed(rest_filters, google, redirect):
    rest_filters.plan = {"get": [MATCHED], "other": [REDIRECTS[redirect], DONE]}
    out = call("create_filter", BACKFILL)
    assert out["created"] is True
    assert out["applied_to_existing"] == {"matched": 2, "processed": 0, "more_remaining": False,
                                          "error": BATCH_UNCONFIRMED}
    assert len(_changes(rest_filters)) == 1 and len(rest_filters.gets()) == 1


# ── A failure to close the connection after Google's answer ────────────────

CLOSE_AFTER = {
    "204": (http_answer(204, close=False),
            {"matched": 1001, "processed": 1001, "more_remaining": False}),
    "503": (http_answer(503, '{"error": {"code": 503, "message": "backend"}}', close=False),
            {"matched": 1001, "processed": 1000, "more_remaining": False,
             "error": ("Google did not confirm whether it changed the other 1 messages; "
                       "check the current state before making the change again.")}),
}


@pytest.mark.parametrize("second", sorted(CLOSE_AFTER))
def test_a_failed_close_after_the_answer_keeps_the_answer(rest_filters, google, monkeypatch,
                                                          second):
    """1001 messages, the first batch confirmed; closing the second batch's
    connection fails after Google's answer to it came. The answer stands: a
    204 counts the batch, a 503 is not confirmed. Before, the close's error
    replaced it (the confirmed batch counted as unprocessed, the 503 reported
    as the close's error)."""
    import httplib2
    close = httplib2.HTTPSConnectionWithTimeout.close
    failed = []

    def fail_on_the_second_change(conn):
        close(conn)
        if len(_changes(rest_filters)) == 2 and not failed:
            failed.append(conn)
            raise OSError(9, "Bad file descriptor")
    monkeypatch.setattr(httplib2.HTTPSConnectionWithTimeout, "close", fail_on_the_second_change)
    answer, applied = CLOSE_AFTER[second]
    rest_filters.plan = {"get": _pages(1001), "other": [http_answer(204, close=False), answer]}
    out = call("create_filter", BACKFILL)
    assert out["created"] is True
    assert out["applied_to_existing"] == applied
    assert len(_changes(rest_filters)) == 2 and failed
