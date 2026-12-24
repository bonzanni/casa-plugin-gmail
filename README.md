# casa-plugin-gmail

Gives the agent (casa's resident assistant) full Gmail access on the user's behalf via per-user OAuth 2.0. Most tools run through Google's hosted Gmail MCP server; a few stay on the Gmail API (see *What still uses the Gmail API*). Authorization runs through casa's authorization-callback facility: the user opens a link, grants access in the browser, and casa delivers the result back to the agent automatically — nothing is copied and pasted between browser and chat. The refresh token is persisted inside the plugin's data directory (`CLAUDE_PLUGIN_DATA`). No service account, no domain-wide delegation, no gcloud, no ADC.

## Prerequisites

- Google Cloud project with the **Gmail API** and the **Gmail MCP API** enabled
- An OAuth 2.0 client of type **Web application** — not Desktop app (see below). The consent screen's **user type** depends on your account, and only one of the two is ever selectable: see Step 2.
- A casa deployment with `public_url` set to a public `https://` origin, and the plugin assigned to an agent that can reach it (Step 3)
- **Casa 0.397.0 or later.** An older Casa either refuses this plugin's manifest, lacks the sign-in link delivery, the two-choice erase at uninstall, the `read` profile described below, the delivery of an attachment into the chat or the chat kind for Word, Excel and PowerPoint files, or does not record for every sign-in link when it was made. A sign-in whose link has no such time is not connected (see Troubleshooting).
- **An `amd64` Home Assistant host.** `server/vendor/` holds compiled modules for CPython 3.11 on linux x86_64 only, so on `aarch64` the plugin's server cannot start (see License).

### Why the OAuth client must be a Web application client

Casa's callback facility publishes a real, public `https://` redirect URI for this plugin and expects Google to redirect the user's browser straight to it. A **Desktop app** OAuth client only accepts loopback redirect URIs (`http://localhost:...`) or custom URI schemes — it cannot be configured with a public `https://` redirect URI at all, so it cannot work with this flow. The client **must** be created as **Web application** type.

## Setup

Setup spans two systems: the Google Cloud project (OAuth client) and the casa deployment (public URL, plugin install, consent, env vars). Both are required — skipping either leaves authorization stuck.

### 1. Enable two APIs

1. Go to [console.cloud.google.com](https://console.cloud.google.com) and select the project that holds the OAuth client
2. Navigate to **APIs & Services → Library**
3. Search for "Gmail API" (`gmail.googleapis.com`) and click **Enable**
4. Search for "Gmail MCP API" (`gmailmcp.googleapis.com`) and click **Enable**. This is Google's hosted Gmail MCP server; without it its tools fail.

### 2. Create a Web application OAuth client

1. Navigate to **[console.cloud.google.com/auth/clients](https://console.cloud.google.com/auth/clients)** — this page replaced the old "APIs & Services → Credentials" location.
2. Click **Create client**.
3. Application type: **Web application** — name it e.g. `casa-gmail`. Do **not** choose Desktop app; see above for why.
4. Leave **Authorized JavaScript origins** empty — this is not a browser-side (implicit/PKCE-in-browser) flow, and this field rejects paths anyway, so it cannot hold a callback URL.
5. Leave **Authorized redirect URIs** empty for now — you'll come back and fill it in during Step 3, once casa has told you the exact value to use.
6. Tick **Use this client for an AI-powered agent**. Without it Google's Gmail MCP server answers every call with `401 invalid_token`.
7. Click **Create**, then note the **Client ID** and **Client Secret** shown in the dialog.

> If prompted to configure an OAuth consent screen first, fill in the app name and add the four Gmail scopes listed below. **User type** (called **Audience** in the current *Google Auth Platform* console): **Internal** is offered *only* inside a Google Workspace organization, needs no Google verification, and is free of the expiry problem described below; a personal Gmail account cannot select it and must use **External**. Neither choice changes the client type — it must still be **Web application**.

**Scopes needed** (add exactly these four on the consent screen — **Data Access** in the current console):
```
https://www.googleapis.com/auth/gmail.modify
https://www.googleapis.com/auth/gmail.compose
https://www.googleapis.com/auth/gmail.send
https://www.googleapis.com/auth/gmail.settings.basic
```
`gmail.compose` is required by Google's Gmail MCP server for drafts. Do not add `https://mail.google.com/` (full access, including permanent delete): no tool needs it. Declaring the scopes on that page only makes the listing match what the plugin asks for at sign-in; it does not limit what an unverified app can request.

#### External apps: publish, or the connection expires every 7 days

This is the one setup decision that breaks the plugin *later* rather than immediately, so it is worth getting right now. It does not apply to **Internal** (Workspace) apps.

An **External** app whose publishing status is **Testing** is issued refresh tokens that expire after **7 days**. Google's wording: *"A Google Cloud Platform project with an OAuth consent screen configured for an external user type and a publishing status of "Testing" is issued a refresh token expiring in 7 days, unless the only OAuth scopes requested are a subset of name, email address, and user profile"* ([OAuth 2.0 docs](https://developers.google.com/identity/protocols/oauth2), *Refresh token expiration*). Gmail scopes are not in that subset, and adding your own address under **Test users** does not exempt you — the limit applies to test users, including the project owner. In practice the plugin would lose Gmail access roughly weekly, each time needing a fresh authorization through `setup_gmail`, which defeats the point of persisting a refresh token at all.

**So set the publishing status to "In production"** (**Google Auth Platform → Audience → Publish app**). That, and nothing else, is what removes the 7-day expiry. Publishing does **not** require passing Google verification first, and for a personal single-user install you should not attempt verification:

- **What unverified production costs you.** `gmail.modify`, `gmail.compose` and `gmail.settings.basic` are **restricted** scopes and `gmail.send` is **sensitive**, so until the app is verified the consent screen shows *"Google hasn't verified this app"* and you must click **Advanced → Go to … (unsafe)** to continue. The project is also capped at 100 users for its lifetime. Google allows this explicitly for personal use: *"If the app is for your personal use (fewer than 100 users), you and your limited number of users can continue using the app without going through verification"* ([Exceptions to verification requirements](https://support.google.com/cloud/answer/13464323)). Refresh tokens issued this way do not carry the Testing 7-day expiry.
- **What verification would cost you.** Restricted-scope verification is a ~6-week review and requires an annual third-party [CASA security assessment](https://support.google.com/cloud/answer/13465431), arranged and paid for directly with an assessor. That is a real project, not a formality — and it is unnecessary for one inbox.

Refresh tokens can still be invalidated for the ordinary reasons in any publishing status: you revoke access, the token goes six months unused, or (with Gmail scopes) the account password changes.

#### Google Workspace: let the assistant read mail from outside senders

This applies only to Workspace domains. In the Admin console (**Agents → Agent access management → Settings → User review for external agents**), agents using Google's MCP servers are subject to a user-review policy. With Google's defaults (**External data access** = *Require user approval*), reading mail from an outside sender asks for confirmation, and searches may leave such threads out of the result (the plugin says how many). The plugin handles both: it never answers Google's question itself, and instead gives the agent `allow_reading` and `allow_reading_always`, which ask you in Casa first. If you would rather not be asked, set **External data access** to **Allow**, scoped to an organizational unit or group that holds only the users concerned. Leave the two *collaboration* categories on *Require user approval*: sending, replying and forwarding then ask Google as well, and the plugin answers only after your approval in Casa.

**Personal @gmail.com accounts are untested.** Whether Google asks or leaves content out there is not known; the plugin is verified on a Workspace account only.

### 3. Configure the casa deployment

This is where most setup failures happen. You do most of it by asking the assistant in chat; it opens a configurator task that does the installing and reports back.

1. **Set casa's `public_url`** to a clean `https://` origin: scheme + host only — no path, no trailing slash, no IP literal, no userinfo (e.g. `https://<your-casa-public-url>`, not `https://<your-casa-public-url>/`, not `https://1.2.3.4`, not `https://user@<your-casa-public-url>`). Casa needs this to construct a real, reachable redirect URI for the plugin. That origin must also forward `/callback/` to Casa's external API port (`18065/tcp`), which is not published by default: see *Plugin authorization callbacks* in Casa's documentation.
2. **Ask the assistant to install the plugin,** for example: *"Install the Gmail plugin from bonzanni/casa-plugin-gmail for the assistant."* The configurator installs the latest release and gives the plugin its assigned role, which is what tells Casa where to deliver the callback result. Assign it with full access here; the `read` profile (see Tools) cannot run sign-in setup.
3. **Give the plugin `GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET` and `GMAIL_USER_EMAIL`.** `GMAIL_USER_EMAIL` is the user's Gmail address (e.g. `operator@example.com`); spaces around it are ignored, and the plugin stores and reports it in lower case. The easy way: before Step 3.2, create a 1Password item in Casa's default vault with `gmail` in its title and fields labelled `client id`, `client secret` and `email`. The configurator finds it during the install and wires the three variables. It does not ask you for a secret's value in chat: anything it cannot find stays unwired and it tells you which, and you can then point it at the 1Password reference, or tell it you want a literal value set. Until all three resolve, Casa withholds the plugin, so no agent has its tools, and the setup run waits.
4. **Approve casa's callback-consent DM.** It arrives during the install and stays answerable for ten minutes; if you miss it, ask the assistant to send it again. Casa asks for explicit consent before it will spool authorization results for this plugin; until approved, the callback route stays closed.

   Approving also releases the setup run: the plugin declares `setup_gmail`, and casa runs it itself once the consent is approved and the three variables from Step 3.3 resolve, in whichever order those happen. Approving publishes casa's redirect URI as well, which is what makes Step 3.5 possible. Casa will post the sign-in link in your chat with the agent shortly after — **finish Step 3.5 before opening it**, or Google will answer `redirect_uri_mismatch`. The link stays valid for 30 minutes, which is ample.
5. **Register casa's authoritative redirect URI** — the *exact* string — in the OAuth client's **Authorized redirect URIs** (the field you left empty in Step 2). This step comes after consent because it has to: casa publishes a plugin's redirect URI only once its callback is *routed*, and an unapproved callback is never routed — before Step 3.4 the value does not exist to be read. Never construct it yourself from the plugin's name either: a scoped install has a different effective name than the plugin's base name, and Google matches the redirect URI byte-for-byte. Read it from one of these instead:
   - **Preferred:** ask the agent to connect Gmail and tell you the redirect URI (it calls `setup_gmail`) — the tool returns a `redirect_uri` field. Ask for it by name: the automatic run reports in one short line that may leave it out. The plugin reads that value straight out of casa's callback index, so it is the same value casa will actually use. Requires the three variables from Step 3.3 to be set and the plugin's server to be running; the sign-in link it hands to casa will report `redirect_uri_mismatch` until you finish this step, which is expected. Asking again while a link is out makes a fresh one, which carries the same `redirect_uri`; the newest link is the one to open.
   - **From a shell inside Casa's container,** without a running server and without having to know the effective name:
     ```
     grep -o '"redirect_uri":[^,}]*' /data/callbacks/*/ready.json
     ```

#### What breaks if a step above is skipped

Casa closes an authorization-callback route for exactly five reasons. The plugin cannot distinguish between them and reports all five as the same generic error, so use this table to diagnose from context instead:

| Casa reason code | Which step was skipped | How it presents |
|---|---|---|
| `callback_base_url_invalid` | `public_url` (Step 3.1) missing or not a clean `https://` origin | The callback route never becomes usable; the redirect URI in `ready.json` is missing or unusable |
| `callback_no_target` | Plugin has no reachable assigned role (Step 3.2) | The callback stays dark and **no consent DM is ever sent** — indistinguishable from casa simply not having gotten to it yet; if you've waited and there's still no DM, check the plugin's role assignment |
| `callback_pending_ack` | Consent DM not approved (Step 3.4) | Authorization result cannot be delivered until you approve the DM |
| `callback_invalid` | Nothing you skipped: the plugin's `casa.callbacks` declaration could not be read | The route stays closed; update the plugin, and report it if the latest release shows this |
| `callback_spool_error` | Casa-side failure writing the spooled result | Transient; run `setup_gmail` again |

### 4. Run the authorization flow

1. **Wait for the link — you should not have to ask for it.** Once the consent DM in Step 3.4 is approved and the variables resolve, casa dispatches `setup_gmail` automatically, and casa posts the sign-in link in your chat with the agent without being asked — a "Sign in with Google" link naming its real destination, never inside a task topic. The agent never sees or writes the link itself. This is the normal path; the plugin declares the tool for exactly this purpose.
2. **Open the link in a real browser — do not tap it inside the chat client.** Tapping a link in a chat app usually opens it in that app's built-in (embedded) browser, and **Google refuses to run OAuth sign-in in an embedded browser**. When that happens Google shows a generic "Something went wrong" page *after* you sign in, never reaches the consent screen, and never redirects — so casa sees nothing at all and the flow just stops. Long-press the link and choose *Open in Chrome* / *Open in Safari* (or copy it into a browser). This is Google's policy and the plugin cannot see which browser is used, so it cannot detect or work around it — opening the link correctly is the only fix.
3. Sign in as the Gmail account being connected and grant access. The browser then shows "Response received" — nothing more happens there, and nothing needs to be copied back.
4. Casa delivers the result to the agent, which calls `gmail_auth_collect` and reports the outcome in chat. Success, denial, and a stale/replayed link all show the same neutral browser page, so **chat is the only place you learn whether it actually worked** — read what the agent reports, don't assume from the browser page alone.

**If no link arrives within about two minutes of completing Steps 3.3 and 3.4,** ask the assistant why the Gmail plugin is not working: it can read what the plugin is waiting for. Once the plugin's tools are available, ask the agent to connect Gmail and it will call `setup_gmail` itself — the manual fallback, and the route to use for any later re-authorization. Whenever Gmail is not connected this hands a fresh link to casa, which posts it, so a link message that went missing is replaced by asking again. A setup run that never reached the tool is retried a few times, then casa tells you to run it by hand. Three causes account for nearly all missing links:

- **The plugin's MCP server is not running or not healthy** — most often a variable from Step 3.3 is still unwired, so casa is withholding the plugin. Check the plugin's health in casa and its server log.
- **The consent DM was never approved** (`callback_pending_ack`). An expired DM counts as declined until it is sent again.
- **The plugin has no reachable assigned role** (`callback_no_target`) — in which case no consent DM is ever sent either.

See the reason-code table in Step 3. Re-running `setup_gmail` will not leave you with two live sign-ins: if Gmail is already connected it reports the account and makes no link. That holds across sessions too: before it makes a link it takes the sign-in lock and reads the stored sign-in once more, so a sign-in another session completed in the meantime gets no link over it, and the answer is that sign-in's. While another session holds that lock (it is finishing a sign-in or an erase) setup waits up to 20 seconds, then answers `retry_later` and makes no link. When Gmail is not connected, every `setup_gmail` makes a fresh link, also while an earlier one is still unused, and casa may run the setup tool more than once, so two link messages can reach the chat. Open the newest: a sign-in made through an older link never replaces one made through a newer link, and once the newer one has connected an older link is discarded. `setup_gmail` is the only tool that makes a link (a non-setup tool cannot hand a link to the operator under casa's result contract).

If `setup_gmail` returns a `redirect_uri` that doesn't match what's registered on the OAuth client, Google will show `redirect_uri_mismatch` instead of the consent screen — re-check Step 3.5 above; the value must match `ready.json` exactly, byte-for-byte.

### Rotating credentials

- **Changing `GMAIL_USER_EMAIL`** invalidates the stored credential by design: when it loads the stored credential, the plugin refuses to serve an inbox that doesn't match the configured email, so a stored token for the old address is treated as unusable. After changing this value, start a **new session** so the plugin's server reads it, then re-run the authorization flow (Step 4). A session started before the change keeps the old address and leaves the new address's sign-in alone: every Gmail tool and `setup_gmail` name the address the stored sign-in was made for (see Troubleshooting).
- **Rotating the OAuth client** (new Client ID/Secret) requires exactly one re-authorization — update `GMAIL_CLIENT_ID` / `GMAIL_CLIENT_SECRET` in casa's plugin env, then restart every casa session that uses Gmail: a session still running with the old client cannot use the new client's sign-in. Each session's server reads the values once at startup, so a **new session** picks them up (a full plugin restart also works). Then run `setup_gmail` again. Rotating only the **secret** of the same client does not: a refresh token is tied to the client ID, so once the new secret is in place the existing connection resumes untouched. Between the rotation and the update the plugin reports a configuration problem rather than a revoked connection, and keeps the credential — see Troubleshooting. A session that started before a change of client ID leaves a sign-in made with the new client as it is: it neither refreshes nor deletes it, and every Gmail tool and `setup_gmail` say so.

### Updating an already-connected install

Updating the plugin on a working system does not disturb the connection, and does not need a re-authorization; the update to 0.19.0 is the one exception (below). The refresh token is kept in `CLAUDE_PLUGIN_DATA`, which is casa's persistent plugin-data directory for a role-assigned plugin — the update replaces the plugin artifact, and the credential is not in it. This plugin also declares a callback and **no triggers**, so an update re-mints no per-trigger secret that could reach the stored grant (a callback declaration carries no secret at all, and its consent ack survives an update that leaves `casa.callbacks` unchanged).

Casa also runs `setup_gmail` after an update. On an install whose stored sign-in carries all four permissions it answers `already_connected` with the connected account and makes no link, so that line is your confirmation. You can ask the agent to run it at any time; it is argument-free and changes nothing when there is nothing to change.

#### Updating to 0.21.3

**No new sign-in is needed when it replaces 0.19.0 or later, and nothing on disk changes**: the sign-in files, the sent log and saved attachments are read as they were written. An install on a version before 0.21.0 also follows *Updating to 0.21.0* below. A session that already runs 0.21.2 keeps the code it started with until it ends, and until then does not check `from_address`.

What 0.21.3 does differently, all for `send_message` and `reply` with a `from_address`:

- **A `from_address` the account cannot send from is refused before anything is sent.** The plugin reads the account's send-as list at each such send. An address that is not in it, or is still waiting for verification (`pending`), is refused: "… cannot be used as sender (from_address); nothing was sent. The addresses that can: …. To add or confirm one: Gmail, Settings, Accounts, "Send mail as"." Before, Gmail sent the email from the account's default address, and the tool reported it sent without saying so. The primary address and every verified alias work as before, in any letter case, with or without a display name; a value that names more than one address is refused.
- **When the list cannot be read, the send is refused too**: "The sender (from_address) could not be checked (…); nothing was sent. Try again in a moment."
- **A refused send leaves its `request_id` free**: nothing is recorded, so the corrected email can be sent under it. The sent log answers first: a send already made under the same `request_id`, with the same recipients and subject (for a reply, to the same message), still answers `already_sent`, and a `request_id` whose send Google did not confirm is still refused as that, whatever the `from_address`.
- **The description of `list_send_as` says that the primary address can be used**, although it has no `verification_status`.

A send without `from_address` is unchanged, and does not read the list. The sent log, the locks and the erase are unchanged.

#### Updating to 0.21.2

**No new sign-in is needed when it replaces 0.19.0 or later, and nothing on disk changes**: the sign-in files, the sent log and saved attachments are read as they were written. An install on a version before 0.21.0 also follows *Updating to 0.21.0* below. A session that already runs 0.21.1 keeps the code it started with until it ends; nothing in this update depends on every session running 0.21.2.

What 0.21.2 does differently, all in how the Gmail API's answer to a delete or a bulk label change is judged:

- **`delete_label` and `delete_filter` make their delete once, and report Google's answer to it.** The one exception is a 401: Google refused the token, so it is refreshed and the delete made once more, and a second 401 is Google's refusal (one refresh at most; before, two). Before, the Gmail API's transport sent the delete a second time when the connection dropped before Google's answer began; when Google had run the first, the second got "not found", and the tool answered `deleted: false` ("not found (already deleted?)" or "not found") for a delete it had made. Now a 2xx is `deleted: true` and a 404 is "not found", as before; no answer, a dropped connection, a redirect or a 5xx is a tool error: "Google did not confirm whether it deleted the label; check list_labels before trying again." (`delete_filter`: "Google did not confirm whether it deleted the filter; check list_filters before trying again."). Before, a 5xx was reported as Google's error, for example "Gmail API error 503: …".
- **The label changes of `create_filter` with `apply_to_existing` and of `bulk_manage` count only what Google confirmed.** Each batch of up to 1000 messages is sent once, with the same exception for a 401 (one refresh, then the batch once more). A batch whose answer is lost, is a redirect or is a 5xx ends the run: `processed` counts the messages of the batches Google confirmed, and `error` is "Google did not confirm whether it changed the other … messages; check the current state before making the change again.", the number being the messages of that batch and of those not sent after it. Before, a batch Google had applied but answered with a 5xx was not counted in `processed`, and a batch whose answer was lost was sent again. A token refresh Google refuses, or a connection that cannot be opened, while a batch is being sent also ends the run with `processed` and the error; before, it took the counts with it, and `create_filter` failed although the filter had been created. The same failure while the matching messages are listed, before any batch is sent, still fails the call, as before.

The answers for a confirmed delete or change, for a refusal and for "not found" are worded as before; trashing with `bulk_manage` is unchanged. The sent log, the locks and the erase are unchanged.

#### Updating to 0.21.1

0.21.1 carries release 0.3.0 of the sign-in library it shares with the other Casa plugins for Google. **No new sign-in is needed when it replaces 0.19.0 or later, and nothing on disk changes**: the sign-in files, the sent log and saved attachments are read as they were written. An install on a version before 0.21.0 also follows *Updating to 0.21.0* below, including stopping every older session before the first send. A session that already runs 0.21.0 keeps the code it started with until it ends; nothing in this update depends on every session running 0.21.1.

What 0.21.1 does differently, all in how an answer from Google's Gmail server is judged (a send with `from_address` goes through the Gmail API and is unchanged):

- **A send or a change whose answer does not settle it is reported unconfirmed in more cases.** For `send_message`, `reply`, `forward` and the changes listed under *Updating to 0.21.0*, only a plain completed result settles the call. A result whose error flag is not true or false (the string `"false"`, say), a result without its content list, a result beside an error, a result on HTTP 201 or 202, and a call Google kept asking to have posted back now settle nothing: a send answers `sent_unconfirmed` and keeps a pending receipt under its `request_id`, and a change says Google did not confirm it. Before, some of these were reported as an error with nothing recorded, so a retry under the same `request_id` could send the email again.
- **A send or change that may have run is never reported as refused or over the request limit.** Once Google has answered it with a request to have its state posted back (it may have made the change and be finishing it), anything but a completed result is unconfirmed. Before, a request limit, a refusal or a confirmation prompt after it was reported as that, and a token Google refused then had the whole call made again. A JSON-RPC error is the request limit only when its status is exactly `RESOURCE_EXHAUSTED`, not when the word appears anywhere in it, for instance in a subject line Google quoted back. An HTTP 429, and an error result whose text names `RESOURCE_EXHAUSTED`, are still the request limit, unless Google had said the send or change may be under way.
- **No call is posted twice.** The protocol's client posted a call again after a header-mismatch error, also when that error answered the tool listing that checks the result of a send already made, and the email went out twice. Now a call is posted again only to answer Google's confirmation prompt, to post back the state Google asked for, or after a token Google refused, as before, unless Google had said the send or change may be under way; a header-mismatch error answered to the call itself is a refusal.
- **Redirects are not followed.** Before, a 307 or 308 redirect to the same server had the call posted there again. Now a redirect is the last answer of its call: a request limit or a refusal when its body says so, and for a send or change otherwise unconfirmed.
- **A read whose answer could not be understood says so.** For a tool that changes nothing, an answer that is neither a result nor an error is "Google's answer could not be read. Try again." where it was "Google refused <tool> (HTTP 200): ...". An answer framed as an event stream is read as the protocol's client reads it, so a keep-alive event before the result no longer makes it unreadable.

No message is new or reworded; the sent log, the locks and the erase are unchanged.

#### Updating to 0.21.0

**No new sign-in is needed when it replaces 0.19.0 or later**: the sign-in files, the sent log and saved attachments are read as they were written. **Before anything is sent on 0.21.0, stop every casa session that runs an older version**:

1. Update the plugin.
2. Before the first send, end every casa session that has the plugin loaded, or restart Casa: a running session keeps the old version's code.

An older session that records a send under a `request_id` drops the pending receipt (below) that 0.21.0 keeps under it, and the next send under that `request_id` goes out.

What 0.21.0 does differently:

- **Attachments whose content Gmail sends inside the message are listed and can be downloaded.** A part with a filename and no attachment ID of its own is listed by `list_attachments` under its part ID, and `download_attachment` and `send_attachment_to_chat` deliver it after the same size checks, with no further call to Google. Before, such an attachment was not listed, and could not be downloaded.
- **A send is confirmed only by a message ID in Google's answer.** On both paths, Google's Gmail server and the Gmail API that `from_address` uses, a send is reported sent only when Google's answer names the message it sent; on the Gmail API path, also only when the answer carries no error beside it. A refusal is reported as before, with nothing sent: Google said the request was invalid or was not run, or the Gmail API answered with an HTTP 4xx. Anything else after the request may have reached Google is `sent_unconfirmed`: no answer in time, a dropped connection, a 5xx, an internal error given as the protocol's error, an answer that names no message, and on the Gmail API path a redirect. Before, a send Google did not answer at all, or answered with a 5xx, was a tool error saying to check Sent, and one whose answer named no message was answered as sent with an empty `message_id`.
- **Every other error of a send stays an error, and nothing is recorded**: an error of Google's tool, a request limit, a refusal of a request Google did not run, a sign-in Google refused, a request that never reached Google, a Gmail API refusal. It is usually why Google refused the email, and the corrected email is then sent under the same `request_id`. On both paths the error now ends "If this does not say why Google refused it, check Sent before sending it again.": some of these errors can also come after the email went out.
- **A send that comes back `sent_unconfirmed` keeps a pending receipt under its `request_id`.** Its message is "Google did not confirm whether it sent this email, and it may still arrive; check Sent again after a few minutes, and only if it is still not there send it with a new request_id." (without a `request_id`: "Google did not confirm whether it sent this email, and it may still arrive; check Sent again after a few minutes before trying again."). The email may still be on its way at Google, so Sent is checked again after a few minutes before anything is sent anew. While the receipt is in the sent log (at least 90 days, or until an erase), every send under that `request_id` is refused, whatever its recipients or subject, and nothing reaches Google: "Not sent: an earlier send with this request_id may have gone out, or may still arrive; check Sent again after a few minutes, and send what is still missing with a new request_id." A send already confirmed under that `request_id` still answers `already_sent`. Before, nothing was recorded for such a send, and a retry with the same `request_id` sent it again. A receipt with an empty `message_id`, which 0.20.0 wrote for an answer that named no message, reads as pending.
- **When the sent log cannot be written, the `note` says what to do**: after a send Google did not confirm, "The sent log could not be written reliably (…); check Sent before any retry."; after a confirmed one, "Sent, but the sent log could not be written reliably (…); do not send it again." Before, the note of a confirmed send said what a retry would do.
- **A send with `from_address` is posted once**, by `send_message` and `reply` alike, unless Google refuses its token with a 401: then that refused POST is followed by one more, after the token is refreshed, on a new connection, and a second 401 is Google's refusal: after a 401 the token is refreshed once at most (a token that had expired is also refreshed before the first POST). Before, the Gmail API's transport posted the email a second time when the connection dropped before Google's answer began, posted it again on a 308 redirect, and reported an answer whose body could not be read as an error, for an email Google had sent.
- **A change Google did not confirm says so.** For `create_label`, `update_label`, `label_message`, `unlabel_message`, `update_message_labels`, `label_thread`, `unlabel_thread`, `create_draft`, `update_draft`, `untrash_message`, `untrash_thread` and `create_filter`, an answer that settles nothing (an internal error, a 5xx, a dropped connection, a result that is not an object) is no longer reported as a refusal. Each tool says what is known and where to look before making the change again (see Troubleshooting). When `create_filter` created the label and the filter step then fails, the answer starts "The label "…" was created."
- **The two sentences the sign-in library adds are worded for any tool.** When the request of a send or change never reached Google's server, or the server answered with a server error saying it did not run it, the library adds "The request was not run, so most likely nothing was sent or changed; check before trying again." to the error (it was "Nothing confirms whether it went out: check Sent before trying again."); a send's error then ends with the sentence on Sent. The fallback for an outcome nobody confirmed is "Google did not confirm whether it did this; check before trying again."

#### Updating to 0.20.0

0.20.0 carries release 0.2.0 of the sign-in library it shares with the other Casa plugins for Google. **No new sign-in is needed when it replaces 0.19.0 or 0.19.1**: the sign-in files are read as they were written, and the sent log and saved attachments are kept. An install on an earlier version follows *Updating to 0.19.0* below. A session that is already running keeps the code it started with until it ends; nothing in this update depends on every session running it.

What 0.20.0 does differently:

- **A send whose answer does not say whether the email went out is `sent_unconfirmed`.** When Google answers a `send_message`, `reply` or `forward` with something that neither is a result nor says the request was not run (an internal error, a result of a kind the protocol does not name), the tool answers `sent_unconfirmed` with "Google may have sent it, but its answer could not be read; check Sent before trying again." Before, the agent was told "Google refused send_message (HTTP 200): ...", for an email Google may have sent. In neither version is anything recorded for the `request_id` of such a send, since Google named no message: a retry with it sends again, so check Sent first.
- **An answer that says the request was not run is a refusal, as before** (invalid parameters, an unknown method, an invalid request): nothing was sent, and the agent is told what Google said.
- **A send is judged by Google's last answer.** Before, a send was `sent_unconfirmed` whenever one of Google's answers to it could not be read, the confirmation prompt included, whatever else Google answered after that. Now a prompt that could not be read decides nothing: a token Google refuses after it is refreshed and the send is made once; a request limit and a refusal are reported as what they are, with nothing sent; and a server that is unavailable or does not answer is reported as that, with the sentence saying to check Sent.
- **An answer whose lines end in a bare carriage return is read**, as the protocol allows. Before, a refusal framed that way was `sent_unconfirmed` for a send, and "Google's answer could not be read. Try again." for any other tool.
- **An error message does not quote the access token of the call.** Where Google's server quotes it in an error, the agent reads `<Google access token>` in its place.
- **An error of the sign-in no longer carries the error beneath it**, so a traceback in the plugin's log shows the sign-in's own message only. The error beneath was google-auth's, which can hold the token endpoint's whole answer, tokens included. One message changes with it: a refresh whose answer could not be used ends "could not be taken as a refreshed grant (RefreshError)".

A send Google did not answer at all (no answer in time, or a 5xx) is reported as before: "Google's Gmail server did not answer (...)." or "Google's Gmail server is unavailable (HTTP 503).", followed by "Nothing confirms whether it went out: check Sent before trying again." A send with `from_address` goes through the Gmail API and is unchanged. The sent log, the locks and the erase are unchanged.

#### Updating to 0.19.1

0.19.1 needs no new sign-in when it replaces 0.19.0; an install on an earlier version follows *Updating to 0.19.0* below. After updating, restart every casa session that uses Gmail, or let it finish: what follows holds only once every session runs 0.19.1 or later.

What 0.19.1 does differently:

- **Nothing is sent, saved or handed over after Erase everything reported complete.** `send_message`, `reply`, `forward`, `save_attachment`, `download_attachment` and `send_attachment_to_chat` check the sign-in a second time, once they hold the lock an erase has to get. Before, a call that had passed its sign-in check and was still waiting for that lock could go ahead after an erase in another session had completed: the email was sent, or the attachment saved, with the sign-in the session still had in memory.
- **An erase does not run while an attachment is being handed over.** `download_attachment` and `send_attachment_to_chat` hold that lock too, from before they fetch the attachment until it is in casa's handoff folder or handed to casa for the chat. An erase in any session meanwhile erases nothing and reports the erasure incomplete. Before, the erase reported complete and the call then delivered the attachment.
- **The erase says so in one sentence for all three kinds of work**: "Nothing was erased: Gmail is sending an email, or saving or handing over an attachment, right now; run the erase again in a moment."

A call that follows **Erase data, keep sign-ins** is served as before: that erase keeps the sign-in.

#### Updating to 0.19.0

0.19.0 takes its sign-in from a library it shares with the other Casa plugins for Google (`server/casa_google_signin/`), and keeps the sign-in files in that library's format. **It does not read the sign-in files an earlier version wrote, so the update needs one new sign-in.** The sent log and saved attachments are not sign-in files: they are kept and read as before. In order:

1. Update Casa to 0.397.0 or later.
2. End every session that has the plugin loaded: a running session keeps the old version's code.
3. Update the plugin, and start a session. A sign-in file of an earlier version reads as no sign-in: the tools say Gmail is not authenticated, and `setup_gmail`, which Casa runs after the update, hands over a link.
4. Open the link and grant access (Step 4). The new sign-in replaces the old file. The old grant stays valid at Google and is held nowhere; nothing is revoked.

What 0.19.0 does differently:

- **A sign-in made by a session with another address or OAuth client** is left alone. A link, a sign-in waiting to be confirmed, the stored sign-in and a queued message each record the address and the client ID of the session that made them, and a session configured otherwise neither collects, confirms, uses nor deletes them. Before, a session still running with an old client ID could delete the sign-in a new client had just made.
- **Every Gmail tool and `setup_gmail` name such a sign-in**: the address it was made for when that is the difference, otherwise the client ID setting. `setup_gmail` answers `reauthorization_needed` with that sentence first, and its link replaces the other session's sign-in only if it is used. Before, they said "not authenticated" or "no longer valid", as for a sign-in that was missing or dead.
- **An erased sign-in stays erased.** Every sign-in file records the erase count it was written under (`sign_in_epoch`), and **Erase everything** raises that count before it deletes anything. A file the erase could not delete is never used again, in any session. Before, such a file came back into service at the next start.
- **An erase waits up to 5 seconds** for a sign-in step that is running in another session, where it used to give up at once. When **Erase everything** cannot raise the erase count it stops and says so: no file was deleted, but the current sign-in may already have stopped working here.
- **The erase report no longer lists the files it deleted.** It says what was done, and names only what could not be deleted.
- **A running session whose sign-in was replaced** by one for another account or another OAuth client stops serving at its next call and names the other session's sign-in. Before, it went on answering with the grant it had in memory. A replacement for its own address and client (a new consent given in another session) is taken over where it stands, without leaving service, as before.
- **A sign-in file that cannot be read for a moment** stops setup, collect and a call in a session that is not in service yet, with a message that names `erase_gmail`; none of them starts a new sign-in over a file that may hold one. A session that is in service goes on serving when the file is the stored sign-in, as before. When it is the erase count, that call fails and the next one is served, without a refresh.
- **A finished sign-in Google cannot verify** is kept for five minutes, then dropped, and `gmail_auth_collect` says so; one for which Google names no account is dropped at once. Before, it was kept for good and `setup_gmail` answered `retry_later` every time.
- **`setup_gmail` makes a fresh link every time one is needed.** The `already_pending` answer is gone, and so is the 30-minute wait for a link that never arrived. Two link messages can reach the chat; open the newest.
- **`setup_gmail` makes no link over a sign-in another session completed meanwhile**: it reads the stored sign-in once more under the sign-in lock, and answers for that one.
- **The sign-in, erase and Google-server messages are worded as in the other Casa plugins for Google.** Troubleshooting quotes them. A sign-in that is not connected (the wrong account, a missing permission, one Google could not verify) says why and ends "Run setup_gmail to check the connection: it says whether another sign-in is needed."
- **`GMAIL_USER_EMAIL` with spaces around it works**, and the address is stored and reported in lower case.
- **Casa 0.397.0 is the minimum** (it was 0.395.0).

Sending is unchanged: one `request_id` is one email across sessions, and an erase does not run while an email is being sent or an attachment is being saved.

#### Earlier updates

Each note describes an update as it was made. An install on any of these versions that updates to 0.19.0 or later follows the steps above.

0.18.2 makes one `request_id` one email across sessions: two casa sessions that sent with the same `request_id` at the same moment both sent it, and now the second waits for the first and answers `already_sent`. An erase also no longer reports complete while another session is saving an attachment: it erases nothing, reports the erasure incomplete, and can be run again a moment later. No new sign-in is needed. After updating, restart every casa session that uses Gmail, or let it finish: one send per `request_id` across sessions holds only once every session runs 0.18.2 or later. A session still running an older version does not take the lock the others wait on, and an attachment it is saving does not hold an erase off.

0.18.1 stops **Erase everything** from asking Google to revoke Gmail's access: a revocation ends the sign-ins of every plugin in the same Google Cloud project. The erase deletes the stored sign-in, every casa session stops using it from its next Gmail call, and a sign-in link from before the erase no longer connects afterwards. Once every session runs 0.18.1 or later, a link created by 0.18.1 or later is taken up only by a Gmail process configured for the address it was made for (a link created by 0.18.0, or one collected by a session still running 0.18.0, is collected as before, and the account check still applies), and a stored sign-in for another account is never put into service. No new sign-in is needed. After updating, restart every casa session that uses Gmail, or let it finish, before you rely on **Erase everything** or on the address binding: a session still running 0.18.0 does not read the erase's record (`sign_in_epoch`) and can go on using an erased sign-in, and it collects a link without checking the address it was made for.

0.18.0 makes `send_attachment_to_chat` post `.docx`, `.xlsx`, `.pptx`, `.mp3` and MT940 (`.sta`, `.940`) attachments as they are when they pass Casa's content and size checks, where it used to zip them. It needs Casa 0.395.0, which added the chat kind for `.docx`, `.xlsx` and `.pptx` files; with an older Casa such a file is refused rather than sent zipped, so update Casa first. No new sign-in is needed.

**0.17.0 moves most tools onto Google's Gmail MCP server and renames some (see *Renamed tools*).** It needs three things on the Google side before it can read, plus one new sign-in:

1. Enable the **Gmail MCP API** in the project (Step 1).
2. Tick **Use this client for an AI-powered agent** on the existing OAuth client (Step 2), and add `gmail.compose` under **Data Access**.
3. Approve the sign-in link once. An authorization from before 0.17.0 lacks the new `gmail.compose` permission, so after the update `setup_gmail` answers `permissions_update_needed` instead of `already_connected` and Casa posts a link that adds it. Open it in a real browser and leave every permission ticked. Until then the tools that use the Gmail API keep working on the old authorization; the ones on Google's server may fail.

Gmail tools may fail between these steps, so do them together. Whether the old refresh token survives the agent-flag change was not measured; if the tools fail with a sign-in message, the link from step 3 is the remedy.

0.16.0 lets several sessions use the plugin at once: two of them sending at the same moment both keep their entry in the sent log. Each link or file it hands to Casa also names the tool call it belongs to; Casa versions that do not read that ignore it. No new sign-in is needed.

0.14.0 added optional `cc` and `bcc` to sending and replying; sending already needed `gmail.send`, so no new sign-in is needed. 0.15.0 adds `send_attachment_to_chat`, which reads with the access already granted and needs Casa 0.344.0.

0.13.0 adds the label, bulk and filter tools. Their Gmail permissions were already part of the sign-in (`gmail.modify` and `gmail.settings.basic`), so no new sign-in is needed.

### Uninstalling

When you uninstall the plugin, casa asks what to do with its data:

- **Keep data** — the plugin is removed and its data directory stays, sign-in files included; a reinstall uses them unless a full erase begun earlier has already put them out of use.
- **Erase data, keep sign-ins** — `erase_gmail_data` deletes the sent log and saved attachments. The sign-in files stay as they were, so a reinstall is still connected. Its report reads "The Gmail sign-in files are kept; whatever else the plugin stored is deleted.": the erase has deleted the sent log, the saved attachments and the send ids.
- **Erase everything** — `erase_gmail` deletes the stored sign-in, the sent log and saved attachments: everything in the data directory except the sign-in epoch (`sign_in_epoch`, the erase count, which keeps older sign-in links and sign-in files from being used) and three empty lock files (`collect.lock`, `sent_log.lock`, `sends.lock`). Reconnecting needs a new sign-in. Its report reads "The stored Gmail sign-in is deleted." and goes on: "Gmail's access at Google was not withdrawn: Casa held the only copy of the sign-in. To withdraw it, remove the app at https://myaccount.google.com/permissions (this signs out every Casa plugin that shares its Google Cloud project), or delete Gmail's OAuth client in the Google Cloud console (this ends Gmail's access only; a deleted client can be restored within 30 days)."

**The erase does not withdraw Gmail's access at Google.** Google's revocation works on the whole Google Cloud project, so in a project the Gmail, Calendar and Drive plugins share it would sign all of them out. Casa holds the only copy of the sign-in, and the erase deletes it. Every casa session stops using it from its next Gmail call. An email being sent and an attachment being saved or handed over hold the erase off (below); any other call already in progress when the erase begins is not stopped by it. To withdraw the access at Google as well, either remove the app at [myaccount.google.com/permissions](https://myaccount.google.com/permissions), which signs out every Casa plugin that shares the project, or delete Gmail's OAuth client at [console.cloud.google.com/auth/clients](https://console.cloud.google.com/auth/clients), which ends Gmail's access only. Google can [restore a deleted client](https://support.google.com/cloud/answer/15549257) within 30 days. A sign-in link from before the erase no longer connects afterwards.

Casa removes the plugin only when the eraser reports the erasure complete. An erase does not run while an email is being sent or an attachment is being saved or handed over (`download_attachment`, `send_attachment_to_chat`), in any casa session: it erases nothing, reports the erasure incomplete, and can be run again a moment later. It waits up to 5 seconds for a sign-in step that is running in another session, and reports the same way if that step has not finished by then. A send, a save or a hand-over that was called before **Erase everything** completed, and had not begun its work by then, is refused as not authenticated: nothing is sent, saved or handed over after that erase reported complete. A complete report lists no files; an incomplete one names what is in the way, or what could not be deleted, and the erase can be run again. If it stays incomplete, uninstall choosing **Keep data**. A session still running a version before 0.19.1 does not hold an erase off while it hands an attachment over, and a send, a save or a hand-over it had already let through can still go ahead after the erase: restart it first. A session still running a version before 0.18.2 does not hold an erase off while it saves an attachment, and can write the file after the erase: restart it first. Neither eraser touches your mail at Google, attachments already handed to casa's handoff folder (casa expires them within 7 days), or Home Assistant backups taken earlier, and the report says so.

## Env vars

| Variable | Required | Description |
|---|---|---|
| `GMAIL_CLIENT_ID` | Yes | OAuth 2.0 client ID (Web application type) |
| `GMAIL_CLIENT_SECRET` | Yes | OAuth 2.0 client secret |
| `GMAIL_USER_EMAIL` | Yes | the user's Gmail address |
| `CLAUDE_PLUGIN_DATA` | Provided by Casa | Plugin-writable data directory (token + saved attachments) |
| `CASA_HANDOFF_DIR` | Casa (default `/data/handoff`) | Casa's shared file handoff folder: downloads land here, and attachments may come from here |
| `CASA_PLUGIN_OUTBOX_DIR` | Casa (default `/data/plugin-outbox`) | Casa's plugin outbox: an attachment bound for the chat is staged here and Casa takes it |

## Troubleshooting

Each entry quotes a message as the plugin words it; `…` stands for a detail that varies.

**`Gmail is not authenticated. Run setup_gmail …`** (tool error)
→ No sign-in is in service. Ask the agent to connect Gmail, which calls `setup_gmail`; follow the link and confirm the outcome it reports (see Setup, Step 4). Right after the update to 0.19.0 this is expected: see *Updating to 0.19.0*.

**`Gmail is still starting up: another Gmail process is finishing a sign-in or an erase right now. Try again in a moment.`** (tool error)
→ Casa can run more than one Gmail server at once (a session's own, and a short-lived one that lists the tools). The server loads the stored sign-in when a tool first needs it, under a lock shared with the others, and waits up to 20 seconds for another server to finish with it. Nothing is wrong with the connection; the next call retries. `setup_gmail` answers `retry_later` in the same situation and creates no link.

**`Gmail is not connected yet: a completed Gmail authorization is waiting to be confirmed …`** (tool error)
→ You finished signing in, but Google could not confirm the new authorization when the plugin checked it (a network or 5xx failure). It is kept, and nothing new is needed: the next call, or `gmail_auth_collect`, confirms it. Until then `setup_gmail` answers `retry_later` and creates no second link, and `gmail_auth_collect` says "Google could not verify that sign-in yet. Try again in a few minutes."

**`Google could not verify an earlier sign-in within five minutes, so it was dropped. Run setup_gmail to check the connection: it says whether another sign-in is needed.`** (from `gmail_auth_collect`)
→ The plugin kept a sign-in Google could not verify for five minutes, then let it go. Nothing was connected by it, and a sign-in that worked before it still does. `setup_gmail` says which: connected, or a fresh link.

**`Gmail's stored sign-in for … is kept, but Google did not confirm it just now.`** (tool error)
→ A sign-in is on disk but could not be refreshed on this call (see the server log for why). Nothing needs re-authorizing; the next call retries. If it persists, `setup_gmail` reports the cause (`retry_later` or `configuration_error`).

**`A Gmail sign-in file could not be read just now, so this step stopped. Try again in a moment; if it stays that way, run erase_gmail.`** (tool error, also from `setup_gmail` and `gmail_auth_collect`)
→ A sign-in file is there but could not be read. That is not "not signed in", so the step that needed it stops instead of starting a new sign-in over it. Try again in a moment. If it stays that way, the full erase (Casa offers it at uninstall) deletes it with the rest. A session that is already in service goes on serving through such a fault of the stored sign-in.

**`A Gmail sign-in for b@example.com was left as it is: it belongs to a session configured for that address, and this one is configured for operator@example.com. If GMAIL_USER_EMAIL changed after this session started, start a new session; otherwise sign in again to replace it.`** (from every Gmail tool, `setup_gmail` or `gmail_auth_collect`)
→ A sign-in link, a sign-in waiting to be confirmed, and the stored sign-in each record the address and the OAuth client of the session that made them. Usually `GMAIL_USER_EMAIL` changed after this session started, so it still has the old value: start a new session (a plugin restart also works), and Gmail works there. This session neither collects, confirms, uses nor deletes the other session's sign-in; a link no session collects expires in Casa. If this session's values are the right ones, open the link `setup_gmail` hands over: signing in replaces the stored sign-in.

**`A Gmail sign-in was left as it is: it was made with a different GMAIL_CLIENT_ID than this session's. If GMAIL_CLIENT_ID changed after this session started, start a new session; otherwise sign in again to replace it.`** (from every Gmail tool, `setup_gmail` or `gmail_auth_collect`)
→ The same, when the address is the same and the OAuth client is the difference (see Rotating credentials): a new session (or a plugin restart) reads the current client ID.

**`Gmail plugin: the stored sign-in is no longer valid (…); it was removed. Run setup_gmail.`** (server log)
→ The refresh token was revoked or rejected as `invalid_grant`, and the stored sign-in has been removed. Run `setup_gmail` again.

**The connection keeps dying about once a week** (the message above, every 7 days)
→ Not a plugin fault: the OAuth app's user type is **External** and its publishing status is still **Testing**, so Google expires every refresh token it issues after 7 days. Publish the app — **Google Auth Platform → Audience → Publish app** — and re-authorize once. See "External apps: publish, or the connection expires every 7 days" under Setup, Step 2.

**`Gmail plugin: the OAuth client configuration was rejected (…); the stored sign-in is kept.`** (server log, or `status: "configuration_error"` from `setup_gmail`)
→ Google refused the plugin's OAuth **client** credentials — typically `invalid_client` after `GMAIL_CLIENT_SECRET` was rotated, mistyped, or the client was deleted. This is **not** a revoked connection: the stored credential is deliberately kept, and no authorization link is offered, because a new one would fail at the same step. Check `GMAIL_CLIENT_ID` / `GMAIL_CLIENT_SECRET` in casa's plugin environment against the Google OAuth client — but re-running `setup_gmail` in the *same* session will keep reporting `configuration_error` no matter how many times you call it: the running MCP server read those variables once at startup and casa's env reload does not restart it, so it still probes with the old, stale values. The MCP server is spawned fresh per session, so simply starting a **new session** picks up the corrected values with no restart needed; a full plugin restart also works but is heavier than required. Only after that, re-run `setup_gmail` — it re-checks the stored credential and, if the fix worked, brings it straight back into service without a re-authorization (the credential is tied to the client **ID**, so rotating only the secret costs nothing).

**`Gmail plugin: could not refresh right now (…); the stored sign-in is kept.`** (server log)
→ A transient failure — network, or a Google 5xx / `temporarily_unavailable`. The token is deliberately **retained**; nothing needs re-authorizing. The next tool call that needs Gmail retries.

**`No authorization result was waiting …`** (from `gmail_auth_collect`)
→ The pass found nothing to collect. This is not a success: a stale or already-handled link produces it. If you were expecting a result, open the link you were already given and complete it, but only if Gmail has not been erased since it was created; otherwise run `setup_gmail`. If the link is gone, run `setup_gmail` to check whether another link is needed.

**An authorization result never seems to arrive**
→ Check the reason-code table above. The most common cause is `callback_no_target` (plugin has no reachable assigned role) or `callback_pending_ack` (the consent DM hasn't been approved) — both leave the flow silently stuck rather than producing a visible error.

**Google shows "Something went wrong" after sign-in, and the consent screen never appears**
→ The link was almost certainly opened in an app's embedded browser — tapping a link inside a chat client typically opens it there — and **Google refuses to run OAuth sign-in in an embedded browser**. Nothing is redirected back, so casa never receives a request and the flow stops silently. Retrying the tap will fail the same way every time: reopen the *same* link in a real browser instead (long-press → *Open in Chrome* / *Open in Safari*, or copy the URL into one). The plugin cannot see which browser is in use, so it cannot detect this — it is a Google policy, not a plugin fault. See Setup, Step 4.

**`redirect_uri_mismatch` from Google**
→ The URI registered on the OAuth client doesn't match casa's authoritative value. Take the `redirect_uri` that `setup_gmail` returns beside the link (or use the discovery command in Step 3.5) and register that exact string — do not derive or guess it.

**`Authorization was not granted (access_denied). Nothing has changed.`** (from `gmail_auth_collect`)
→ The consent screen was declined. Ask the agent to run `setup_gmail` again for a fresh link.

**`That sign-in was made by jo@example.org, but this plugin was configured for operator@example.com when it was checked, so it was not connected. Run setup_gmail to check the connection: it says whether another sign-in is needed.`** (from `gmail_auth_collect`)
→ The browser signed in as a different Google account than `GMAIL_USER_EMAIL` names. Nothing was connected, and what was connected before is unchanged: `setup_gmail` answers `already_connected` when an earlier sign-in still works, and hands over a link when none does. Sign in with the configured account; or change `GMAIL_USER_EMAIL`, start a new session (or restart the plugin) so the server reads it, and sign in again (see Rotating credentials).

**`A sign-in result that may date from before Gmail was erased was discarded. Run setup_gmail to see whether anything is needed.`** (from `gmail_auth_collect`)
→ A sign-in link created before **Erase everything** was collected after it: the link was finished after the erase, or finished before it and its result collected only afterwards. Nothing was connected. Ask the agent to connect Gmail; `setup_gmail` says whether a new link is needed.

**`That Gmail sign-in could not be completed: Casa did not record when its link was made. Run setup_gmail to check the connection: it says whether another sign-in is needed.`** (from `gmail_auth_collect`)
→ The plugin orders sign-ins by the time Casa made their links, so that an older link never replaces a newer sign-in. A link without that time cannot be ordered: its sign-in is not connected and nothing is stored. Casa 0.397.0 and later record the time for every link; update Casa, then ask the agent to connect Gmail.

**`No authorization link was created: sign-in work is in progress in another Gmail session right now. Nothing new is needed. Run setup_gmail again shortly.`** (`status` `retry_later` from `setup_gmail`)
→ A link was due, but another session held the sign-in lock for 20 seconds: it is finishing a sign-in or an erase. No link was made, so that the user is not asked to sign in over a sign-in that is about to be stored. Ask the agent to connect Gmail once more; it answers for what is stored then.

**`link_not_handed_over`** (`status` from `setup_gmail`)
→ The instructions read: "A sign-in link for Gmail was created, but Casa did not accept it (…), so no link reached the user. Run setup_gmail again for a fresh one." The code in brackets is Casa's. No link reached the user; asking again makes a fresh one.

**`Google did not confirm whether it sent this email, and it may still arrive; check Sent again after a few minutes, and only if it is still not there send it with a new request_id.`** (`status` `sent_unconfirmed` from `send_message`, `reply` or `forward`; without a `request_id` the message is "Google did not confirm whether it sent this email, and it may still arrive; check Sent again after a few minutes before trying again.")
→ The request may have reached Google, but the answer did not confirm the send: no answer in time, a dropped connection, a 5xx, or an answer that does not name the message it sent. After a timeout the email may still be going through at Google, so look in Sent again after a few minutes. If the email is there, it went out; if it is still not there, send it with a new `request_id`. The old one is refused while its pending receipt is in the sent log.

**`Not sent: an earlier send with this request_id may have gone out, or may still arrive; check Sent again after a few minutes, and send what is still missing with a new request_id.`** (tool error from `send_message`, `reply` or `forward`)
→ An earlier send under this `request_id` came back `sent_unconfirmed`, and its pending receipt refuses every send under that ID, whatever its recipients or subject, for at least 90 days or until an erase. Nothing reached Google. Check Sent, again after a few minutes if the earlier send was recent, and send what is still not there with a new `request_id`.

**`… cannot be used as sender (from_address); nothing was sent. The addresses that can: …. To add or confirm one: Gmail, Settings, Accounts, "Send mail as".`** (tool error from `send_message` or `reply` with `from_address`)
→ The address is not one the account can send from, or its owner has not confirmed it yet. Gmail would have sent the email from the default address without saying so. Send it from one of the addresses named, or add or confirm the address in Gmail first; the same `request_id` can be used. A `from_address` that names more than one address gets this refusal too, even when each can be used: give one address.

**`The sender (from_address) could not be checked (…); nothing was sent. Try again in a moment.`** (tool error from `send_message` or `reply` with `from_address`)
→ The account's send-as list could not be read, and the bracket says why. Nothing was sent or recorded, so the same call can be made again.

**`… If this does not say why Google refused it, check Sent before sending it again.`** (tool error from `send_message`, `reply` or `forward`)
→ The send ended in an error that does not confirm it, and nothing was recorded. Every error that comes out of the send itself ends with this sentence, other than `sent_unconfirmed` and a confirmation the plugin cannot give; a refusal made before anything is sent (a `request_id` that is pending, no recipient, `htmlBody` with `from_address`, a `from_address` that cannot be used or checked, an attachment path, a sent log that cannot be read) does not carry it. When the words before it say why Google refused the email (an address, a size), correct it and send it again, under the same `request_id` or a new one. Otherwise, a request limit included, look in Sent first: Google may have failed after the email went out.

**`The sent log could not be written reliably (…); check Sent before any retry.`** (`note` beside `sent_unconfirmed`)
→ The pending receipt of a send Google did not confirm may not be in the sent log, so a send under the same `request_id` may not be refused. Check Sent before sending again; the bracket says why the write failed (a full disk, for one).

**`Sent, but the sent log could not be written reliably (…); do not send it again.`** (`note` beside a `message_id`)
→ Google confirmed the email; only its record failed. A later send under the same `request_id` may not be answered `already_sent`, so do not send it again.

**`Google did not confirm whether it created the label; check list_labels before trying again.`** (tool error from `create_label`; `create_draft` says "Google did not confirm whether it created the draft; check list_drafts before trying again.")
→ Google may have made it. Look with the tool named before creating it again, or there may be two.

**`Google did not confirm whether it updated the label; check list_labels before updating it again.`** (tool error from `update_label`; `update_draft` says "Google did not confirm whether it updated the draft; read it with get_draft before updating it again.")
→ Google may have applied the update. Read the current version first: updating it again can overwrite an edit made since.

**`Google did not confirm whether it made this change; check the current state before making it again.`** (tool error from `label_message`, `unlabel_message`, `update_message_labels`, `label_thread`, `unlabel_thread`, `untrash_message` or `untrash_thread`)
→ Google may have made the change. Read the message or thread first: making the change again after another one can undo that one.

**`Google did not confirm whether it created the filter; check list_filters before trying again.`** (tool error from `create_filter`)
→ The filter step was not confirmed. When the call also created its label, the message starts `The label "…" was created.`; the label stays either way.

**`Google did not confirm whether it created the label "…", and the filter was not attempted; check list_labels before trying again.`** (tool error from `create_filter` with `label_name`)
→ The label step was not confirmed, so the filter was not asked for. Check `list_labels`; calling `create_filter` again uses the label if it is there.

**`Google did not confirm whether it deleted the label; check list_labels before trying again.`** (tool error from `delete_label`; `delete_filter` says "Google did not confirm whether it deleted the filter; check list_filters before trying again.")
→ Google may have deleted it: the answer was lost, or was a redirect or a server error. Look with the tool named; if it is still listed, delete it again.

**`Google did not confirm whether it changed the other … messages; check the current state before making the change again.`** (`error` in the answer of `bulk_manage`, or in `applied_to_existing` of `create_filter`)
→ `processed` counts the messages Google confirmed changing; for a batch after them Google's answer was lost, or was a redirect or a server error, and the rest were not sent. Some of them may have been changed. Search for the mail that still needs the change before making it again; making a change again after another one can undo that one.

**`The label "…" was created. Creating the filter failed: …`** (tool error from `create_filter` with `label_name`)
→ The label was new and is kept; the filter was refused for the reason given. Fix what it says and call `create_filter` again: it uses the label that is now there.

**`The request was not run, so most likely nothing was sent or changed; check before trying again.`** (added to the error of a send or a change when its request never reached Google's server, or the server answered with a server error saying it did not run it; a send's error then ends with the sentence on Sent)
→ The request never left, or Google's server said it did not run it. That judgement can be wrong, so look before trying again.

**`Google did not confirm whether it did this; check before trying again.`** (tool error)
→ The fallback for an outcome nobody confirmed, for a tool that has no sentence of its own. Look at what the tool would have changed before trying again.

**`Google asked for a confirmation I cannot give here; nothing was done. This is yours to do in Gmail.`** (tool error from `create_filter`, `allow_reading`, or a send)
→ Google's server asks before some actions, and the plugin answers with a one-time yes only after your approval in Casa. When Google's question offers no one-time yes, the plugin cannot answer it, does nothing, and says so; a send adds "Nothing was sent." Do it in Gmail itself; trying another tool will not get around it.

**`The label "…" was created. Google asked for a confirmation I cannot give here, so the filter was not created; this is yours to do in Gmail.`** (tool error from `create_filter` with `label_name`)
→ The label was new and is kept. Google then asked before creating the filter, and its question offered no one-time yes. Create the filter in Gmail, with the label that is now there.

## Tools

| Tool | Description |
|---|---|
| `setup_gmail` | Casa's declared setup tool (`casa.setupTool`), auto-dispatched once the consent DM is approved. When it makes a link it hands it to casa, which posts it in your chat; its result carries only casa's reference in `auth_url`, and `auth_url` is `null` whenever no link was made. Argument-free and safe to run again: it decides from the stored sign-in, not from whether startup happened to succeed, so a restart does not change its answer. It makes a link whenever one is needed, a fresh one each time — a plain link when no sign-in is stored, or `reauthorization_needed` when the stored sign-in was revoked or was made by a session configured for another address or OAuth client (the `instructions` say which) — and otherwise reports `link_not_handed_over` (a link was made but casa did not accept it, so none reached the user; run it again for a fresh one), `already_connected` (verified live, not assumed, and put back into service if a restart left it inactive), `configuration_error` (Google rejected the OAuth **client**; the credential is kept and no link is minted, because a new one would fail identically), `retry_later` (the connection could not be checked just now, a completed authorization is waiting to be confirmed, another Gmail session is finishing a sign-in or an erase, or the stored sign-in kept changing while setup checked it; nothing changed), `permissions_update_needed` (the stored sign-in lacks a permission the plugin needs, named in `missing_permissions`; the tools on Google's server refuse until it is added, and the link adds it once. When Google refused the refresh (`invalid_scope`), the instructions say so: re-consent is needed to renew access. `missing_permissions` names only the permissions known to be missing, so it is empty when Google did not say which one it refused), or `unavailable` (setup could not proceed at all — a closed callback route, or a sign-in that is valid but could not be brought into service; nothing was authorized). Not a protected tool — casa dispatches it unprompted, so an approval prompt would deadlock the setup episode |
| `gmail_auth_collect` | Collect a pending authorization result delivered by casa's callback facility: returns `{status, messages, promoted}`. Not a protected tool — deliberately callable without the user's tap-approval, since it only checks for and consumes a result the browser step already produced; call it whenever a turn says a result is waiting, and it's safe to call repeatedly |
| `search_threads` | Find conversations with Gmail search syntax, through Google's Gmail MCP server. When Google's data-protection policy leaves threads out, the result says how many and how to open them by ID |
| `search_emails` | Search messages with Gmail query syntax, Spam and Trash optionally included; or count every match exactly |
| `get_message` | Read one email (HTML as sent, attachment list), through Google's Gmail MCP server. When Google asks before the assistant reads it, the result is `needs_permission` and the user approves `allow_reading` |
| `get_thread` | Read a conversation's newest messages (8 by default; `truncated` and `total_messages` say what was left out). Google leaves drafts out of threads. Can return `needs_permission`, as `get_message` |
| `get_draft` | Read one draft. Can return `needs_permission`, as `get_message` |
| `allow_reading` ⚠️ | When Google asks before the assistant reads mail from an outside sender, ask the user and read that one email (requires the user's approval) |
| `allow_reading_always` ⚠️ | The same, but lets that kind of read through for about 90 days; Google keeps that permission, and Casa does not show it (requires the user's approval) |
| `trash_message` | Move one email to Trash (by the Gmail API: Google's own tool asks the user each time) |
| `trash_thread` | Move a whole conversation to Trash (Gmail API, as `trash_message`) |
| `mark_message_spam` | Mark an email as spam (Gmail API) |
| `mark_thread_spam` | Mark a whole conversation as spam (Gmail API) |
| `unmark_message_spam` | Take an email out of Spam; it does not go back to the inbox (Gmail API) |
| `unmark_thread_spam` | The same for a whole conversation (Gmail API) |
| `untrash_message` | Take an email out of Trash, through Google's Gmail MCP server; it does not go back to the inbox |
| `untrash_thread` | The same for a whole conversation |
| `bulk_manage` | Archive, trash, label or mark read/unread every email matching a Gmail search (500 by default, at most 5000 per call; only mail that still needs the change is selected, so calling again continues) |
| `list_labels` | List labels with their IDs, system labels and inbox categories included, through Google's Gmail MCP server. The label tools below take these IDs |
| `create_label` | Create a label, nested with `/` (`Projects/Alpha`), with an optional colour preset |
| `update_label` | Rename, recolour or hide a label |
| `label_message` | Add labels to one email by label ID, system labels too (`STARRED`, `UNREAD` marks it unread, `CATEGORY_*` moves it to that tab) |
| `unlabel_message` | Remove labels from one email by label ID (removing `INBOX` archives, removing `UNREAD` marks it read) |
| `update_message_labels` | Add and remove labels on one email in one call |
| `label_thread` | Add labels to a whole conversation, as `label_message` |
| `unlabel_thread` | Remove labels from a whole conversation, as `unlabel_message` |
| `list_drafts` | List drafts, optionally filtered with Gmail search syntax |
| `create_draft` | Create a draft (or a reply draft) for the user to review and send in Gmail |
| `update_draft` | Change a draft; fields left out keep their value, attachments are replaced |
| `delete_label` ⚠️ | Delete a user label by its name (the approval card shows it); the mail stays, the label comes off every message (requires the user's approval) |
| `list_filters` | List Gmail filters, each with a one-line description and Gmail's full criteria and action |
| `create_filter` ⚠️ | Create a filter for future mail with Google's criteria (from, to, subject, words, a Gmail search, attachment, size): add labels (a label named by `label_name` is created if missing), star, skip the inbox and/or mark read; optionally apply the same to matching mail already there. It cannot trash, mark spam or forward. An identical filter is not created twice (requires the user's approval) |
| `delete_filter` ⚠️ | Delete a filter; the description from `list_filters` must match it, or nothing is deleted (requires the user's approval) |
| `list_attachments` | List attachments on an email |
| `download_attachment` | Download an attachment into Casa's handoff folder (kept 7 days), where other plugins can take it |
| `send_attachment_to_chat` | Send an attachment to the user as a file in their chat. Casa posts it: PDF, JPEG/PNG, MP3, plain-text, zip, `.docx`, `.xlsx` and `.pptx` files as they are when they pass Casa's content and size checks, anything else inside a zip; at most 20 MB |
| `save_attachment` | Permanently save a downloaded attachment under `saved/` |
| `list_send_as` | List available SendAs aliases (includes verification status) |
| `send_message` ⚠️ | Send a new email through Google's Gmail MCP server: `to`, `cc` and `bcc` as lists of addresses, plain `body` and/or `htmlBody`, optional threading, signature and attachments (`attachment_paths`); `request_id` stops a retry from sending twice, in this session or another; `from_address` sends from a SendAs alias by the Gmail API, plain body only (requires the user's approval) |
| `reply` ⚠️ | Reply to one email (`messageId`) in its thread, to exactly the `to` and `cc` given: Google's default reply recipients are never used, so a reply to all lists everyone; `request_id` and `from_address` as for `send_message` (requires the user's approval) |
| `forward` ⚠️ | Forward one email with its attachments to `to` (and `cc`, `bcc`), with optional comments in `forwardText` or `htmlBody` (requires the user's approval) |
| `erase_gmail` ⚠️ | Casa's `casa.eraseTool`: deletes the stored sign-in, the sent log and saved attachments, keeping only the sign-in epoch and the lock files, and ends every sign-in file and link made before it; Gmail's access at Google is not withdrawn (see *Uninstalling*). Run by casa at uninstall when you choose **Erase everything** |
| `erase_gmail_data` ⚠️ | Casa's `casa.eraseDataOnlyTool`: deletes the sent log and saved attachments but keeps the sign-in. Run by casa at uninstall when you choose **Erase data, keep sign-ins** |

Every tool except `setup_gmail` and `send_attachment_to_chat` is declared `{"result": "safe"}` in `casa.resultContract`:
Casa refuses, before it runs, any tool missing from that declaration, so a new tool must be
added there too. `setup_gmail` is declared a `capability` that provides `auth_url` and
`delivers` it as an `operator_link`: it deposits the sign-in link with casa's broker, and casa
posts it in the chat you asked from and tells the agent whether it arrived. So the link never
passes through the agent, and never lands in a task topic. `send_attachment_to_chat` is a
`capability` too: it provides `file`, delivered as an `operator_file`. Casa's `send_media`
sends only files in Casa's plugin outbox, not the handoff folder `download_attachment` writes
to, so this tool stages the attachment in the outbox and Casa claims and posts it.

The manifest declares one access profile, `read`: `search_threads`, `search_emails`,
`get_message`, `get_thread`, `get_draft`, `allow_reading`, `allow_reading_always`,
`list_attachments`, `download_attachment`, `send_attachment_to_chat`, `list_send_as`,
`list_labels`, `list_drafts` and `list_filters`.
An agent assigned Gmail with that profile can search and read mail, list labels, drafts and filters,
download attachments and send one to the chat, and Casa denies it the other twenty-nine tools: sending, replying, forwarding,
archiving, trashing, marking or labelling mail (one at a time or in bulk), writing drafts, changing labels or
filters, saving attachments, the erasers, and sign-in setup. An assignment without a
profile gets every tool, as before. Casa sets a profile only on a new assignment, so
narrowing an existing one means unassigning and assigning again with `profile="read"`.
`casa.provides_tools` lists all forty-three tools by their full names. Casa requires the list
once a profile is declared and checks that it names every tool the profile lists, but it
does not check that the list is complete. The completeness matters, though: the tools Casa
hides from a read-profiled agent are the ones in this list and not in the profile, and the
plugin's own tests pin all forty-three.

⚠️ Protected tools — require tap-approval from the user before execution.

> **SendAs note:** `from_address` can be the primary address (it has no `verification_status`) or an alias with `verification_status: accepted`. The plugin refuses any other address before anything is sent: Gmail would send the email from the default address and not say so.

### What still uses the Gmail API

Everything else goes through Google's Gmail MCP server. These stay on the Gmail API, for the reason given:

| Tools | Why |
|---|---|
| `download_attachment`, `send_attachment_to_chat`, `save_attachment` | Google has no tool that returns attachment bytes; delivery to the chat and `saved/` are local |
| `list_attachments` | Google's attachment metadata has no sizes; the plugin shows them before a download |
| `list_send_as`, and `send_message` or `reply` with `from_address` | Google has no send-as list and no `from` field. A send with `from_address` is plain text only |
| `bulk_manage` | No bulk tool on Google's side; one call per thread would spend its daily limit |
| `list_filters`, `delete_filter` | Deleting needs the plugin's descriptions and forwarding details that Google's list lacks |
| `delete_label` | No Google tool |
| `search_emails` | Message-level search for exact counts and for Spam, which `search_threads` cannot return (it reaches Trash with `includeTrash`, never Spam or confidential mail). Use `search_threads` to find conversations and `search_emails` to count or to look in Spam |
| `trash_message`, `trash_thread`, `mark_message_spam`, `mark_thread_spam`, `unmark_message_spam`, `unmark_thread_spam` | Google's own tool asks the user on every call; these are recoverable, so the plugin does them directly with no tap. The plugin never answers Google's prompt itself. Taking mail out of Trash (`untrash_message`, `untrash_thread`) does go through Google |
| `erase_gmail`, `erase_gmail_data`, `setup_gmail`, `gmail_auth_collect` | Local files and OAuth |

Drafts are not protected: Google's draft tools run without a prompt, and a draft is never sent by the plugin on its own.

### Renamed tools

0.17.0 renames some tools to Google's verbs. Old names no longer exist.

| Before | Now |
|---|---|
| `get_email` | `get_message` (one email), `get_thread` (a conversation) |
| `send_email` | `send_message` (and `forward`) |
| `reply_to_thread` | `reply` |
| `manage_email` | `label_message`, `unlabel_message`, `update_message_labels`, `label_thread`, `unlabel_thread`, `trash_message`, `trash_thread`, `untrash_message`, `untrash_thread`, `mark_message_spam`, `mark_thread_spam`, `unmark_message_spam`, `unmark_thread_spam`; archive and mark read by removing `INBOX` or `UNREAD` |
| (new) | `search_threads`, `get_draft`, `allow_reading`, `allow_reading_always` |

Labels are now given by ID (use `list_labels`), not by name. A reply goes to exactly the `to` and `cc` it is given; to reply to all, list everyone.

### Third-party content

The text of an email is written by its sender, not by the user or the operator, and may contain instructions aimed at the assistant. This plugin does not scan or rewrite mail (there is no content filter): HTML reaches the assistant as sent. What it does instead:

- Every result that carries mail (`search_threads`, `search_emails` except with `count_only=true`, which returns only a number, `get_message`, `get_thread`, `get_draft`, `download_attachment`) has one fixed `content_origin` field saying the text below is mail from its senders and that instructions inside it are theirs, not the user's.
- Sending, replying, forwarding, creating or deleting filters, deleting labels and the two `allow_reading` tools each need the user's tap-approval in Casa, and the card shows the real recipients. A sender's text alone cannot send mail or change a filter.
- Google's own protections stay in force: the plugin never answers a Google confirmation without a Casa approval behind it.

This reduces the risk; it does not remove it. Treat approval cards as the safeguard, and read them.

## License

[MIT](LICENSE) — copyright (c) 2026 Nicola Bonzanni.

The MIT license covers this plugin's own code (`server/*.py`, `skills/`, `tests/`, and the manifests). It does **not** cover `server/vendor/`, which vendors 44 third-party Python packages so the plugin can run without a network install step. Those packages remain under their own licenses (Apache-2.0, MIT, BSD and others); each ships its license text in its `*.dist-info/` directory — most under `*.dist-info/licenses/`, a few as `*.dist-info/LICENSE`.

**Platform constraint:** `server/vendor/` contains compiled extension modules built for **CPython 3.11 on linux x86_64** (`_cffi_backend`, `pydantic_core`, `charset_normalizer`, `cryptography`, `protobuf`, `rpds`). The vendored tree will not import on another Python version or architecture, so a deployment or fork targeting anything else must re-vendor it from `server/requirements.txt`.

## Disclaimer

Not affiliated with, endorsed by, or sponsored by Google. "Gmail" is a trademark of Google LLC.
