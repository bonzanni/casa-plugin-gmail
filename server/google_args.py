"""Google's per-argument descriptions for the tools named after Google's
Gmail MCP tools, the shape of a draft attachment, and the shapes of
create_filter's criteria and action.

Generated from Google's tools/list (captured 2026-12-06); whitespace
normalised. Edits: messageFormat states this plugin's default
(FULL_CONTENT) instead of Google's (PLAIN_TEXT); the deprecated `color` of
create_label/update_label is left out; the sending tools leave out what the
plugin does not offer (`attachments`, which it builds from attachment_paths;
send_message's `draftId`; reply's `replyAll`), mark `to` (and send_message's
`subject`) Required as the plugin requires them, and reply's `to` and `cc`
say the reply goes to exactly those recipients.
"""
from typing import Annotated, Literal

from pydantic import BeforeValidator, ConfigDict, Field, with_config
from typing_extensions import Required, TypedDict


class Attachment(TypedDict, total=False):
    """Represents an attachment to be included in an email."""
    content: Annotated[Required[str], Field(description='Required. The base64-encoded content of the attachment.')]
    filename: Annotated[str, Field(description='Optional. The name of the file to be attached, e.g. "invoice.pdf". Email clients show this name to recipients for both regular and inline attachments. If not provided, the attachment may be received with no name.')]
    mimeType: Annotated[str, Field(description='Optional. The field representing a content or media type must use IANA MIME type, https://www.iana.org/assignments/media-types/media-types.xhtml. If not provided, defaults to "application/octet-stream".')]
    inline: Annotated[bool, Field(description='Optional. If `true`, this attachment is handled as inline. An inline attachment is content, such as an image, that is displayed within the body of an HTML email instead of being listed as a separate file for download. To display an inline attachment, add an `img` element to `htmlBody` whose `src` is `cid:attN`, where N is the attachment\'s zero-based position in `attachments`, counting all attachments. For example, if `attachments` contains a PDF followed by an inline PNG, set `src="cid:att1"` on the PNG\'s `img` element. Don\'t reference inline attachments by `filename`. Other images in `htmlBody` are removed. If `false` or absent, defaults to `false`, and it\'s treated as a regular attachment.')]


# create_filter's criteria and action, as Google defines them. FilterCriteria
# is built with the functional form because `from` is a Python keyword. A key
# Google does not define is refused, never dropped (see CriteriaArgument).
FilterCriteria = with_config(ConfigDict(extra="forbid"))(TypedDict("FilterCriteria", {
    'from': Annotated[str, Field(description='Optional. The sender\'s display name or email address. Combining a display name with a bracketed email address (the RFC 5322 "Name" plus angle-bracketed address format) is NOT supported by this tool.')],
    'to': Annotated[str, Field(description='Optional. The recipient\'s display name or email address. Combining a display name with a bracketed email address (the RFC 5322 "Name" plus angle-bracketed address format) is NOT supported by this tool.')],
    'subject': Annotated[str, Field(description="Optional. Case-insensitive phrase found in the message's subject.")],
    'query': Annotated[str, Field(description='Optional. A Gmail search query, in the same syntax as the Gmail search box, that messages must match. Use it only for conditions that the other criteria cannot express, such as boolean `AND` across words (e.g. `hello world` or `hello AND world`), multi-sender or multi-recipient `OR` matching (e.g. `from:(a@example.com OR b@example.com)`), search operators like `filename:`, `list:`, `deliveredto:`, `rfc822msgid:`, `category:`, or `-from:`, exact phrases in double quotes, or cross-field `OR` expressions (e.g. `from:a@example.com OR subject:hello`). For plain keywords that are OR-matched, use `containWords` instead. Mutually exclusive with `containWords` and `doesNotContainWords` (cannot be set together with either field). Can be combined with the other criteria fields (`from`, `to`, `subject`, `hasAttachment`, `size`, and `sizeComparison`), in which case all specified criteria are combined using AND.')],
    'containWords': Annotated[list[str], Field(description='Optional. Words that the message must contain. Cannot be set when `query` is set.')],
    'doesNotContainWords': Annotated[list[str], Field(description='Optional. Words that the message must not contain. Cannot be set when `query` is set.')],
    'hasAttachment': Annotated[bool, Field(description='Optional. Whether the message has any attachment.')],
    'size': Annotated[int, Field(description='Optional. The size of the entire RFC822 message in bytes. Must be specified together with `sizeComparison`.')],
    'sizeComparison': Annotated[Literal["SIZE_COMPARISON_UNSPECIFIED", "SMALLER", "LARGER"], Field(description='Optional. How the message size in bytes should be in relation to the `size` field. Must be specified together with `size`.')],
}, total=False))
FilterCriteria.__doc__ = 'Matching criteria for the filter.'


@with_config(ConfigDict(extra="forbid"))
class FilterAction(TypedDict, total=False):
    """A set of actions to perform on a message."""
    addLabelIds: Annotated[list[str], Field(description="List of label IDs to add to the message (e.g. user label IDs or system labels such as 'STARRED'). Use label IDs, not label names. A filter can add at most one user label and one CATEGORY_* label; use separate filters for more labels.")]
    removeLabelIds: Annotated[list[str], Field(description="List of labels to remove from the message (e.g. 'INBOX' to auto-archive / skip the inbox).")]


# Keys of the Gmail API's filters (list_filters shows them) that Google's
# create_filter does not take, and what to do instead.
_GMAIL_API_KEYS = {
    "negatedQuery": "put the words to leave out in doesNotContainWords, or as -word in query",
    "excludeChats": "Google's filters have no such criterion; leave it out",
    "forward": "a filter here cannot forward mail",
}


def _only_googles_keys(shape, argument: str):
    """Refuse a key `shape` does not define, before anything reaches Google:
    left out silently, a filter (and its backfill of mail already there)
    would match more than was asked."""
    known = shape.__required_keys__ | shape.__optional_keys__

    def check(value):
        if isinstance(value, dict):
            for key in sorted(set(value) - known):
                hint = _GMAIL_API_KEYS.get(key, "it is not one of Google's")
                raise ValueError(
                    f"{argument} cannot take {key!r}: {hint}. {argument} takes "
                    f"{', '.join(sorted(known))}. Nothing was created.")
        return value
    return check


CriteriaArgument = Annotated[FilterCriteria,
                             BeforeValidator(_only_googles_keys(FilterCriteria, "criteria"))]
ActionArgument = Annotated[FilterAction,
                           BeforeValidator(_only_googles_keys(FilterAction, "action"))]

# tool -> argument -> Google's description
ARGUMENTS: dict[str, dict[str, str]] = {
    'search_threads': {
        'includeTrash':
            'Optional. Include threads from TRASH in the results. Defaults to false.',
        'pageSize':
            ('Optional. The maximum number of threads to return. If unspecified, defaults to 20. '
             'The maximum allowed value is 50.'),
        'pageToken':
            ('Optional. Page token to retrieve a specific page of results in the list. Leave empty '
             'to fetch the first page. This is primarily used for pagination to continue fetching '
             'results from where the previous `search_threads` call left off, especially when the '
             'number of threads matching the query exceeds the `pageSize` limit.'),
        'query':
            ('Optional. A query string to filter the threads. Natural language queries must be '
             'pre-converted into Gmail syntax queries to use this tool. If omitted, all threads '
             '(excluding spam and trash by default) are listed. Supported Operators by Category: '
             'Sender & Recipient: - `from:EMAIL` - Sent from a specific person. - `to:EMAIL` - '
             'Sent to a specific person. - `cc:EMAIL` - Specific people in Cc. - `bcc:EMAIL` - '
             'Specific people in Bcc. - `deliveredto:EMAIL` - Delivered to a specific address. - '
             '`list:EMAIL` - From a specific mailing list. Time & Date: - `after:YYYY/MM/DD` / '
             '`newer:YYYY/MM/DD` - Received after a date (evaluates against midnight 00:00:00 of '
             'that day, inclusive). - `before:YYYY/MM/DD` / `older:YYYY/MM/DD` - Received before a '
             'date (evaluates against midnight 00:00:00 of that day, exclusive; excludes that '
             'day). To search through a specific day D (or for a single day D), set `before:` to '
             'the day after (for example, `after:2026/02/01 before:2026/02/02` for Feb 1, or '
             '`after:2026/02/01 before:2026/02/06` for Feb 1-5). - `older_than:DURATION` - Older '
             'than a duration (for example, `1y`, `2d`). - `newer_than:DURATION` - Newer than a '
             'duration. Content: - `subject:WORDS` - Words in the subject line. - `has:TYPE` - Has '
             'specific content types (attachment, drive, youtube, document). - `filename:NAME` - '
             'Attachment with a specific name or type. - `"PHRASE"` - Search for an exact word or '
             'phrase. (for example, `"holiday"`, `"holiday vacation"`). Note: Double quotes '
             'enforce strict contiguous phrase matching. For topic, discussion, or keyword '
             'queries, prefer unquoted keywords (e.g. `partner advertising` instead of `"partner '
             'advertising"`). - `+WORD` - Match a word exactly. (for example, `+holiday`, '
             '`+unicorn`) - `rfc822msgid:ID` - Specific message ID header. - `AROUND N` - Find '
             'words near each other (for example, `holiday AROUND 10 vacation`). Labels & '
             'Categories: - `label:NAME` - Under a specific label, matched by its display name '
             '(the `name` from `list_labels`), for example `label:wins`. Label IDs such as '
             '`Label_123` match nothing. Quote a name that contains spaces (`label:"Board Prep"`) '
             'or replace its spaces and `/` with `-` (`label:board-prep`). - `category:NAME` - In '
             'a category (primary, social, promotions, updates, forums, reservations, purchases). '
             '- `in:LABEL` - Search in specific labels (archive, snoozed, trash, sent, inbox). For '
             'example, `in:trash`, `in:inbox`. Note: Archived and sent messages are included by '
             'default; use `-in:archive` and `-in:sent` to exclude them. Drafts are always '
             'excluded. Use `in:inbox` to restrict search to the inbox only. - `has:userlabels` - '
             'Has any user labels. - `has:nouserlabels` - Does not have any user labels. - '
             '`has:*-star` - Specific star colors (if enabled, for example, `has:yellow-star`). - '
             '`in:sent` - Search in sent messages. - `in:anywhere` - Search across all folders, '
             'including Trash. Emails that are spam, confidential, encrypted, or suspicious are '
             'still filtered out for security. They are usually removed before the search runs and '
             'are then not counted in `omittedContent`, so a missing `omittedContent` does not '
             'mean that nothing was filtered. Status: - `is:STATUS` - Search by status (important, '
             'starred, unread, read, muted). Size: - `size:BYTES` - Specific size in bytes. - '
             '`larger:SIZE` / `smaller:SIZE` - Larger or smaller than a size (for example, `10M` '
             'for 10 MB). Logic & Grouping: - `AND` - Match all criteria (default behavior). - '
             '`OR` or `{ }` - Match one or more criteria (for example, `from:amy OR from:david`, '
             '`{from:amy from:david}`). - `-` (minus) - Exclude criteria (for example, `-movie`). '
             '- `( )` - Group multiple search terms (for example, `subject:(dinner film)`). '
             'Examples: - `subject:Project Update` - `from:user@example.com` - '
             '`to:user2@example.com AND newer_than:7d` - `project proposal has:attachment` - '
             '`is:unread -in:sent` A space or a dash (`-`) separates numbers, while a dot (`.`) is '
             'treated as a decimal. For example, `01.2047-100` is considered two numbers: '
             '`01.2047` and `100`. To search for hyphenated or dotted identifiers (such as order '
             'numbers, tracking IDs, or invoice codes like `INV-12345`), enclose them in double '
             'quotes (e.g., `"INV-12345"` or `"01.2047-100"`) so the dash is not interpreted as a '
             'negation operator and exact phrase matching is preserved. To prevent overly strict '
             'queries, favor concise, keyword-based queries over long subject strings or full '
             'sentences. Avoid copying overly detailed subjects from the user prompt verbatim, as '
             'this often leads to search misses. Instead, extract the most unique keywords (e.g., '
             '`subject:amazon "delivery" OR "order"` instead of `"amazon order"`). Use boolean '
             'operators to broaden your search coverage. Use OR to search for synonyms or multiple '
             'potential senders, and use ( ) for grouping criteria. Note that whitespace between '
             'terms acts as an implicit AND.'),
        'view':
            ('Optional. Controls the fields populated for threads in the thread list. Defaults to '
             '`THREAD_VIEW_MINIMAL`. `THREAD_VIEW_MINIMAL` returns `id`, `snippet`, `subject`, '
             '`sender`, `toRecipients`, `ccRecipients`, `bccRecipients`, `addressDisplayNames`, '
             '`date`, `labelIds`, `viewUrl` (if applicable). `THREAD_VIEW_METADATA_ONLY` returns '
             '`id`, `sender`, `toRecipients`, `ccRecipients`, `bccRecipients`, '
             '`addressDisplayNames`, `date`, `labelIds`, `viewUrl` (if applicable). '
             '`THREAD_VIEW_IDS_ONLY` returns only `id` on each `Thread` without fetching '
             'per-thread message metadata. `THREAD_VIEW_SUMMARY` returns `THREAD_VIEW_MINIMAL` '
             'fields with only the most recent message per thread (`messages` has at most 1 '
             'entry), plus `messageCount` and `viewUrl` on the thread.'),
    },
    'get_message': {
        'messageFormat':
            ('Optional. Specifies the format of the message returned. Here it defaults to '
             '`FULL_CONTENT` (the HTML as sent). `RAW` is only supported for body-only messages '
             'without attachments or non-body MIME parts; use `PLAIN_TEXT` or `FULL_CONTENT` '
             'otherwise.'),
        'messageId':
            'Required. The unique identifier of the message to fetch.',
    },
    'get_thread': {
        'messageFormat':
            ('Optional. Specifies the format of the messages returned within the thread. Here it '
             'defaults to `FULL_CONTENT` (the HTML as sent). Note: `MINIMAL` format returns `id`, '
             '`snippet`, `subject`, `sender`, `toRecipients`, `ccRecipients`, `bccRecipients`, '
             '`addressDisplayNames`, `date`, `labelIds`, `viewUrl` (if applicable). '
             '`METADATA_ONLY` format returns `id`, `sender`, `toRecipients`, `ccRecipients`, '
             '`bccRecipients`, `addressDisplayNames`, `date`, `labelIds`, `viewUrl` (if '
             'applicable). `FULL_CONTENT` returns `id`, `snippet`, `subject`, `sender`, '
             '`toRecipients`, `ccRecipients`, `bccRecipients`, `addressDisplayNames`, `date`, '
             '`labelIds`, `attachmentIds`, `plaintextBody`, `htmlBody`, `attachments`, `viewUrl` '
             '(if applicable). `PLAIN_TEXT` returns `id`, `snippet`, `subject`, `sender`, '
             '`toRecipients`, `ccRecipients`, `bccRecipients`, `addressDisplayNames`, `date`, '
             '`labelIds`, `attachmentIds`, `plaintextBody`, `attachments`, `viewUrl` (if '
             'applicable, without `htmlBody`).'),
        'threadId':
            'Required. The unique identifier of the thread to fetch.',
    },
    'get_draft': {
        'draftId':
            'Required. The unique identifier of the draft to fetch.',
        'messageFormat':
            ('Optional. Specifies the format of the draft returned. Here it defaults to '
             '`FULL_CONTENT` (the HTML as sent). `RAW` is only supported for body-only drafts '
             'without attachments or non-body MIME parts; use `PLAIN_TEXT` or `FULL_CONTENT` '
             'otherwise.'),
    },
    'list_labels': {},
    'create_label': {
        'autoCreateParentLabels':
            ('Optional. Whether to automatically create parent labels for nested labels (separated '
             'by `/`). Defaults to `true`. When set to `true`, missing parent labels in the '
             'hierarchy (e.g., `Projects` and `Projects/Alpha` for `Projects/Alpha/Sprint-1`) are '
             'created automatically. When set to `false`, parent label auto-creation is disabled.'),
        'colorPreset':
            ('Optional. The color preset tile to assign to the new label. Select from predefined '
             'contrast-safe color options (e.g., LABEL_COLOR_PRESET_RED, LABEL_COLOR_PRESET_BLUE, '
             'LABEL_COLOR_PRESET_BLACK, LABEL_COLOR_PRESET_GREEN). If omitted, default label '
             'styling is applied.'),
        'displayName':
            ('Required. The display name of the label to create. Supports nested label hierarchy '
             'using `/` (e.g., `Projects/Alpha/Sprint-1`).'),
        'labelListVisibility':
            ('Optional. The visibility of the label in the label list in the Gmail web interface. '
             'Defaults to `LABEL_SHOW`.'),
        'messageListVisibility':
            ('Optional. The visibility of messages with this label in the message list in the '
             'Gmail web interface. Defaults to `SHOW`.'),
    },
    'update_label': {
        'colorPreset':
            ('Optional. The new color preset tile to assign to the label. Select from predefined '
             'contrast-safe color options (e.g., LABEL_COLOR_PRESET_RED, LABEL_COLOR_PRESET_BLUE, '
             'LABEL_COLOR_PRESET_BLACK, LABEL_COLOR_PRESET_GREEN). If omitted, existing label '
             'color is preserved.'),
        'displayName':
            'Optional. The human-readable display name of the label.',
        'labelId':
            ('Required. The unique identifier of the label to modify. Use the `list_labels` tool '
             'to get the corresponding label id to a display name for user-defined labels.'),
        'labelListVisibility':
            ('Optional. The new visibility of the label in the label list in the Gmail web '
             'interface.'),
        'messageListVisibility':
            ('Optional. The new visibility of messages with this label in the message list in the '
             'Gmail web interface.'),
    },
    'label_message': {
        'labelIds':
            ('Required. The IDs of the labels to add. Can be a system label ID (e.g., `INBOX`, '
             '`STARRED`, `UNREAD`, `IMPORTANT`) or a user-defined label ID. The tool accepts '
             '`labelIds` and not label names. Use the `list_labels` tool to get the corresponding '
             'label id to a display name for user-defined labels.'),
        'messageId':
            'Required. The ID of the message to add the labels to.',
    },
    'unlabel_message': {
        'labelIds':
            ('Required. The IDs of the labels to remove. Can be a system label ID (e.g., `INBOX`, '
             '`TRASH`, `STARRED`, `UNREAD`, `IMPORTANT`) or a user-defined label ID. `SPAM` cannot '
             'be removed with this tool. The tool accepts `labelIds` and not label names. Use the '
             '`list_labels` tool to get the corresponding label id to a display name for '
             'user-defined labels.'),
        'messageId':
            'Required. The ID of the message to remove the labels from.',
    },
    'update_message_labels': {
        'addLabelIds':
            ('Optional. The IDs of the labels to add. Can be a system label ID (e.g., `INBOX`, '
             '`STARRED`, `UNREAD`, `IMPORTANT`) or a user-defined label ID. `TRASH` and `SPAM` '
             'cannot be added with this tool.'),
        'messageId':
            'Required. The ID of the message to modify labels for.',
        'removeLabelIds':
            ('Optional. The IDs of the labels to remove. Can be a system label ID (e.g., `INBOX`, '
             '`STARRED`, `UNREAD`, `IMPORTANT`) or a user-defined label ID. `TRASH` and `SPAM` '
             'cannot be removed with this tool.'),
    },
    'label_thread': {
        'labelIds':
            ('Required. The unique identifiers of the labels to add. Can be a system label ID '
             '(e.g., `INBOX`, `STARRED`, `UNREAD`, `IMPORTANT`) or a user-defined label ID. The '
             'tool accepts `labelIds` and not label names. Use the `list_labels` tool to get the '
             'corresponding label id to a display name for user-defined labels.'),
        'threadId':
            'Required. The unique identifier of the thread to add labels to.',
    },
    'unlabel_thread': {
        'labelIds':
            ('Required. The unique identifiers of the labels to remove. Can be a system label ID '
             '(e.g., `INBOX`, `TRASH`, `STARRED`, `UNREAD`, `IMPORTANT`) or a user-defined label '
             'ID. `SPAM` cannot be removed with this tool. The tool accepts `labelIds` and not '
             'label names. Use the `list_labels` tool to get the corresponding label id to a '
             'display name for user-defined labels.'),
        'threadId':
            'Required. The unique identifier of the thread to remove labels from.',
    },
    'create_draft': {
        'attachments':
            ('Optional. The attachments to include in the email. The combined size of attachments '
             'in the message cannot exceed 25MB. If you need to send files larger than 25MB, '
             'upload the file to Drive first and then insert the Drive link into `body` or '
             '`htmlBody`.'),
        'bcc':
            ('Optional. The blind carbon copy recipients of the email draft. Each string MUST be a '
             'valid plain email address (e.g., "user@example.com").'),
        'body':
            ('Optional. The plain text body content of the email draft. Do NOT format this field '
             'with Markdown (such as headers `#`, bold `**`, bullet points `*`, or tables `|`). If '
             'formatted rich text is desired, use `htmlBody` instead. If `htmlBody` is also '
             'provided, this field is treated as the plain-text alternative.'),
        'cc':
            ('Optional. The carbon copy recipients of the email draft. Each string MUST be a valid '
             'plain email address (e.g., "user@example.com").'),
        'htmlBody':
            ('Optional. The HTML content of the email draft. If provided, this will be used as the '
             'rich-text version of the email. Use this field (with valid HTML tags such as `p`, '
             '`b`, `ul`, `li`, `h1`) whenever rich text formatting is needed.'),
        'includeSignature':
            ("Optional. Whether to append the user's configured Gmail web signature to the draft. "
             'Defaults to false.'),
        'replyToMessageId':
            ('Optional. The ID of the message to reply to. If provided, this will be used as the '
             'reply-to message ID for the email draft, and the `body` and `htmlBody` will be '
             'appended to the original message body.'),
        'subject':
            'Optional. The subject line of the email. Defaults to empty if not provided.',
        'to':
            ('Optional. The primary recipients of the email draft. Each string MUST be a valid '
             'plain email address (e.g., "user@example.com").'),
    },
    'update_draft': {
        'attachments':
            ('Optional. The attachments to include in the email. The combined size of attachments '
             'in the message cannot exceed 25MB. If you need to send files larger than 25MB, '
             'upload the file to Drive first and then insert the Drive link into `body` or '
             '`htmlBody`. If omitted or empty, any existing attachments on the draft will be '
             "removed. This doesn't affect Drive files attached in Gmail (see `body`)."),
        'bcc':
            ('Optional. The blind carbon copy recipients of the email draft. Each string MUST be a '
             'valid plain email address (e.g., "user@example.com"). If omitted or empty, the '
             'existing recipients are preserved.'),
        'body':
            ('Optional. The plain text body content of the email draft. Do NOT format this field '
             'with Markdown (such as headers `#`, bold `**`, bullet points `*`, or tables `|`). If '
             'formatted rich text is desired, use `htmlBody` instead. If `htmlBody` is also '
             'provided, this field is treated as the plain-text alternative. If both `body` and '
             '`htmlBody` are omitted or empty, the existing body is preserved. If `body` is '
             'provided but `htmlBody` is omitted, the body will be updated to plain text and the '
             'existing HTML body will be cleared. Drive files attached in Gmail appear in the '
             'existing body as their Drive links. To keep such a file attached, keep its Drive '
             'link in the new `body` or `htmlBody`; to remove it, remove the link (links within '
             'quoted history are ignored for chip preservation).'),
        'cc':
            ('Optional. The carbon copy recipients of the email draft. Each string MUST be a valid '
             'plain email address (e.g., "user@example.com"). If omitted or empty, the existing '
             'recipients are preserved.'),
        'draftId':
            'Required. The unique identifier of the draft to update.',
        'htmlBody':
            ('Optional. The HTML content of the email draft. If provided, this will be used as the '
             'rich-text version of the email. Use this field (with valid HTML tags such as `p`, '
             '`b`, `ul`, `li`, `h1`) whenever rich text formatting is needed. If both `body` and '
             '`htmlBody` are omitted or empty, the existing body is preserved. If `htmlBody` is '
             'provided but `body` is omitted, the body will be updated to HTML and the existing '
             'plain text body will be cleared. Drive files attached in Gmail are kept only if '
             'their Drive links are kept (see `body`).'),
        'subject':
            ('Optional. The subject line of the email. If omitted or empty, the existing subject '
             'is preserved.'),
        'to':
            ('Optional. The primary recipients of the email draft. Each string MUST be a valid '
             'plain email address (e.g., "user@example.com"). If omitted or empty, the existing '
             'recipients are preserved.'),
    },
    'list_drafts': {
        'pageSize':
            ('Optional. The maximum number of drafts to return. If unspecified, defaults to 20. '
             'The maximum allowed value is 50.'),
        'pageToken':
            ('Optional. A token received from a previous `list_drafts` call to retrieve the next '
             'page of results. Leave empty to fetch the first page. This is primarily used for '
             'pagination to continue fetching results from where the previous `list_drafts` call '
             'left off, especially when the number of drafts matching the query exceeds the '
             '`pageSize` limit.'),
        'query':
            ('Optional. A query string to filter the drafts. Natural language queries must be '
             'pre-converted into Gmail compatible syntax queries to use this tool. If omitted, all '
             'drafts (excluding spam and trash by default) are listed. The tool inherently only '
             'searches for drafts. Supported Operators by Category: Sender & Recipient: - '
             '`from:EMAIL` - Sent from a specific person. - `to:EMAIL` - Sent to a specific '
             'person. - `cc:EMAIL` - Specific people in Cc. - `bcc:EMAIL` - Specific people in '
             'Bcc. - `deliveredto:EMAIL` - Delivered to a specific address. - `list:EMAIL` - From '
             'a specific mailing list. Time & Date: - `after:YYYY/MM/DD` / `newer:YYYY/MM/DD` - '
             'Received after a date (evaluates against midnight 00:00:00 of that day, inclusive). '
             '- `before:YYYY/MM/DD` / `older:YYYY/MM/DD` - Received before a date (evaluates '
             'against midnight 00:00:00 of that day, exclusive; excludes that day). To search '
             'through a specific day D (or for a single day D), set `before:` to the day after '
             '(for example, `after:2026/02/01 before:2026/02/02` for Feb 1, or `after:2026/02/01 '
             'before:2026/02/06` for Feb 1-5). - `older_than:DURATION` - Older than a duration '
             '(for example, `1y`, `2d`). - `newer_than:DURATION` - Newer than a duration. Content: '
             '- `subject:WORDS` - Words in the subject line. - `has:TYPE` - Has specific content '
             'types (attachment, drive, youtube, document). - `filename:NAME` - Attachment with a '
             'specific name or type. - `"PHRASE"` - Search for an exact word or phrase. (for '
             'example, `"holiday"`, `"holiday vacation"`). - `+WORD` - Match a word exactly. (for '
             'example, `+holiday`, `+unicorn`) - `rfc822msgid:ID` - Specific message ID header. - '
             '`AROUND N` - Find words near each other (for example, `holiday AROUND 10 vacation`). '
             'Labels & Categories: - `label:NAME` - Under a specific label, matched by its display '
             'name (the `name` from `list_labels`), for example `label:wins`. Label IDs such as '
             '`Label_123` match nothing. Quote a name that contains spaces (`label:"Board Prep"`) '
             'or replace its spaces and `/` with `-` (`label:board-prep`). - `category:NAME` - In '
             'a category (primary, social, promotions, updates, forums, reservations, purchases). '
             '- `has:userlabels` - Has any user labels. - `has:nouserlabels` - Does not have any '
             'user labels. - `has:*-star` - Specific star colors (if enabled, for example, '
             '`has:yellow-star`). Status: - `is:STATUS` - Search by status (important, starred, '
             'unread, read, muted). Size: - `size:BYTES` - Specific size in bytes. - `larger:SIZE` '
             '/ `smaller:SIZE` - Larger or smaller than a size (for example, `10M` for 10 MB). '
             'Logic & Grouping: - `AND` - Match all criteria (default behavior). - `OR` or `{ }` - '
             'Match one or more criteria (for example, `from:amy OR from:david`, `{from:amy '
             'from:david}`). - `-` (minus) - Exclude criteria (for example, `-movie`). - `( )` - '
             'Group multiple search terms (for example, `subject:(dinner film)`). Examples: - '
             '`subject:Project Update` - `from:gduser1@workspacesamples.dev` - '
             '`to:gduser2@workspacesamples.dev AND newer_than:7d` - `project proposal '
             'has:attachment` - `is:unread` A space or a dash (`-`) separates numbers, while a dot '
             '(`.`) is treated as a decimal. For example, `01.2047-100` is considered two numbers: '
             '`01.2047` and `100`. To search for hyphenated or dotted identifiers (such as order '
             'numbers, tracking IDs, or invoice codes like `INV-12345`), enclose them in double '
             'quotes (e.g., `"INV-12345"` or `"01.2047-100"`) so the dash is not interpreted as a '
             'negation operator and exact phrase matching is preserved. Note: To retrieve all '
             'drafts matching the query, paginate by passing the returned `nextPageToken` in '
             '`pageToken` until `nextPageToken` is absent. A page may return an empty `drafts` '
             'list while `nextPageToken` is still present if matching drafts were omitted by '
             'security or policy filters.'),
        'view':
            ('Optional. Controls the fields populated for drafts in the draft list. Defaults to '
             'returning metadata only (`id`, `threadId`, `toRecipients`, `ccRecipients`, '
             '`bccRecipients`, `date`). Set to `DRAFT_VIEW_FULL` to include `subject` and '
             '`plaintextBody` content.'),
    },
    'untrash_message': {
        'messageId':
            'Required. The ID of the message to remove from Trash.',
    },
    'untrash_thread': {
        'threadId':
            'Required. The ID of the thread to remove from Trash.',
    },
    'trash_message': {
        'messageId':
            'Required. The ID of the message to move to Trash.',
    },
    'trash_thread': {
        'threadId':
            'Required. The ID of the thread to move to Trash.',
    },
    'mark_message_spam': {
        'messageId':
            'Required. The ID of the message to mark as Spam.',
    },
    'mark_thread_spam': {
        'threadId':
            'Required. The ID of the thread to mark as Spam.',
    },
    'unmark_message_spam': {
        'messageId':
            'Required. The ID of the message to unmark as Spam.',
    },
    'unmark_thread_spam': {
        'threadId':
            'Required. The ID of the thread to unmark as Spam.',
    },
    'create_filter': {
        'criteria': 'Required. The criteria for matching messages.',
        'action': 'Required. The action to perform on matching messages.',
    },
    'send_message': {
        'bcc':
            ('Optional. The blind carbon copy recipients of the email. Each string MUST be a valid'
             ' plain email address (e.g., "user@example.com").'),
        'body':
            ('Optional. The plain text body content of the email. Do NOT format this field with '
             'Markdown (such as headers `#`, bold `**`, bullet points `*`, or tables `|`). If '
             'formatted rich text is desired, use `htmlBody` instead. If `htmlBody` is also '
             'provided, this field is treated as the plain-text alternative.'),
        'cc':
            ('Optional. The carbon copy recipients of the email. Each string MUST be a valid plain'
             ' email address (e.g., "user@example.com").'),
        'htmlBody':
            ('Optional. The HTML content of the email. If provided, this will be used as the '
             'rich-text version of the email. Use this field (with valid HTML tags such as `p`, '
             '`b`, `ul`, `li`, `h1`) whenever rich text formatting is needed.'),
        'includeSignature':
            ("Optional. Whether to append the user's configured Gmail web signature to the email. "
             'Defaults to false.'),
        'replyThreadId':
            ('Optional. The unique identifier of the thread to send this message in. If provided, '
             'the sent message will be threaded under the specified thread. Compatible with all '
             'scopes including send-only (gmail.send).'),
        'replyToMessageId':
            ('Optional. The unique identifier of the message to reply to. If provided, this '
             'message will be threaded in reply to the specified message. Note: Resolving a '
             "message by ID requires read permissions (e.g., 'gmail.modify' or 'gmail.compose'). "
             "If the caller only has send-only permissions ('gmail.send'), use `replyThreadId` "
             'instead.'),
        'subject':
            'Required. The subject line of the email.',
        'to':
            ('Required. The primary recipients of the email. Each string MUST be a valid plain '
             'email address (e.g., "user@example.com").'),
    },
    'reply': {
        'bcc':
            ('Optional. The blind carbon copy recipients of the email reply. Each string MUST be a'
             ' valid plain email address (e.g., "user@example.com").'),
        'body':
            ('Optional. The plain text body content of the reply. Do NOT format this field with '
             'Markdown (such as headers `#`, bold `**`, bullet points `*`, or tables `|`). If '
             'formatted rich text is desired, use `htmlBody` instead. If `htmlBody` is also '
             'provided, this field is treated as the plain-text alternative. If `htmlBody` is not '
             'provided, then `body` is required.'),
        'cc':
            ('Optional. The carbon copy recipients of the email reply; the reply is copied to '
             'exactly these, and to no one when empty. Each string MUST be a valid plain email '
             'address (e.g., "user@example.com").'),
        'htmlBody':
            ('Optional. The HTML content of the reply. If provided, this will be used as the '
             'rich-text version of the email. Use this field (with valid HTML tags such as `p`, '
             '`b`, `ul`, `li`, `h1`) whenever rich text formatting is needed. If `body` is not '
             'provided, then `htmlBody` is required.'),
        'includeSignature':
            ("Optional. Whether to append the user's configured Gmail web signature to the reply. "
             'Defaults to false.'),
        'messageId':
            ('Required. The unique identifier of the message to reply to. If you want to reply to '
             'an existing thread, first retrieve the thread via `get_thread` to find the '
             '`messageId` of the last message in the thread. Pass that `messageId` here to ensure '
             'proper threading.'),
        'to':
            ("Required. The primary recipients of the email reply; Google's default reply "
             'recipients are never used. Each string MUST be a valid plain email address (e.g., '
             '"user@example.com").'),
    },
    'forward': {
        'bcc':
            ('Optional. The blind carbon copy recipients of the email. Each string MUST be a valid'
             ' plain email address (e.g., "user@example.com").'),
        'cc':
            ('Optional. The carbon copy recipients of the email. Each string MUST be a valid plain'
             ' email address (e.g., "user@example.com").'),
        'forwardText':
            ('Optional. Plain text comments to add before the forwarded message. Do NOT format '
             'this field with Markdown (such as headers `#`, bold `**`, bullet points `*`, or '
             'tables `|`). If formatted rich text is desired, use `htmlBody` instead. If '
             '`htmlBody` is also provided, this field is treated as the plain-text alternative.'),
        'htmlBody':
            ('Optional. The HTML content of the comments to add before the forwarded message. If '
             'provided, this will be used as the rich-text version of the forward comments. Use '
             'this field (with valid HTML tags such as `p`, `b`, `ul`, `li`, `h1`) whenever rich '
             'text formatting is needed.'),
        'includeSignature':
            ("Optional. Whether to append the user's configured Gmail web signature to the "
             'forwarded message. Defaults to false.'),
        'messageId':
            ('Required. The unique identifier of the message to forward. A specific `messageId` is'
             ' required to forward, which can be obtained by retrieving the thread via '
             '`get_thread`.'),
        'to':
            ('Required. The primary recipients of the email. Each string MUST be a valid plain '
             'email address (e.g., "user@example.com").'),
    },
}
