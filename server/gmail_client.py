import base64
import difflib
import re
from datetime import timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

import google_auth_httplib2
import httplib2
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

import hygiene
from casa_google_signin import GoogleWriteUnconfirmed


SYSTEM_LABELS = {"INBOX", "SENT", "DRAFT", "TRASH", "SPAM", "UNREAD", "STARRED"}
SYSTEM_LABEL_ERRORS = {
    "INBOX": "Use action='archive' to remove from inbox.",
    "TRASH": "Use action='trash' to move to trash.",
    "UNREAD": "Use action='mark_read' or 'mark_unread' instead.",
    "SENT": "Label SENT is a system label and cannot be modified by this plugin.",
    "DRAFT": "Label DRAFT is a system label and cannot be modified by this plugin.",
    "SPAM": "Label SPAM is a system label and cannot be modified by this plugin.",
    "STARRED": "Label STARRED is a system label and cannot be modified by this plugin.",
}


def _parse_date(date_str: str | None) -> str | None:
    if not date_str:
        return None
    try:
        dt = parsedate_to_datetime(date_str)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return None


def _get_header(headers: list[dict], name: str) -> str:
    for h in headers:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def _decode_bytes(data: str) -> bytes:
    """Gmail's base64url, which may come without its padding."""
    missing = (4 - len(data) % 4) % 4
    return base64.urlsafe_b64decode(data + "=" * missing)


def _decoded_length(data: str) -> int | None:
    """How many bytes Gmail's base64url `data` decodes to, read off its
    length without decoding it; None when it is not base64url: only the
    url-safe alphabet, padding only at the end and only as much as the
    length needs, and no length that leaves one stray character."""
    body = data.rstrip("=")
    padding = len(data) - len(body)
    if not re.fullmatch(r"[A-Za-z0-9_-]*", body) or len(body) % 4 == 1:
        return None
    if padding and padding != -len(body) % 4:
        return None
    return len(body) * 3 // 4


def _decode_part_data(data: str) -> str:
    if not data:
        return ""
    missing = (4 - len(data) % 4) % 4
    return base64.urlsafe_b64decode(data + "=" * missing).decode("utf-8", errors="replace")


def _extract_parts(payload: dict, mime_type: str) -> list[str]:
    """The message's parts of a type. Where it offers alternative versions,
    the first with content; any other multipart's parts are pieces of it."""
    if payload.get("filename"):
        # Gmail's contract: filename is present only on attachment parts
        # (attachmentId absent just means the content is inline). Never the body.
        return []
    # Strip Content-Type parameters ("text/html; charset=utf-8") before matching.
    mime = payload.get("mimeType", "").split(";", 1)[0].strip().lower()
    if mime == mime_type:
        text = _decode_part_data(payload.get("body", {}).get("data", ""))
        return [text] if text.strip() else []
    found: list[str] = []
    if mime.startswith("multipart/"):
        for part in payload.get("parts", []):
            pieces = _extract_parts(part, mime_type)
            if pieces and mime == "multipart/alternative":
                return pieces
            found.extend(pieces)
    return found


class _LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[dict] = []
        self._href: str | None = None
        self._text_parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            # First href wins on duplicates, matching how browsers render.
            href = next((v for k, v in attrs if k == "href"), None)
            if href:
                self._href = href
                self._text_parts = []

    def handle_data(self, data):
        if self._href is not None:
            self._text_parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            text = " ".join("".join(self._text_parts).split())
            self.links.append({"text": text, "href": self._href})
            self._href = None
            self._text_parts = []


def _extract_links(html: str) -> list[dict]:
    parser = _LinkParser()
    parser.feed(html)
    return parser.links


def _body_and_links(payload: dict, include_html: bool) -> dict:
    """Body and link targets (issue #1), and the HTML part for the agent to read.

    Whether a plain part says all the HTML does is the agent's to judge: some
    are a stub, or a placeholder the sender's template left behind. Mail with
    no plain text has its HTML as its body, under include_html or not.
    """
    html_parts = _extract_parts(payload, "text/html")
    plain = "\n\n".join(_extract_parts(payload, "text/plain"))
    html = "\n\n".join(html_parts)
    links = [link for part in html_parts for link in _extract_links(part)]
    result = {"body": plain or html, "links": links}
    if plain and html and include_html:
        result["html"] = html
    return result


def _attachment_parts(payload: dict, root: bool = True) -> list[tuple[str, dict]]:
    """Every downloadable attachment part as ``(attachment_id, part)`` (issue #6).

    The attachment_id handed to callers is the part's partId, which Gmail
    documents as immutable. Gmail's own body.attachmentId is not: it is only
    good for the messages.get response it came from, so a listed one is not
    found on the refetch download_attachment does. The root part's partId is
    "", which is no id to hand a caller, so it is called "root".

    Every part with a filename is one: without an attachmentId, Gmail has
    sent the part's whole content inline in body.data.
    """
    found = []
    body = payload.get("body", {})
    key = payload.get("partId") or ("root" if root else body.get("attachmentId"))
    if payload.get("filename") and key:
        found.append((key, payload))
    for part in payload.get("parts", []):
        found.extend(_attachment_parts(part, root=False))
    return found


def _attachment_meta(key: str, part: dict) -> dict:
    return {
        "attachment_id": key,
        "filename": part["filename"],
        "mime_type": part.get("mimeType", "application/octet-stream"),
        "size_bytes": part.get("body", {}).get("size", 0),
    }


def _extract_attachments(payload: dict) -> list[dict]:
    return [_attachment_meta(key, part) for key, part in _attachment_parts(payload)]


def _translate_error(e: HttpError) -> ValueError:
    if e.resp.status == 404:
        return ValueError("Message not found or no longer accessible.")
    if e.resp.status == 429:
        return ValueError("Gmail API rate limit reached. Retry in a moment.")
    try:
        reason = e._get_reason()
    except Exception:
        reason = str(e)
    return ValueError(f"Gmail API error {e.resp.status}: {reason}")


BULK_CEILING = 5000


def _refuse_header_breaks(**fields: str) -> None:
    """A line break in an address field would end the header and start another
    (a hidden Bcc, say), so it is refused before anything reaches Gmail."""
    for name, value in fields.items():
        if "\r" in value or "\n" in value:
            raise ValueError(f"{name} contains a line break; give the addresses "
                             f"on one line, separated by commas.")


# addr-spec, ASCII only: a dot-atom or quoted-string local part, "@", and a
# domain of at least two letter/digit/hyphen labels (no hyphen at either end).
_ATEXT = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_ADDR_SPEC = re.compile(
    rf'(?:{_ATEXT}(?:\.{_ATEXT})*|"(?:[\x20\x21\x23-\x5b\x5d-\x7e]|\\[\x20-\x7e])+")'
    r"@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+")
_QUOTED_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"', re.S)


def _outside_quotes(text: str):
    """(index, char) for each character of *text* outside a quoted-string,
    or None when a quote is left open."""
    out, quoted, escaped = [], False, False
    for i, ch in enumerate(text):
        if escaped:
            escaped = False
        elif quoted and ch == "\\":
            escaped = True
        elif ch == '"':
            quoted = not quoted
        elif not quoted:
            out.append((i, ch))
    return None if quoted else out




def _parse_address_list(name: str, value: str) -> list[tuple[str, str]]:
    """*value* as (display name, addr-spec) pairs, or a ValueError naming the
    field and the entry as given. Nothing is ever rewritten into an address:
    the email package's parser turns what it cannot read into something else
    ("Invoice approver" -> "Invoice"), so this one only accepts, per entry
    between commas outside quotes and <...>, an addr-spec alone or a display
    part followed by <addr-spec>.

    An unquoted display name may not hold "@", "<", ">", ";" or ",": each is
    a sign of a missing comma ("a@x.com; Bob <b@x.com>" would reach only
    b@x.com), so it is refused; a quoted name is free."""
    def refuse(entry: str, why: str = "is not an email address") -> ValueError:
        return ValueError(f'{name} has an entry that {why}: "{entry}". Give each recipient '
                          f"as name@example.com or Name <name@example.com>, separated by commas.")

    chars = _outside_quotes(value)
    if chars is None:
        raise refuse(value.strip(), "has an unclosed quote")
    entries, start, angle = [], 0, False
    for i, ch in chars:
        if ch == "<":
            angle = True
        elif ch == ">":
            angle = False
        elif ch == "," and not angle:
            entries.append(value[start:i])
            start = i + 1
    entries.append(value[start:])

    pairs = []
    for raw in entries:
        entry = raw.strip()
        if not entry:
            raise ValueError(f"{name} has an empty entry (a stray or trailing comma): "
                             f'"{value}". Separate the addresses with single commas.')
        opens = [i for i, ch in _outside_quotes(entry) if ch == "<"]
        if not opens:
            display, addr = "", entry
        elif entry.endswith(">"):
            display, addr = entry[:opens[-1]].strip(), entry[opens[-1] + 1:-1].strip()
        else:
            raise refuse(entry)
        if not _ADDR_SPEC.fullmatch(addr):
            raise refuse(entry)
        quoted = _QUOTED_STRING.fullmatch(display)
        if quoted:
            display = re.sub(r"\\(.)", r"\1", quoted.group(1), flags=re.S)
        elif any(ch in display for ch in "@<>;,"):
            raise refuse(entry, "looks like more than one address (a missing comma?); "
                                'quote a display name that holds "@", "<", ">", ";" or ","')
        if "=?" in display:
            from email.errors import HeaderParseError
            from email.header import decode_header, make_header
            try:
                display = str(make_header(decode_header(display)))
            except (HeaderParseError, LookupError, UnicodeDecodeError):
                pass  # only the display name; the address is already exact
        if "\r" in display or "\n" in display:
            raise refuse(entry, "has a line break in its display name")
        pairs.append((display, addr))
    return pairs


def _joined(value: list[str] | str | None) -> str:
    """A recipient list (0.17.0's tools) or one comma-separated string, as the
    one string the address parser reads. A blank entry stays, so the parser
    refuses it as an empty entry rather than dropping it."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return ", ".join(value)


def _address_list(name: str, value: str) -> str:
    """*value* as an address header that encodes only the display names.

    Set raw, a non-ASCII display name makes the email package encode the whole
    header as one RFC 2047 word, addresses included, and Gmail cannot read the
    recipients in it."""
    from email.utils import formataddr
    return ", ".join(formataddr(pair, charset="utf-8")
                     for pair in _parse_address_list(name, value))


class LabelNotFound(ValueError):
    """No label matches the given name or ID (as opposed to an ambiguous one)."""


def _label_term(label: dict) -> str:
    """The search term selecting mail that carries `label`."""
    if label["id"] == "IMPORTANT":
        return "is:important"
    if label["id"].startswith("CATEGORY_"):
        return "category:" + label["id"][len("CATEGORY_"):].lower()
    return "label:" + hygiene.label_search_term(label["name"])


def _search_operand(value) -> str:
    """One literal value as a search operand: a phrase when it has whitespace.
    A double quote cannot be put inside a phrase, so it is refused."""
    text = str(value).strip()
    if '"' in text:
        raise ValueError(
            f"The criterion {text!r} holds a double quote (\"), which a Gmail search "
            "cannot match exactly, so mail already there was left unchanged. The "
            "filter acts on new mail; for the mail already there, use bulk_manage "
            "with a search you have checked with search_emails.")
    return f'"{text}"' if any(c.isspace() or c in "()" for c in text) else text


def criteria_to_query(criteria: dict) -> str:
    """A filter's criteria as the Gmail search for the same mail, every part
    combined (AND). `query` is search syntax already and goes in as it is."""
    parts = [f"{key}:({_search_operand(criteria[key])})"
             for key in ("from", "to", "subject") if str(criteria.get(key) or "").strip()]
    if str(criteria.get("query") or "").strip():
        parts.append(f"({criteria['query'].strip()})")
    if criteria.get("hasAttachment") is True:
        parts.append("has:attachment")
    words = [_search_operand(w) for w in criteria.get("containWords") or [] if str(w).strip()]
    if words:
        parts.append(f"({' OR '.join(words)})")
    # Negated entries split into words, positive ones quote: -a -b excludes at
    # least what the filter does, so the backfill can only be narrower.
    parts += [f"-{_search_operand(w)}"
              for entry in criteria.get("doesNotContainWords") or [] for w in str(entry).split()]
    comparison = {"LARGER": "larger", "SMALLER": "smaller"}.get(
        str(criteria.get("sizeComparison") or "").upper())
    if comparison and criteria.get("size") is not None:
        size = int(criteria["size"])
        if size < 0:
            raise ValueError(f"A size of {size} bytes cannot be searched for, so mail "
                             "already there was left unchanged.")
        if comparison == "smaller" and size == 0:
            raise ValueError("No message is smaller than 0 bytes, so no mail already "
                             "there matches the filter; none was changed.")
        parts.append(f"{comparison}:{size}")
    return " ".join(parts)


def _refuse_system_label(label: str) -> None:
    upper = label.upper()
    if upper in SYSTEM_LABELS:
        raise ValueError(SYSTEM_LABEL_ERRORS.get(upper, f"Label {upper} is a system label."))


def _label_view(raw: dict) -> dict:
    view = {"id": raw["id"], "name": raw["name"], "type": str(raw.get("type", "user")).lower()}
    if raw.get("color"):
        view["color"] = raw["color"]
    return view


def _label_error(e: HttpError, label: str) -> ValueError:
    if e.resp.status == 404:
        return ValueError(f"Label '{label}' not found.")
    if e.resp.status == 400:
        return ValueError(f"Gmail rejected the label change for '{label}' (colours must come from "
                          f"Gmail's fixed label palette; names must be unique): {_reason(e)}")
    return _translate_error(e)


def _reason(e: HttpError) -> str:
    try:
        return e._get_reason()
    except Exception:
        return str(e)


# How long a send or another change waits for Google's answer before it counts
# as unanswered.
SEND_TIMEOUT_SECONDS = 60

_SEND_PATH = "/messages/send"


def _is_send(method: str, uri: str) -> bool:
    return method == "POST" and _SEND_PATH in uri


def _is_delete(method: str, uri: str) -> bool:
    return method == "DELETE"


def _is_batch_modify(method: str, uri: str) -> bool:
    return method == "POST" and "/messages/batchModify" in uri


# What a delete or a bulk change says when Google may have made it and did
# not confirm it: where to look before making it again.
LABEL_DELETE_UNCONFIRMED = ("Google did not confirm whether it deleted the label; check "
                            "list_labels before trying again.")
FILTER_DELETE_UNCONFIRMED = ("Google did not confirm whether it deleted the filter; check "
                             "list_filters before trying again.")
BATCH_UNCONFIRMED = ("Google did not confirm whether it changed the other {n} messages; "
                     "check the current state before making the change again.")


class _SendOnce(httplib2.Http):
    """The transport of one call that changes something at Google (a
    users.messages.send, a delete, a batchModify): one request per request,
    so no second request when the answer is lost, and no redirect followed
    (httplib2 would post a 308 again, and follow a 303 with a GET).

    httplib2 itself reconnects and sends a request again when the status
    line does not come back, and fails on a body it cannot read or
    decompress, losing the status with it. This transport does neither, and
    keeps in `sends`, for each request of the change (`watched`, a send POST
    unless told otherwise) it handed to the connection, the status of
    Google's answer, or None while none came. A token refresh goes through
    it too, which is why the change is told apart by its method and path."""

    def __init__(self, watched=_is_send):
        super().__init__(timeout=SEND_TIMEOUT_SECONDS)
        self.follow_redirects = False
        self.watched = watched
        self.sends: list[int | None] = []

    def _conn_request(self, conn, request_uri, method, body, headers):
        if conn.sock is None:
            conn.connect()                  # a failure here: nothing was posted
        send = self.watched(method, request_uri)
        if send:
            self.sends.append(None)         # from here, it may have been posted
        try:
            conn.request(method, request_uri, body, headers)
            raw = conn.getresponse()
        except BaseException:
            conn.close()
            raise
        if send:
            self.sends[-1] = raw.status
        response = httplib2.Response(raw)
        try:
            content = httplib2._decompressContent(response, raw.read())
        except Exception:
            # The status line is Google's answer, with or without its body.
            conn.close()
            content = b""
        if send and raw.status == 401:
            # The request is made again once the token is refreshed, which
            # takes a while: on a new connection, not on one Google may have
            # closed meanwhile.
            conn.close()
        return response, content


class GmailClient:
    def __init__(self, credentials):
        self._credentials = credentials
        self._service = build("gmail", "v1", credentials=credentials, cache_discovery=False)

    def _once(self, request, watched=_is_send):
        """Runs `request` once over its own transport (`_SendOnce`): its
        answer, the error it raised, and the status of Google's last answer
        to the watched request (None when none came). The error as it is
        when nothing was posted (the connection or a token refresh failed)."""
        once = _SendOnce(watched)
        # One refresh at most: a 401, then the one request with the refreshed
        # token; a second 401 is Google's refusal.
        http = google_auth_httplib2.AuthorizedHttp(self._credentials, http=once,
                                                   max_refresh_attempts=1)
        answer = error = None
        try:
            answer = request.execute(http=http)
        except Exception as exc:
            error = exc
        finally:
            try:
                once.close()
            except OSError:
                pass        # the answer is recorded; closing changes nothing at Google
        if error is not None and not once.sends:
            raise error
        return answer, error, (once.sends[-1] if once.sends else None)

    def _change(self, request, watched, unconfirmed: str) -> None:
        """Runs a delete or a batchModify once. Returns when Google answered
        2xx; raises what Google's 4xx raised (a 404 or a refusal), and
        GoogleWriteUnconfirmed(`unconfirmed`) for anything else that may
        have reached Google: no answer, a 3xx, a 5xx."""
        _, error, last = self._once(request, watched)
        if last is not None and 200 <= last < 300:
            return
        if error is not None and last is not None and 400 <= last < 500:
            raise error
        raise GoogleWriteUnconfirmed(unconfirmed)

    def _send(self, body: dict) -> dict:
        """users.messages.send, posted once. Judged by what the transport
        saw, not by what was raised on the way up: Google's answer to a 200,
        for the caller to find the message id in; the error as it is when
        nothing was posted (the connection or a token refresh failed) or
        when Google answered 4xx (a refusal, also with its body cut off;
        a 401 has been refreshed and tried again by then); and
        GoogleWriteUnconfirmed for anything else that may have reached
        Google: no answer, a 3xx, a 5xx, a 2xx other than 200, or a 200
        whose body could not be read."""
        answer, error, last = self._once(
            self._service.users().messages().send(userId="me", body=body))
        if error is None and last == 200:
            return answer
        if last is not None and 400 <= last < 500:
            raise _translate_error(error) if isinstance(error, HttpError) else error
        raise GoogleWriteUnconfirmed("Google did not confirm whether it sent this email.")

    def get_profile_email(self) -> str:
        """The address this credential actually authorizes."""
        try:
            resp = self._service.users().getProfile(userId="me").execute()
        except HttpError as exc:
            raise _translate_error(exc)
        return resp.get("emailAddress", "")

    # ── Search / Read ──────────────────────────────────────────────────────

    def search_emails(self, query: str, max_results: int = 20,
                      include_spam_trash: bool = False, count_only: bool = False) -> dict:
        """Up to max_results (at most 100) messages and whether more match; or,
        with count_only, the exact number of matching messages (IDs paged to
        the end, nothing read)."""
        msgs = self._service.users().messages()
        if count_only:
            count, token = 0, None
            try:
                while True:
                    kw = {"userId": "me", "q": query, "maxResults": 500,
                          "includeSpamTrash": include_spam_trash}
                    if token:
                        kw["pageToken"] = token
                    resp = msgs.list(**kw).execute()
                    count += len(resp.get("messages", []))
                    token = resp.get("nextPageToken")
                    if not token:
                        return {"count": count}
            except HttpError as exc:
                raise _translate_error(exc)
        max_results = min(max_results, 100)
        try:
            resp = msgs.list(userId="me", q=query, maxResults=max_results,
                             includeSpamTrash=include_spam_trash).execute()
        except HttpError as exc:
            raise _translate_error(exc)
        results = []
        for msg in resp.get("messages", []):
            try:
                detail = msgs.get(
                    userId="me", id=msg["id"], format="metadata",
                    metadataHeaders=["Subject", "From", "Date"]
                ).execute()
            except HttpError as exc:
                raise _translate_error(exc)
            headers = detail.get("payload", {}).get("headers", [])
            results.append({
                "message_id": detail["id"],
                "thread_id": detail["threadId"],
                "subject": _get_header(headers, "Subject") or "(no subject)",
                "from": _get_header(headers, "From") or "(unknown sender)",
                "date": _parse_date(_get_header(headers, "Date")),
                "snippet": detail.get("snippet", ""),
            })
        return {"messages": results, "more": bool(resp.get("nextPageToken"))}

    def _get_message(self, message_id: str) -> dict:
        try:
            return self._service.users().messages().get(
                userId="me", id=message_id, format="full"
            ).execute()
        except HttpError as exc:
            if exc.resp.status == 404:
                raise ValueError(f"Message {message_id} not found or no longer accessible.")
            raise _translate_error(exc)

    def find_attachment(self, message_id: str, attachment_id: str) -> dict:
        """The listed attachment's metadata from a fresh fetch, plus the
        gmail_attachment_id that fetch gives it — the one to download with.
        A Gmail attachmentId from that same response is accepted too.
        An attachment Gmail sent inline has no gmail_attachment_id; its
        content, still encoded, is in inline_data."""
        parts = _attachment_parts(self._get_message(message_id).get("payload", {}))
        for key, part in parts:
            gmail_id = part["body"].get("attachmentId")
            if attachment_id == key or (gmail_id and attachment_id == gmail_id):
                meta = {**_attachment_meta(key, part), "gmail_attachment_id": gmail_id}
                if not gmail_id:
                    data = part["body"].get("data") or ""
                    length = _decoded_length(data)
                    if length is None:
                        raise ValueError(
                            f"Gmail sent the content of attachment {attachment_id} in a form "
                            "that cannot be read; nothing was handed over.")
                    if meta["size_bytes"] and not length:
                        raise ValueError(
                            f"Gmail lists attachment {attachment_id} at {meta['size_bytes']} "
                            "bytes but sent no content for it; nothing was handed over.")
                    # The size checks run before decoding: on what the content
                    # decodes to, when Gmail declares less.
                    meta["size_bytes"] = max(meta["size_bytes"], length)
                    meta["inline_data"] = data
                return meta
        raise ValueError(f"Attachment {attachment_id} not found on message {message_id}.")

    def get_email(self, message_id: str) -> dict:
        detail = self._get_message(message_id)
        headers = detail.get("payload", {}).get("headers", [])
        return {
            "message_id": detail["id"],
            "thread_id": detail["threadId"],
            "headers": {
                "from": _get_header(headers, "From") or "(unknown sender)",
                "to": _get_header(headers, "To"),
                "cc": _get_header(headers, "Cc"),
                "date": _parse_date(_get_header(headers, "Date")),
                "subject": _get_header(headers, "Subject") or "(no subject)",
            },
            **_body_and_links(detail.get("payload", {}), include_html=True),
            "attachments": _extract_attachments(detail.get("payload", {})),
        }

    def get_attachment_data(self, message_id: str, attachment_id: str) -> bytes:
        try:
            resp = self._service.users().messages().attachments().get(
                userId="me", messageId=message_id, id=attachment_id
            ).execute()
        except HttpError as exc:
            raise _translate_error(exc)
        return _decode_bytes(resp.get("data", ""))

    # ── Manage ─────────────────────────────────────────────────────────────

    def _one(self, kind: str):
        """The REST collection for one message or one thread."""
        if kind == "message":
            return self._service.users().messages()
        if kind == "thread":
            return self._service.users().threads()
        raise ValueError(f"kind must be message or thread, not {kind!r}.")

    def _act(self, kind: str, item_id: str, run) -> dict:
        api = self._one(kind)
        try:
            run(api).execute()
        except HttpError as exc:
            if exc.resp.status == 404:
                raise ValueError(f"{kind.capitalize()} {item_id} not found or no "
                                 "longer accessible.")
            raise _translate_error(exc)
        return {"success": True}

    def trash(self, kind: str, item_id: str) -> dict:
        """Move one message or a whole thread to Trash."""
        return self._act(kind, item_id,
                         lambda api: api.trash(userId="me", id=item_id))

    def set_spam(self, kind: str, item_id: str, spam: bool) -> dict:
        """Mark one message or a whole thread as spam, or unmark it. As Google's
        unmark_*_spam, unmarking does not return the mail to the Inbox."""
        body = ({"addLabelIds": ["SPAM"], "removeLabelIds": ["INBOX"]} if spam
                else {"removeLabelIds": ["SPAM"]})
        return self._act(kind, item_id,
                         lambda api: api.modify(userId="me", id=item_id, body=body))

    # ── Labels ─────────────────────────────────────────────────────────────

    def _raw_labels(self) -> list[dict]:
        try:
            return self._service.users().labels().list(userId="me").execute().get("labels", [])
        except HttpError as exc:
            raise _translate_error(exc)

    def resolve_label(self, label: str, labels: list[dict] | None = None) -> dict:
        """A label by ID, else by exact name, else by name ignoring case."""
        if not label or not label.strip():
            raise ValueError("A label name or ID is required.")
        labels = self._raw_labels() if labels is None else labels
        for test in (lambda l: l["id"] == label,
                     lambda l: l["name"] == label,
                     lambda l: l["name"].casefold() == label.casefold()):
            hits = [l for l in labels if test(l)]
            if len(hits) == 1:
                return _label_view(hits[0])
            if len(hits) > 1:
                raise ValueError(f"Label '{label}' is ambiguous: "
                                 + ", ".join(h["name"] for h in hits) + ". Use the label ID.")
        close = difflib.get_close_matches(label, [l["name"] for l in labels], n=5, cutoff=0.5)
        hint = f" Close: {', '.join(close)}." if close else " Call list_labels to see them."
        raise LabelNotFound(f"No label named '{label}'.{hint}")

    def delete_label(self, name: str) -> dict:
        """Deletes the label named exactly `name`: the approval card shows
        `name`, so no ID and no near match (case, Unicode folding) stands in."""
        _refuse_system_label(name)
        labels = self._raw_labels()
        hits = [l for l in labels if l["name"] == name]
        if not hits:
            if any(l["id"] == name for l in labels):
                raise ValueError(f"'{name}' is a label ID; delete_label takes the label's "
                                 "name, as list_labels shows it, so the approval names it.")
            near = [l["name"] for l in labels if l["name"].casefold() == name.casefold()]
            if near:
                raise ValueError(f"No label is named exactly '{name}'; did you mean "
                                 + ", ".join(f"'{n}'" for n in near)
                                 + "? Pass the name exactly as list_labels shows it.")
            return {"deleted": False, "reason": "not found (already deleted?)"}
        target = _label_view(hits[0])
        if target["type"] == "system":
            raise ValueError(f"Label {target['name']} is a system label and cannot be changed by this plugin.")
        try:
            self._change(self._service.users().labels().delete(userId="me", id=target["id"]),
                         _is_delete, LABEL_DELETE_UNCONFIRMED)
        except HttpError as exc:
            if exc.resp.status == 404:
                return {"deleted": False, "reason": "not found (already deleted?)"}
            raise _label_error(exc, name)
        return {"deleted": True, "name": target["name"]}


    # ── Bulk ───────────────────────────────────────────────────────────────

    def _snapshot(self, selector: str, cap: int) -> tuple[list[str], bool]:
        """IDs matching `selector`, up to `cap`, all collected before any change."""
        ids, token = [], None
        msgs = self._service.users().messages()
        try:
            while True:
                kw = {"userId": "me", "q": selector, "maxResults": 500}
                if token:
                    kw["pageToken"] = token
                resp = msgs.list(**kw).execute()
                for m in resp.get("messages", []):
                    if len(ids) == cap:
                        return ids, True
                    ids.append(m["id"])
                token = resp.get("nextPageToken")
                if not token:
                    return ids, False
                if len(ids) == cap:
                    return ids, True
        except HttpError as exc:
            raise _translate_error(exc)

    def apply_to_matching(self, query: str, add_ids: list[str], remove_ids: list[str],
                          needs: list[str], cap: int) -> dict:
        """Select every message matching `query` that still needs a change, then
        apply all the changes at once with batchModify (≤1000 IDs per call),
        each call made once. `processed` counts what Google confirmed; a call
        it refused or did not confirm, or one that failed before reaching it
        (a connection, a token refresh), ends the run with `error`."""
        try:
            ids, more = self._snapshot(hygiene.build_selector(query, needs), cap)
        except ValueError as exc:  # nothing has changed yet
            return {"matched": 0, "processed": 0, "more_remaining": False, "error": str(exc)}
        body = {}
        if add_ids:
            body["addLabelIds"] = list(add_ids)
        if remove_ids:
            body["removeLabelIds"] = list(remove_ids)
        out = {"matched": len(ids), "processed": 0, "more_remaining": more}
        msgs = self._service.users().messages()
        for start in range(0, len(ids), 1000):
            chunk = ids[start:start + 1000]
            try:
                self._change(msgs.batchModify(userId="me", body={"ids": chunk, **body}),
                             _is_batch_modify,
                             BATCH_UNCONFIRMED.format(n=len(ids) - out["processed"]))
            except GoogleWriteUnconfirmed as exc:
                out["error"] = str(exc)
                return out
            except HttpError as exc:
                out["error"] = str(_translate_error(exc))
                return out
            except Exception as exc:
                # Nothing of this batch reached Google, or Google refused it
                # (a refresh refused after a 401): the error as the tool
                # would say it, with what Google confirmed before it.
                out["error"] = str(exc) or type(exc).__name__
                return out
            out["processed"] += len(chunk)
        return out

    def trash_matching(self, query: str, cap: int) -> dict:
        """Trash every message matching `query`, one call per message, stopping at
        the first failure. (A batch HTTP request would send the whole group before
        reporting any failure, and batchModify is not documented to take TRASH.)"""
        ids, more = self._snapshot(hygiene.build_selector(query, []), cap)
        out = {"matched": len(ids), "processed": 0, "more_remaining": more}
        msgs = self._service.users().messages()
        for mid in ids:
            try:
                msgs.trash(userId="me", id=mid).execute()
            except HttpError as exc:
                out["error"] = str(_translate_error(exc))
                return out
            out["processed"] += 1
        return out

    def bulk_manage(self, query: str, action: str, label: str = "", max_messages: int = 500) -> dict:
        valid = {"archive", "trash", "mark_read", "mark_unread", "add_label", "remove_label"}
        if action not in valid:
            raise ValueError(f"Unknown action '{action}'. Valid: {', '.join(sorted(valid))}")
        if not query or not query.strip():
            raise ValueError("A search query is required (use in:inbox to mean the whole inbox).")
        cap = max(1, min(int(max_messages), BULK_CEILING))
        if action == "trash":
            return self.trash_matching(query, cap)
        if action in ("add_label", "remove_label"):
            if not label:
                raise ValueError(f"label is required for action '{action}'.")
            _refuse_system_label(label)
            target = self.resolve_label(label)
            _refuse_system_label(target["id"])
            term = _label_term(target)
            if action == "add_label":
                return self.apply_to_matching(query, [target["id"]], [], [f"-{term}"], cap)
            return self.apply_to_matching(query, [], [target["id"]], [term], cap)
        change = {"archive": ([], ["INBOX"]), "mark_read": ([], ["UNREAD"]),
                  "mark_unread": (["UNREAD"], [])}[action]
        return self.apply_to_matching(query, *change, [hygiene.NEEDS[action]], cap)

    # ── Filters ────────────────────────────────────────────────────────────

    def _raw_filters(self) -> list[dict]:
        try:
            return self._service.users().settings().filters().list(userId="me").execute().get("filter", [])
        except HttpError as exc:
            raise _translate_error(exc)

    def list_filters(self) -> list[dict]:
        names = {l["id"]: l["name"] for l in self._raw_labels()}
        out = []
        for f in self._raw_filters():
            criteria, action = f.get("criteria", {}), dict(f.get("action", {}))
            shown = dict(action)
            for key in ("addLabelIds", "removeLabelIds"):
                if key in shown:
                    shown[key] = [names.get(i, i) for i in shown[key]]
            out.append({"id": f["id"], "description": hygiene.filter_description(criteria, action, names),
                        "criteria": criteria, "action": shown})
        return out

    def delete_filter(self, filter_id: str, description: str) -> dict:
        api = self._service.users().settings().filters()
        try:
            stored = api.get(userId="me", id=filter_id).execute()
        except HttpError as exc:
            if exc.resp.status == 404:
                return {"deleted": False, "reason": "not found"}
            raise _translate_error(exc)
        names = {l["id"]: l["name"] for l in self._raw_labels()}
        actual = hygiene.filter_description(stored.get("criteria", {}), stored.get("action", {}), names)
        if actual != description:
            raise ValueError(f"Filter {filter_id} is '{actual}', not '{description}'. Nothing was "
                             "deleted; call list_filters and pass that filter's description.")
        try:
            self._change(api.delete(userId="me", id=filter_id), _is_delete,
                         FILTER_DELETE_UNCONFIRMED)
        except HttpError as exc:
            if exc.resp.status == 404:
                return {"deleted": False, "reason": "not found"}
            raise _translate_error(exc)
        return {"deleted": True, "description": actual}

    # ── SendAs ─────────────────────────────────────────────────────────────

    def list_send_as(self) -> list[dict]:
        try:
            resp = self._service.users().settings().sendAs().list(userId="me").execute()
        except HttpError as exc:
            raise _translate_error(exc)
        return [
            {
                "send_as_email": alias.get("sendAsEmail", ""),
                "display_name": alias.get("displayName", ""),
                "is_default": alias.get("isDefault", False),
                "is_primary": alias.get("isPrimary", False),
                "reply_to_address": alias.get("replyToAddress", ""),
                "verification_status": alias.get("verificationStatus", ""),
            }
            for alias in resp.get("sendAs", [])
        ]

    # ── Send / Reply ────────────────────────────────────────────────────────

    def send_email(
        self,
        to: list[str] | str,
        subject: str,
        body: str,
        attachments: list[tuple[str, bytes]] | None = None,
        from_address: str = "",
        cc: list[str] | str = "",
        bcc: list[str] | str = "",
    ) -> dict:
        """Send a new email; returns Google's answer, in which the caller
        looks for the message id that confirms it."""
        to, cc, bcc = _joined(to), _joined(cc), _joined(bcc)
        _refuse_header_breaks(to=to, cc=cc, bcc=bcc, from_address=from_address)
        msg = self._build_message(
            to=to,
            subject=subject,
            body=body,
            attachments=attachments or [],
            from_address=from_address,
            cc=cc,
            bcc=bcc,
        )
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        return self._send({"raw": raw})

    def reply_to_message(
        self,
        message_id: str,
        to: list[str] | str,
        body: str,
        attachments: list[tuple[str, bytes]] | None = None,
        from_address: str = "",
        cc: list[str] | str = "",
        bcc: list[str] | str = "",
    ) -> dict:
        """Reply to `message_id`, in its thread, to exactly `to`, `cc` and
        `bcc`: the recipients the user approved. The original message gives
        only the thread, the subject and the Message-ID to answer. Returns
        Google's answer to the send, as `send_email` does."""
        to, cc, bcc = _joined(to), _joined(cc), _joined(bcc)
        _refuse_header_breaks(to=to, cc=cc, bcc=bcc, from_address=from_address)
        # Every recipient is read before Gmail is asked anything.
        for name, value in (("to", to), ("cc", cc), ("bcc", bcc),
                            ("from_address", from_address)):
            if value:
                _parse_address_list(name, value)
        try:
            original = self._service.users().messages().get(
                userId="me", id=message_id, format="metadata",
                metadataHeaders=["Subject", "Message-ID", "References"]
            ).execute()
        except HttpError as exc:
            raise _translate_error(exc)
        h = original.get("payload", {}).get("headers", [])
        subject = _get_header(h, "Subject") or ""
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        msg_id_header = _get_header(h, "Message-ID")
        refs = _get_header(h, "References")
        msg = self._build_message(
            to=to,
            subject=subject,
            body=body,
            attachments=attachments or [],
            from_address=from_address,
            cc=cc,
            bcc=bcc,
        )
        if msg_id_header:
            msg["In-Reply-To"] = msg_id_header
            msg["References"] = f"{refs} {msg_id_header}".strip() if refs else msg_id_header
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        send_body = {"raw": raw}
        if original.get("threadId"):
            send_body["threadId"] = original["threadId"]
        return self._send(send_body)

    def _build_message(
        self,
        body: str,
        attachments: list[tuple[str, bytes]],
        to: str = "",
        subject: str = "",
        from_address: str = "",
        cc: str = "",
        bcc: str = "",
    ):
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        from email.mime.base import MIMEBase
        from email import encoders
        import mimetypes
        to, cc, bcc, from_address = (
            _address_list(name, value) if value else ""
            for name, value in (("to", to), ("cc", cc), ("bcc", bcc),
                                ("from_address", from_address)))
        if attachments:
            msg = MIMEMultipart()
            if to:
                msg["To"] = to
            msg["Subject"] = subject
            if from_address:
                msg["From"] = from_address
            if cc:
                msg["Cc"] = cc
            if bcc:
                # Gmail delivers to the Bcc header's recipients (users.messages.send).
                msg["Bcc"] = bcc
            msg.attach(MIMEText(body, "plain"))
            # (filename, bytes) pairs, already read through a guarded
            # descriptor by the caller — never a path to open here.
            for filename, data in attachments:
                mime_type, _ = mimetypes.guess_type(filename)
                maintype, subtype = (mime_type or "application/octet-stream").split("/", 1)
                part = MIMEBase(maintype, subtype)
                part.set_payload(data)
                encoders.encode_base64(part)
                part.add_header("Content-Disposition", "attachment", filename=filename)
                msg.attach(part)
        else:
            msg = MIMEText(body, "plain")
            if to:
                msg["To"] = to
            msg["Subject"] = subject
            if from_address:
                msg["From"] = from_address
            if cc:
                msg["Cc"] = cc
            if bcc:
                # Gmail delivers to the Bcc header's recipients (users.messages.send).
                msg["Bcc"] = bcc
        return msg
