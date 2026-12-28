# Security Policy

Nojoin is in active development, and every release should be treated as pre-release. The maintainers accept no responsibility for data loss or security breaches arising from its use. If you expose Nojoin on a public URL, put it behind a VPN or a reverse proxy you control.

## Supported Versions

Only the latest release receives security fixes.

| Version | Supported          |
| ------- | ------------------ |
| latest  | :white_check_mark: |

## Reporting a Vulnerability

Report vulnerabilities privately. Do not open a public issue or discuss a vulnerability in public before it is fixed.

### Private Reporting Channel

Use GitHub's [Private Vulnerability Reporting](https://github.com/Valtora/Nojoin/security/advisories/new). Include a description, steps to reproduce, and any proof of concept or exploit code.

### Expected Workflow

1. **Acknowledgement:** you get a first response within 48 hours.
2. **Evaluation:** the maintainers establish the severity and scope.
3. **Remediation:** a confirmed vulnerability gets a patch, a draft security advisory and a release.
4. **Disclosure:** once the fix is released, disclosure is coordinated through a GitHub Security Advisory that credits the reporter.

## Operator Rules

- Set `FIRST_RUN_PASSWORD`, `POSTGRES_PASSWORD` and `REDIS_PASSWORD` to long random values before first start ([DEPLOYMENT.md](DEPLOYMENT.md#configure-env)).
- Keep the encryption key unchanged, whether it is a value in `DATA_ENCRYPTION_KEY` or the generated `data/.data_encryption_key`, since changing it makes the secrets it protects unreadable ([DEPLOYMENT.md](DEPLOYMENT.md#data_encryption_key-guidance)).
- Make sure reverse proxies, ingress layers and HTTP logging do not record `Authorization` headers or setup request bodies.
- Keep one-time codes in request URLs out of your proxy's access log: `code`, `state` and `session_state` on the calendar sign-in callback, `invite` on an invitation link, and `validationToken` on the Microsoft calendar webhook. Mask those query parameters, or log the path without the query string. The API's access log and the bundled proxy's mask them, along with `api_key`, the standard OAuth token parameters and the code in `/api/v1/invitations/validate/<code>`, and leave the rest of each line as it was.
- Set `WEB_APP_URL` to the exact public HTTPS origin, and configure the proxy and `NOJOIN_TRUSTED_PROXIES` as [DEPLOYMENT.md](DEPLOYMENT.md#reverse-proxy-requirements) describes. Without the trusted proxy list, every client behind the proxy shares one rate-limit bucket.
- Treat backup archives as secrets. They hold every password hash and the calendar credentials in decrypted form ([BACKUP_RESTORE.md](BACKUP_RESTORE.md)).
- Verify image signatures before deploying ([DEPLOYMENT.md](DEPLOYMENT.md#verifying-an-image-before-deploying)), and subscribe to the repository's releases and security advisories.

## First-Run Bootstrap Protection

First-run setup needs the operator's `FIRST_RUN_PASSWORD`, which the web client sends in the `Authorization` header with the `Bootstrap` scheme. If the variable is unset, or still holds the example value from `.env.example`, setup stays closed until it holds a value of your own and the stack is restarted.

- The password works only while the system is uninitialised. The wizard creates the owner account partway through and signs in, and the server refuses the bootstrap credential from then on.
- One owner is created. If two browsers submit the account step at the same moment, the server creates the first and refuses the second with the same `403`.
- The setup surface does not reveal whether the system is initialised. The sign-in page never mentions setup, `/setup` shows the same password prompt in every state, and every anonymous denial returns the same `403` (`First-run setup access denied.`) whether the password is wrong, unset, or the system is already set up. The reason goes to the server log only, and while the system is uninitialised the API startup log points to `/setup`.
- Entering the example `FIRST_RUN_PASSWORD` gets a `403` of its own, which the wizard turns into a request to set your own value. It depends only on the password entered, never on the system's state or the configured value, so it says nothing about the system.
- Setup requests are rate limited per client address before any state-dependent check, so throttling is the same in every state.
- The password is never returned by the API or stored in Nojoin's configuration.
- Application logs redact `Authorization`, cookies, bootstrap credentials, passwords, tokens and API-key fields. A failed AI provider call is logged with the provider's reason on one line, with no key, URL or server address in it ([ARCHITECTURE.md](ARCHITECTURE.md#ai-calls), #1047).

The api and worker startup logs, and the web app once you are signed in, warn when `FIRST_RUN_PASSWORD`, `DATA_ENCRYPTION_KEY`, `REDIS_PASSWORD` or `POSTGRES_PASSWORD` still holds the template placeholder. The warnings do not block startup. Setup refuses the placeholder `FIRST_RUN_PASSWORD`, as above, and an install that is already set up no longer uses that variable.

## Passwords, Sign-In and Rate Limits

Passwords are hashed with Argon2 and need at least eight characters, not all of them whitespace. Sign-in checks the password against an Argon2 hash even when no account has the username given, so an unknown username takes as long to refuse as a wrong password and the timing does not tell which usernames exist. Registration needs an invitation code, made by an account that is still an active Owner, Admin or superuser. Losing that right revokes the account's open invitations, and the check runs again at registration. After an admin password reset, the API accepts only three requests from that user until they choose a new password: reading their own profile, changing the password and signing out.

A new or changed username is trimmed and Unicode-normalised, holds no control, format or other invisible character, and is refused when another account has it in different capitals. The API holds one database lock while it checks and saves the name, so two requests at once cannot make such a pair. Usernames stored before these rules, or restored from a backup, are kept as they are. Letters of different alphabets that look alike count as different.

These endpoints are rate limited per client address. An IPv6 client counts by its /64 network, since one device can use any address inside it. A private or link-local IPv6 address, such as a Tailscale device's, counts by itself, and one that carries the client's IPv4 address, as behind NAT64, counts as that IPv4 address:

| Endpoint | Limit |
| --- | --- |
| Sign-in (session and API token combined) | 10 per 10 minutes |
| Password change, per user | 10 per 10 minutes |
| Registration | 10 per hour |
| Invitation check | 30 per 10 minutes |
| First-run setup | 60 per 10 minutes |
| Single sign-on callback | 30 per 10 minutes |
| OAuth client registration | 10 per 10 minutes |
| OAuth token | 60 per 10 minutes |
| Anonymous MCP requests, with `MCP_ANONYMOUS_DISCOVERY=true` | 30 per minute |
| Calendar webhooks, per provider | 300 per minute |

## Terms of Use Acceptance

Every account except the setup account accepts the terms of use ([LEGAL.md](LEGAL.md)) once, before it can record ([ADMIN.md](ADMIN.md#terms-of-use)). The setup account is told apart by its superuser rights. The web app cannot grant them, and a superuser who grants them to another account through the API exempts that account as well.

- Until an account has accepted, the API refuses it a new capture or import with `403` and the detail `{"code": "legal_acceptance_required", "message": "..."}`, whether it presents the session cookie or an API token. The refused routes are `POST /api/v1/recordings/init`, `/recordings/import`, `/recordings/import/chunked/init`, `/recordings/import/joined/init` and `/recordings/upload`, the five that create a recording from audio. The check runs in each route's body, so code that calls a route function directly cannot skip it.
- Everything else stays open to the account, reading included. So do the segments, pause, resume, finalize and discard of a capture or import that already exists, and a capture running when an installation upgrades ends normally. MCP tokens never reach these routes, and no MCP tool records or imports.
- `POST /api/v1/users/me/legal-acceptance` records the acceptance, for the signed-in account only and from a browser session only, where the terms are shown; an API token gets `403`. It stamps the time once, in UTC from the server's clock, in `users.legal_accepted_at`, and a repeat changes nothing. No other route, an administrator's included, sets or clears the time.
- An account with a temporary password changes it first: the API refuses the acceptance until it does, so the terms are accepted under the account's own password.
- `/users/me`, the users list and both sign-in responses carry `legal_acceptance_required`, so an API client can tell before it tries.

## Single Sign-On

Nojoin signs people in through an OpenID Connect provider when an administrator configures one ([ADMIN.md](ADMIN.md#single-sign-on)). It is a relying party using the authorization code flow with PKCE (`S256`).

- `GET /api/v1/login/oidc/start` signs the `state`, a `nonce` and the PKCE verifier into a short-lived token (10 minutes) and sets it as the `nojoin_oidc_state` cookie: `Secure`, `HttpOnly`, `SameSite=Lax`, scoped to `/api/v1/login/oidc`. The callback refuses a `state` that does not match the cookie, and clears the cookie either way.
- The ID token must be signed with an asymmetric algorithm under a key from the provider's JWKS. Nojoin checks `iss`, `aud`, `exp`, `iat` and the `nonce`, and `azp` when the token names several audiences or carries one. Groups missing from the ID token are read from the userinfo endpoint, whose `sub` must match.
- An identity is matched to an account by issuer and subject alone, never by email address or username, so an account at the provider cannot take over a Nojoin account that shares its email.
- Linking an existing account (`POST /api/v1/login/oidc/link`) needs a signed-in browser session and sends the person to the provider with `prompt=login`, so a session left open on someone else's computer cannot be linked to the wrong identity. An account links to at most one identity.
- An account the provider created has no usable password: `PUT /api/v1/users/me/password` refuses it with `403` and the code `sso_account_has_no_password`, and an administrator cannot set one.
- The provider creates no account while the installation has none, and the callback answers with the code `sso_setup_required`. First-run setup, behind `FIRST_RUN_PASSWORD`, runs only while no account exists, and startup promotes the first account to Owner when there is none, so an account created first would take setup's place.
- When `NOJOIN_OIDC_ADMIN_GROUPS` changes an account's role at sign-in, its `token_version` is bumped, which ends its other sessions and tokens, and an account that is no longer an administrator has its open invitations revoked. An Owner's role never changes through the provider.
- `NOJOIN_PASSWORD_LOGIN=owner_only` or `disabled` makes the password sign-in refuse the other accounts with `403` and the code `password_login_disabled`, and closes registration through invitations. With `disabled` the check runs before the password is, so the answer says nothing about whether a password was right. The api refuses to start with `disabled` and no provider configured.
- A failed callback redirects to the sign-in page with an error code only. The reason, with the subject but no tokens, goes to the api log.

## Shared Meetings

An owner can share a meeting with another user or with a provider group, to view or to edit. The owner is `recordings.user_id`, and every other account gets the highest level among the shares that apply to it ([USAGE.md](USAGE.md#sharing-a-meeting)).

- A route that serves a shared meeting declares the level it needs. A route that does not keeps the owner-only check, so a route added later stays closed to everyone but the owner until it opts in. `backend/tests/test_recording_access_matrix.py` calls every route that declares a level as owner, editor, viewer and stranger.
- A stranger gets `404`, the same answer as for a meeting that does not exist, so sharing reveals nothing. An account with too low a level gets `403` with the detail `insufficient_access`. The matrix test sends each route a valid request, so the call reaches the access check rather than stopping at validation.
- While the owner has a meeting archived or in the bin, every share of it counts as view (`shelved_cap`). Anyone it is shared with can ask for it back with `POST /api/v1/recordings/{id}/shares/me/restore-request`, which adds a task to the owner's own list. A `recording_restore_requests` row keeps it to one open ask per meeting and kind, and restoring the meeting completes the task. Deleting the meeting for good completes it with a note, and an ask is withdrawn, its task completed with a note and its row removed, once the person who asked can no longer open the meeting.
- When an account can no longer open a meeting shared with it (the share removed or left, or a sign-in that drops the group), its tasks that link the meeting keep the name it had then (`user_task_recordings.recording_name`, settled by `services/share_endings.py`). The tasks API then gives that name with `can_open: false`, no status or length, and the archive and bin flags false, so the owner's later renames and moves do not reach it. The owner and current sharees get the live meeting.
- Deleting, archiving, reprocessing, recording controls, calendar links, voiceprints, adding people to the owner's **People** and sharing stay with the owner. Only the owner's own link offers a speaker's voiceprint to a person: when an editor names or links a speaker, in the app or through MCP, or moves a line onto one, the person's voiceprint is neither blended nor given its first one. The link is still checked against that voiceprint, so a voice that doesn't match stays out of a later rebuild of it. Note generation, AI analyses and the visual analysis of uploaded documents and note pictures are open to editors and run on the AI settings of whoever uploads or starts them, never the owner's. An analysis counts against that person's daily allowance.
- Notes saves are checked against the revision the edited text started from, with the transcript row locked for the check, so of two saves from the same base the second is refused with `409` rather than overwriting the first.
- Meeting Chat never saves notes. When it is asked to change them, what the model writes is kept with the asker's own answer as a proposal, and the asker is shown the lines that would change, with characters that show nothing left out of what the model wrote. Only their **Accept** saves it, at the edit level and with the same revision check, whichever provider wrote it.
- An editor links a speaker only to a person already linked in that meeting (`people_in_reach` in `services/recording_access.py`), whether by name or by id. Any other name stays local to the meeting, so an editor can neither see nor add to the rest of the owner's library.
- A person's contact details (title, company, email, phone number, notes and tags) are left out of a shared meeting's speaker data for everyone but the owner, and the MCP `get_speakers` tool gives anyone else a person's id and name alone. Their usual speaking figures come from the owner's other meetings, so the analytics, exports and `get_meeting_analytics` give them to the owner alone.
- The stored reason that notes, an AI analysis, Meeting Edge or the transcription failed can quote the AI provider or the transcription endpoint, carry an exception's text, or name the provider, model or account of whoever ran it. So can the step a failed run stopped at, and a document's or a note's file's parse warning or the message of a parse that failed. The owner and editors read them. Anyone viewing gets the status with a fixed line in its place, in the meeting's details, the recordings list, its analytics, documents, notes and exports, and the MCP tools (`ai_failure_for_caller` in `services/caller_level.py`).
- That rule, and the one that leaves out a person's contact details, rests on the level a request resolves for the caller, kept for the request by `note_caller_access` in `services/recording_access.py`. A read that resolved none gets what someone viewing gets, so a read added later that skips the access check fails closed. The owner-only loaders for recordings and speakers (`_get_owned_recording`) note the owner, and the recordings list reads each meeting at the caller's level on it (`caller_access`).
- During a capture, the live AI notices on the recording's details go only to the owner and editors. Each names the provider and model of the owner's AI settings and who can fix them, which someone viewing cannot. A notice about the owner's own subscription sends only the owner to reconnect it, and tells anyone else it is the owner's to fix.
- A user can share with a group only when they are in it themselves. Group membership comes from the provider at sign-in and is not checked with the provider in between.
- MCP tools act with the caller's access: they list and search the caller's own and shared meetings, and each tool checks the level it needs, as the web app's routes do. Meeting chat and tags stay with each user, a tag filter matches the caller's own tags only, and a chat answer runs on the asker's own AI settings.

## Browser Session Request Protection

The browser session is a `Secure`, `HttpOnly`, `SameSite=Lax` cookie that lasts 12 hours. A cookie-authenticated request with an unsafe method (anything but `GET`, `HEAD` or `OPTIONS`) must carry an `Origin` header, or failing that a `Referer`, that matches the trusted web origin, `WEB_APP_URL` ([DEPLOYMENT.md](DEPLOYMENT.md#remote-access-and-trusted-public-origin)). Otherwise it is refused with `403`. Session sign-in is held to the same rule, and so is every WebSocket handshake that authenticates with the cookie, although it is a `GET`: CORS does not apply to WebSockets, so without the check any page could open one with the visitor's cookie. Requests and handshakes that present a bearer token in the `Authorization` header are not origin-checked.

`SameSite=Lax` keeps top-level redirects such as OAuth callbacks working, so a `GET` request must never change state.

The API also refuses plain HTTP: a safe request is redirected to the HTTPS origin and an unsafe one gets `400`. It rejects a `Host` header naming anything other than the `WEB_APP_URL` host or a loopback address, answers CORS only for that origin and the local development origins, and serves its OpenAPI schema and docs only to signed-in users.

The bundled nginx sends `Strict-Transport-Security: max-age=31536000` on every HTTPS response. It omits `includeSubDomains`, so the policy covers Nojoin's hostname and not its sibling hosts, and browsers apply it only over a trusted certificate ([DEPLOYMENT.md](DEPLOYMENT.md#hsts-and-other-security-headers)). The web app sends its own `Content-Security-Policy`, with a per-request nonce for scripts and styles, plus `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy` and `Permissions-Policy`. Besides Nojoin's own origin, the policy allows `data:` images, `blob:` media and, when the frontend was built with an absolute `NEXT_PUBLIC_API_URL`, the API origin, for requests, the log viewer's WebSocket, recordings and the images of notes' files. Every page gets the policy, a path that ends in a file extension such as `/recordings/12.png` included. Only Next's built files under `/_next/static/` and `/_next/image` and the files in `frontend/public/` (`/assets/`, `/audio-worklets/`, `/dictionaries/`, `/styles/`, `/favicon.ico` and `/manifest.webmanifest`) go without it. For `/api/`, `/mcp` and the OAuth discovery documents, nginx adds a `default-src 'none'` policy and the same headers, without `Permissions-Policy` on the MCP routes.

The bundled nginx compresses the API's JSON, but not the replies that can hold a secret. When a secret and text an outsider chose are compressed together, the size of the reply can give the secret away (the BREACH attack). Sign-in, sessions, MCP and subscription sign-in, accounts, first-run setup, settings, invitations, the calendar and a new recording's upload token are therefore sent uncompressed. A test reads the API's own schema. A compressed route that declares a token or a password fails it, and so does one that does not declare what it returns, until somebody has read it and listed it.

Every page except the OAuth consent page also sends `Cross-Origin-Opener-Policy: same-origin`. A page on another site that Nojoin opens, from a link in the notes say, gets no handle on the Nojoin tab, and a site that opens Nojoin gets none on the Nojoin window. The consent page goes without it because an MCP client may open it in a popup and wait for the redirect back to its own site through `window.opener` or `popup.closed`, which the header would cut off. Its detour through a password change stays inside that page, as the app moves between its pages without loading a new document.

## Links in Notes and Chat

Meeting notes and chat answers are Markdown, and the raw HTML in them is parsed, because notes keep underlined text, line breaks in table cells and tables with several paragraphs in a cell as HTML. Their text can come from an editor of a shared meeting, or from a model repeating a transcript or a document, so the HTML is treated as untrusted.

- A link keeps only its address and its title. It always renders with Nojoin's own `target="_blank"`, `rel="noopener noreferrer"` and class, whatever the HTML gave it, so it cannot reach the Nojoin tab or be styled over the page.
- Only an absolute `http`, `https` or `mailto` address becomes a link. Anything else, a relative path or another scheme, stays as text.
- A link clicked in notes being edited opens with `window.open` and `noopener,noreferrer`. In notes that cannot be edited and in chat, the browser follows the link with the attributes above.
- No other element keeps a class or a style from the HTML, apart from a code block's language and a table cell's alignment, which are read as values. Elements that notes have no use for, such as `div`, `span`, `img` and `iframe`, are dropped and their text kept.

The dashboard's **Join** and **Join meeting** open a calendar event's meeting link only when it is an `http` or `https` address, and Proton links are cleaned on sync, as Google and Microsoft ones are.

## Standard JWT Containment

Nojoin issues three kinds of JWT: browser sessions (12 hours), API tokens from `POST /api/v1/login/access-token` (1 hour) and MCP connector tokens (1 hour). Each carries a unique `jti`, an `iat`, the account's id in `uid` and a `tv` claim copied from the user's `token_version`, and each can be cut off before it expires.

- A token finds its account by `uid`, since an account's id is never reassigned. `sub` still holds the username, for anything that reads the claims, but plays no part in finding the account, because a username can change and a deleted account's name can be taken again. A token is also refused by an account created after the token was issued.
- Tokens issued before 4.0.0 carry no `uid` and find their account by username. They keep working until they expire, so the upgrade signs nobody out, but only for an account created before they were issued, and their `tv` is checked as usual.
- A deactivated account's tokens are refused with `401`, as an ended session is.
- A token whose `tv` no longer matches the user record is rejected. `token_version` is bumped when users change their own password or username, when an admin resets a password, changes a username or deactivates an account, and by two endpoints:
  - `POST /api/v1/users/me/sessions/revoke-all` invalidates every session and API token of the caller, the current session included.
  - `POST /api/v1/users/{user_id}/sessions/revoke-all` does the same for another user. Admins and owners may call it, and only an owner may revoke an owner's sessions.
- Each bump also revokes all of the user's MCP connector grants ([MCP Connector Access](#mcp-connector-access)).
- `POST /api/v1/login/logout` adds the session's `jti` to a server-side denylist (`revoked_jwts`), so a copy of the cookie stops working at once. The web app removes its notification history from the browser before the session ends, and sends `POST /api/v1/login/clear-cache`, whose answer (`Clear-Site-Data: "cache"`) has the browser drop its cached recordings, images and documents. That is a request of its own because a browser may go through its whole cache before it accepts the answer, and signing out does not wait for it. The sign-in page sends it too when an account had been signed in there, so a session that ends by itself leaves no cached recordings either. If the server does not confirm the sign-out within 10 seconds, the page stays open and says that the browser may still be signed in. Recorded audio that still waits to be uploaded stays, for its owner alone.

## JWT Signing Key Rotation

The api signs every token with HS256 using a keyring at `<user_data>/.secret_keys.json` (`data/.secret_keys.json` in the default deployment). The keyring holds an active key id (`kid`) and any older keys still trusted. Each token names its `kid` in its header, and a token with an unknown `kid` is rejected. Verification also refuses any other algorithm (including `none` and asymmetric ones), a malformed header, an expired token and an `iat` in the future, with no clock-skew leeway.

- **Rotation.** With shell access, call `backend.core.security.rotate_signing_key()`. It makes a new active key and keeps the old ones, so tokens already issued keep verifying until they expire. Then `prune_signing_keys(keep_kids)` removes retired keys, and any token they signed stops verifying immediately.
- **Static key.** Setting `SECRET_KEY` replaces the keyring with one static key and disables rotation. Use at least 256 bits of randomness, for example `openssl rand -hex 32`, as RFC 7518 requires for HS256. A shorter key still works, but PyJWT logs an `InsecureKeyLengthWarning`. The compose template does not pass `SECRET_KEY` to the api, so add it to the api service's `environment` if you use it.

If the key file is empty, malformed, unreadable or a directory, the api still starts but logs an error that names the file and the fix. Until it is fixed, sign-in fails with a message pointing to the api log, and every token is rejected.

| Problem | Fix |
| --- | --- |
| Empty or malformed key file (for example a blank file left by a full disk) | Delete the named file and restart. A new key is generated and everyone has to sign in again. |
| Unreadable key file | Give the api read and write access to the data directory. |
| Key file is a directory, usually left by a Docker bind mount of a host file that did not exist | Remove the directory and that bind mount, then restart. |

## Encryption at Rest

Nojoin encrypts these secrets in the database with a key derived from `DATA_ENCRYPTION_KEY`:

- calendar provider OAuth client secrets
- users' calendar access and refresh tokens
- a Proton connection's session UID and the salted key passphrase derived from the user's Proton password, which opens every key on that Proton account and so could also decrypt the user's Proton Mail
- calendar push-notification channel secrets
- CLI OAuth subscription credentials

If `DATA_ENCRYPTION_KEY` is empty, as `.env.example` leaves it, Nojoin generates `data/.data_encryption_key` and uses that. The file sits beside the data it protects, so keep a copy of the key apart from copies of the database. Changing the key makes these secrets unreadable, so Nojoin never replaces the file, and refuses to encrypt or decrypt while it is empty. MCP authorization codes and refresh tokens are stored only as SHA-256 hashes. Nojoin encrypts nothing else: the database, recordings and transcripts rely on the host's own storage security.

## MCP Connector Access

The MCP connector ([MCP.md](MCP.md)) runs its own OAuth 2.1 authorization server and issues `mcp` tokens.

- An `mcp` token is bound to the `/mcp` resource and works nowhere else; every general API route rejects it.
- Grants carry `mcp:read` and, if consented to since the write tools shipped, `mcp:write`. Any other scope, including the never-released `mcp:destroy`, is refused with `invalid_scope`. An older grant without `mcp:write` keeps working for reads, and the write tools tell the user to reconnect.
- In the library, `mcp:write` changes nothing permanently: no tool deletes library data or edits a voiceprint directly (`set_speaker_name` offers a speaker's voiceprint to the person it links, as a rename in the app does, and only in the user's own meetings), assistants cannot write AI notes directly, and the strongest deletion is moving a recording to the bin. Transcript corrections and speaker names made through MCP are labelled as AI edits in the app. `regenerate_notes` and `analyse_meeting` spend the user's own AI provider quota, and their tool descriptions say so.
- `mcp:write` alone also authorises calendar writes on calendars Nojoin can write to (Proton today): creating, changing and cancelling events at the provider, where a cancelled event is removed, and answering invitations. They email other people only when the call asks (`notify_attendees`, off by default), and a create, update or cancel that would email anyone, or an answer to an invitation that would email the organiser a note, waits for the user's approval in the web app: Nojoin stores the checked call and sends nothing to the provider or to anyone's inbox until the user approves it, from a browser session only (an API token is refused, and a connector token is not accepted by the API at all). Approval runs the stored call once, as the user, after checking again that the calendar is writable, that the app that asked still holds write access, and that neither the event nor its recipients changed; one conditional update decides each request, so two approvals, or an approval and a decline, cannot both act. A request expires unsent after 24 hours. An answer to an invitation without a note does not wait: its reply carries only the answer, to the organiser, unless the call turns `notify_organiser` off. Every calendar write past its argument checks is logged in the user's change log (`mcp_write_audit`, kept 12 months), which lists who was emailed and keeps a cancelled event's last state. Refusals reach the assistant as a JSON error object, and the call log keeps only the error code, never its details, which can hold addresses.
- Authorization codes are single-use, PKCE-bound (S256 only) and expire after 60 seconds. The exchange locks the code's row, so of two exchanges of one code sent together the second waits for the first and is refused. Refresh tokens last 180 days and rotate on every use. Reusing a rotated refresh token revokes the whole grant, and so does exchanging a used code again with its verifier.
- Dynamic client registration is open, as the MCP specification requires, but rate limited. It accepts only public PKCE clients with HTTPS or loopback HTTP redirect URIs, and a registration grants nothing: every grant needs consent from a signed-in user on an origin-checked page.
- Users list and revoke grants under **Settings > Integrations > Connected apps**. Every request to `/mcp` checks that the token's grant is still live, so revoking a grant, for whatever reason, ends the app's access at its next request. A refresh in flight when the grant is revoked has its new token revoked too.
- The consent page names an app from the host its redirect URI sends the browser to, never from the `client_name` it registered with, which any client can choose. **Connected apps**, **Pending approvals** and **Changes made by assistants** name it the same way, from the redirect URIs its client registered (`services/oauth_client_identity.py`). A client with several takes the label of the least trusted, because the grant may have come back through any of them, and one whose client can no longer be found reads as unverified. Only a verified app is called by its product's name; any other is described as an app on this computer or an unverified app, with the name it gave shown as its own.
- Every `token_version` bump ([above](#standard-jwt-containment)) cuts off all of the user's connections at once. The new version rejects their access tokens, and the same transaction revokes every grant, because a refresh token carries no `tv`. A refresh racing the bump either finishes first and has its new token revoked, or waits and is refused. Each client then needs a fresh consent.
- A user who must change their password before consenting is sent to `/settings/profile` and back to the consent page afterwards. The return target must resolve to `/oauth/authorize` on Nojoin's own origin, so a crafted link can at most open a consent screen.
- By default every unauthenticated request to `/mcp` gets `401` with a `WWW-Authenticate: Bearer resource_metadata="…"` challenge (RFC 9728), so clients detect that sign-in is required before any tool can be used. `MCP_ANONYMOUS_DISCOVERY=true` (default `false`) lets `/mcp` answer five JSON-RPC methods without a token (`initialize`, `notifications/initialized`, `ping`, `tools/list` and `tools/call`), for Codex Desktop setups that cannot start OAuth from a bare `401`. An anonymous `tools/call` then gets an in-band authentication challenge and runs nothing. The only data disclosed is generic tool metadata, the same on every deployment and published in MCP.md, and any other request, malformed ones included, still gets `401`. Only `true`, `1`, `yes` or `on` turns it on.
- `MCP_ENABLED=false` removes the connector: `/mcp`, the OAuth endpoints and the discovery documents all return `404` ([DEPLOYMENT.md](DEPLOYMENT.md#configure-env)).

## CLI OAuth Subscription Access

Each user can route their AI inference through their own **Claude** (Pro/Max) or **ChatGPT** (Plus/Pro) subscription (the per-user **CLI OAuth** route, off until the user connects one). This is an accepted risk: it uses a consumer subscription contrary to the provider's terms (Anthropic's, or OpenAI's for ChatGPT and Codex).

- The subscription token is encrypted at rest, one row per user and provider. It is never stored in user settings, logged or returned by the API.
- Inference runs as a single-turn subprocess on the `worker-io` lane (`worker-parse` for documents), as uid 10001, under a wall-clock timeout, with tools off, so the turn's result is text.
  - Claude: the Claude Code CLI is offered no tools. The Agent SDK gives it an empty tool list, and it loads no MCP server and no settings file. The prompt goes to the model as it was written: a file path or a command in it is only text. Whatever the prompt holds, the turn can therefore only produce text. The CLI does not save its sessions, and makes no calls beyond the turn itself.
  - ChatGPT: `codex exec` runs with every tool switched off through Codex's own settings, passed on its command line: the shell and code mode, `apply_patch`, web search, image viewing, sub-agents, goals, image generation, connectors, plugins and MCP servers, browser and computer use, and the user-input tools. Its `--sandbox read-only` flag does not do this, since it only sets the policy for commands the model asks to run. Codex also gets `--strict-config`, so a release that no longer recognises one of those settings refuses to start rather than run with a tool on. Images for document parsing are attached to the prompt with `--image`, which needs no tool.
  - Where the kernel supports Landlock (Linux 5.13 or later) and the container runtime allows it, as Docker's default profile does, either CLI, and anything it starts during a turn, runs under a Landlock ruleset. It can read the system directories and the CA files its environment names, and write only that user's two directories for that CLI under `data/cli-oauth/` and, for Claude, a temporary directory deleted after the turn. It can read nothing else in the application directory, `data/` and other users' directories included, nor the worker process's environment or memory. On Linux 6.7 or later it can connect only to TCP ports 443 and 53 and the port of a configured proxy, and on 6.12 or later it cannot signal processes outside the ruleset. Without Landlock the worker logs a warning once for each CLI, which then runs with its tools off but without these limits.
  - Both CLIs are checked for tools as installed. The check runs the real CLI through Nojoin's own driver against a fake provider and fails if a request offers a tool; for Claude it also fails if the process receives a variable outside the allowlist below, or if the prompt is not passed on as written. CI has no CLI to run it on, so every release runs it inside the worker-io image it built, before pushing anything, and `scripts/check_cli_tools.py` runs it on any worker-io image ([DEVELOPMENT.md](DEVELOPMENT.md#release-gates)).
- Each CLI's environment is built from an allowlist: `PATH`, the locale and time zone, and the CA bundle and proxy variables. For Claude, `CLAUDE_CODE_OAUTH_TOKEN` is added, `HOME` is that user's Claude directory, the temporary directory is the turn's own, and the Agent SDK adds the variables it talks to the CLI with. For ChatGPT, `HOME` and `CODEX_HOME` are that user's Codex directory. Every other worker setting is left out, the database and Redis URLs, `DATA_ENCRYPTION_KEY` and the install-wide provider keys among them, so an install-wide key cannot take precedence over the user's subscription. Unit tests lock both.
- A user has one ChatGPT sign-in at a time, since each holds a worker slot until it is approved, fails or lapses after 15 minutes. Starting again replaces the one before, which ends within a few seconds. Starting a sign-in, for either provider, is limited to 10 attempts in 10 minutes for each user and client address.
- Any failure, an exhausted usage limit included, falls back to the server's primary and then secondary provider.
- Usage records hold only a daily per-user rollup of token and request counts and the latest rate-limit reading. Prompt and response content is never stored.
- Disconnecting under **Settings > Your AI** deletes the encrypted credential and the user's CLI working directory.
- Both CLIs are installed unpinned, so each image build takes the latest release. The build verifies them against the npm registry's signatures and provenance attestations and fails if either does not verify. It records the installed versions at `/usr/local/share/nojoin/cli-versions.json`, and the SBOM attestation carries them too.

## Browser Capture Security

- Capture endpoints authenticate with the session cookie or an API token, apply the origin check above to the cookie, and enforce recording ownership on every init, segment, pause, resume, discard and finalize request. Init is refused until the account has accepted the terms of use ([above](#terms-of-use-acceptance)).
- The browser mediates capture permissions. Nojoin cannot capture the screen, a tab, system audio or the microphone unless the user grants it in the browser's picker.
- Each user can have one capture in progress or paused at a time. When a tab loses its own capture before any audio reached the server, Nojoin discards it through the same ownership-checked endpoint as a manual discard, so it never touches another user's recording. A tab that lost it to a reload or a close sends the capture epoch it held, so the server refuses the discard once another tab or device has taken the capture over.
- A capture still marked as uploading can be resumed from another tab or device only once the server has received nothing from it for two minutes (`capture_looks_stalled` in `backend/models/recording.py`), so a capture that is uploading cannot be taken over by mistake. A resume that sends the current capture epoch (below) as `reclaim_epoch` takes it over at once. That is an operation the owner's session is authorised for, not a privilege: the epoch is a small counter, not a secret, and any client of the owner's could send it. The client uses it only as a reload convention, keeping the epoch it held in per-tab `sessionStorage` and offering the capture back at once only while the recording's `capture_epoch` still matches. It never authenticates a tab or device. What it does is fence stale pages: the takeover issues the next epoch, so the old page's late requests and any duplicate tab holding the old epoch are refused. The Web Locks that keep a second tab of the same browser from offering the capture are browser-local hints, which the server never sees. Nothing pauses, finalizes or discards such a capture automatically; its owner chooses in the resume-or-discard dialog.
- Taking a capture over issues a new capture epoch (`recordings.capture_epoch`). From then on the server refuses the segments, pause, resume, finalize and discard of the tab that held it, so that tab can neither overwrite the audio recorded since nor end or delete the capture under the tab now running it. A stop or discard from the resume-or-discard dialog, the recording's header while it offers the capture, or the recordings list for a capture this tab is offered, carries the offer's epoch, so once another tab or device has taken the capture over since the offer it is refused, as that offer's Resume is. Requests without an epoch, from tabs on an older build and from the recordings list for a recording this tab is not offered, are not checked. Once a capture has been stopped, a discard that carries an epoch is refused as well, so neither a tab whose capture was stopped elsewhere nor a stale offer can delete the meeting being processed.
- From the live controls and the resume-or-discard dialog, the client lets only the tab holding a capture, or one the dialog offered it to, stop or discard it. This guards against mistakes, not access: the server accepts a finalize or discard without an epoch from any of the owner's sessions.
- Segments the server has not yet acknowledged are kept in the browser's IndexedDB storage for the Nojoin origin, unencrypted like any other site data, until they are acknowledged, the recording is discarded or finalized from that browser, or they can no longer join it: that browser resumes or stops it after it was resumed elsewhere, its capture continues or is stopped elsewhere, or the server reports the recording finished. Audio that can no longer join is joined into one FLAC file and kept in a second database (`nojoin-left-out-audio`) with the id of the account it was recorded under. It is offered for download only while that account is signed in, and removed once downloaded or deleted, or seven days after it was left out, whichever account is signed in then. Each records the id of the account it belongs to, and a recording the server says does not exist has its segments removed only while the browser is signed in as that account, since another account gets the same answer for a recording it cannot see. Only the recording's owner can upload them, and clearing the site's data deletes them.
- When the session ends during a capture, because it expired, was signed out or was revoked, the capturing tab does not reload to the sign-in page. It keeps recording into that IndexedDB queue and asks for the password in a dialog, which signs in through the same `POST /api/v1/login/session` endpoint, rate limit and origin check as the sign-in page. Nothing uploads until the server accepts a new session for the account that started the recording, so a sign-in as another account, in the dialog or in another tab, never resumes it. The session lifetime does not change. What the page already showed stays on screen behind the dialog until then.
- Notes not saved yet, and text left in the note box, are kept, where the browser allows, in its IndexedDB storage (`nojoin-notes`), unencrypted like any other site data, under the recording and the id of the account they belong to, with each note's id and write token. A write token is not a credential. It only lets the server recognise a retried write as the same one, and every notes request still needs a session for the recording's owner. A record is removed once its notes are saved or discarded, the server has confirmed each discard, the box is empty and it holds no note of a kind only a later version can send. A page writes its record only while its session is that account. Each time a page learns from the server (`/users/me`) which account is signed in, every other account's records are removed. Signing out removes them all, waiting at most 2 seconds for the browser before going to the sign-in page; a browser that answers later can keep them until the next such removal. Where the browser has BroadcastChannel, a tab tells the browser's other open tabs of both, and each repeats the removal after any write of its own: a sign-out stops every tab storing notes until a sign-in as its account is accepted in it or in another tab, and a removal stops a tab storing for the removed account until that account is signed in again in this browser. Without it, another open tab goes on storing its own unsaved notes until it learns of the change from the server itself. A tab that has stopped storing keeps its notes in memory only. A record is read back, and its notes sent, only when its recording is opened again in that browser; the recordings list only reads which recordings the signed-in account has a record for, to mark them. One for a recording never reopened, or since deleted for good, stays until one of the above removes it. Two tabs on one recording share its record and the last to write wins, so a tab opened while another is live on the recording can restore that tab's half-typed text. The stored copy only covers a crash, a closed tab or an ended session: while anything is unsent, the browser asks before the page closes, stored or not, where it supports that; where it doesn't (iOS Safari), the stored copy is what covers a closed tab. Clearing the site's data deletes them.
- A page holding unsaved notes, or text in the note box, holds sign-in in place as a capture does: an ended session opens the same dialog instead of reloading to the sign-in page, and the notes are sent only once the server accepts a new session for the account that wrote them. The dialog's sign-in counts only once `/users/me` names that account by id, so the same account under a new name counts and another account given its old name does not. What the page already showed stays on screen behind the dialog until then. Unlike a capture's dialog, this one also offers to leave for the sign-in page. The browser asks first, where it supports that, and signing in there as a different account removes the notes stored in this browser.
- The shared tab, window or screen's video is read only when the user asks for a capture, by its button or its shortcut, which saves one still on a note ([USAGE.md](USAGE.md#captures)). Nothing samples it otherwise, and no video is kept. A file on a note may be of any type, within the documents' size limit, and is owned through its recording. Only a format the parser reads can be switched on, and only then is it parsed and sent to the AI provider; SVG, HTML and XML never are. A PNG or JPEG starts switched on, so a still goes to the AI provider of whoever added it unless they switch it off, and one added during a live capture is not read or sent until the capture stops. Every download is `Content-Disposition: attachment` with `X-Content-Type-Options: nosniff`, and anything but a PNG or JPEG is served as `application/octet-stream`, so nothing a user attaches renders or runs in the app's origin. Only PNG and JPEG are previewed, and nothing is unpacked.
- Capture segments are accepted as FLAC, WAV, WebM, Ogg or MP4. A FLAC segment, which every current browser build sends, must decode as 16 kHz, two-channel, 16-bit audio or it is quarantined. The other formats come from tabs on an older build and from API clients. A WAV already in that format is stored as it is, and everything else is transcoded on the CPU lane before use.
- The retired Companion app's endpoints return `410 Gone` and issue no credentials.

For capture setup and troubleshooting, see [CAPTURE.md](CAPTURE.md).

## Proton Calendar

Proton offers no public calendar API, so a Proton connection uses Proton's private API, the one its own apps use, through the `nojoin-proton` helper (`proton/PROTOCOL.md`). The risks and what is kept are in [CALENDAR.md](CALENDAR.md#proton-calendar-unofficial); the user reads them before signing in.

- Proton's terms (clause 2.10) allow automated access only while it "remains indistinguishable from the standard client behavior of human users", and let Proton block access. Nojoin sends Proton requests one at a time on the usual 15-minute cadence and identifies itself honestly (`x-pm-appversion: Other`); it never poses as a Proton client.
- The user types their Proton password into Nojoin, which hands it to the helper and keeps it in no store or log. Between sign-in steps the partial session is held ten minutes in Redis, encrypted and bound to the user. Sign-in attempts are limited to five per user per ten minutes, since wrong passwords can lock a Proton account.
- The helper runs once per operation with secrets on stdin only, an allowlisted environment and a timeout that kills its process group. It writes no files and logs only an error code.
- Refresh tokens rotate on every use and are committed before anything else, under the account's advisory lock. A refused refresh, or a password changed at Proton, leaves the account **Reconnect required**.
- Backups leave the Proton session and key passphrase out ([BACKUP_RESTORE.md](BACKUP_RESTORE.md)).
- Disconnecting ends the session at Proton before Nojoin deletes everything it kept for it.

## Calendar Webhooks

Google and Microsoft call the push endpoints (`/api/v1/calendar/webhooks/google` and `/api/v1/calendar/webhooks/microsoft`) without a user session. Each notification is authenticated by a per-subscription secret encrypted at rest (the Google channel token or the Microsoft `clientState`). The payload only signals a change: the handler queues an incremental sync that runs with the account's stored tokens. Unknown or mismatched notifications are ignored, and the response never reveals whether a subscription exists.

## Container Privileges

No process in the Compose stack runs as root, and no service mounts the Docker socket. The api, the workers and the bundled nginx run as uid 10001 from their first process, the frontend as uid 1001, and PostgreSQL and Redis as their images' own users; every service drops all Linux capabilities and sets `no-new-privileges` ([DEPLOYMENT.md](DEPLOYMENT.md#container-privileges)). The admin log viewer reads log files the api and workers write, not the Docker API. An open live log is checked again every minute, and closes once its user could no longer open it: signed out, expired, deactivated or without superuser rights. `scripts/release.py` checks both before every release: no process in any container of the smoke stack has uid 0, and no container mounts a Docker socket.

Two services get less than the rest ([DEPLOYMENT.md](DEPLOYMENT.md#container-privileges)):

- **`worker-parse`**, which opens attached documents, receives only the settings a parse reads, and sees empty folders in place of the recordings, backups, uploads, restores and the TLS key. It keeps the AI provider keys and the encryption key, which visual parsing uses, and can still read the files directly in `data/`.
- **nginx and the frontend** cannot reach PostgreSQL or Redis, which sit on an internal network that only the api and the workers join.

The bundled nginx checks the sign-in of an upload or a whole transcript before it accepts the body, and allows 2 MB for most other requests ([DEPLOYMENT.md](DEPLOYMENT.md#streaming-websocket-and-upload-forwarding)).

The limit is the container boundary itself. Without user namespace remapping or rootless Docker, uid 10001 in a container is uid 10001 on the host, so a process that escaped a container would run as that unprivileged host user. An operator who wants container users mapped to an unused host range can run Docker with `userns-remap` or in rootless mode.

## Outbound Connections and Anonymous Telemetry

The server makes these outbound connections:

- **Release metadata:** the GitHub Releases API (`api.github.com`), falling back to the GHCR tag list (`ghcr.io`) and the `docs/VERSION` file on `raw.githubusercontent.com`, for the update status in Settings and the admin update notice, which asks again about hourly while an owner's or admin's tab is on screen. Results are cached for ten minutes. The notes of each release also say whether it is a security release ([Release Notes](DEVELOPMENT.md#release-notes)); the two fallbacks have no notes, so a release found only through them is not shown as one, and what GitHub said of earlier releases still counts until it answers again.
- **Models:** the transcription, diarisation and embedding models, mostly from Hugging Face, when first-run setup or an administrator prepares them, or on first use.
- **AI providers:** only when a non-local provider or a CLI OAuth subscription is in use. Local Ollama keeps inference on your own network.
- **Transcription endpoint:** only while an administrator has one of its switches on in **Settings > Transcription**, and when an administrator presses its **Test connection**. With final transcripts on, `worker-gpu` uploads the audio of every recording it processes to the chosen provider for the final transcript. With live captions on, `worker-gpu` uploads each meeting started after that in clips of at most 30 seconds while it runs, each with up to 5 seconds of the audio before it. Either goes to OVHcloud AI Endpoints (`oai.endpoints.kepler.ai.cloud.ovh.net`), Cloudflare Workers AI (`api.cloudflare.com`) or the configured OpenAI-compatible address. The provider's own terms and retention apply to that audio. **Test connection** sends one second of silence from the `api` container. Each provider's key (`OVH_AI_ENDPOINTS_TOKEN`, `CF_WORKERS_AI_TOKEN` or `TRANSCRIPTION_ENDPOINT_API_KEY`) lives only in `.env` and is sent as a bearer token. None is ever written to `config.json` or logged, and Settings shows the chosen one masked as it does the AI provider keys. The audio and the text that comes back are never logged either. Redirects are not followed. A new OpenAI-compatible address passes the outbound policy the Ollama address does: loopback, link-local and Nojoin service hostnames are refused, and a private network address is allowed. OVHcloud's and Cloudflare's addresses are fixed in the code and checked against the same policy, with private addresses refused, before each recording and test ([ADMIN.md](ADMIN.md#transcription-endpoint)).
- **Calendar providers:** only when a user connects a Google, Microsoft or Proton account. Proton's API is reached by the `nojoin-proton` helper in the `api` and `worker-io` images, at `mail.proton.me` only.
- **Anonymous telemetry:** a daily heartbeat (a random install ID and the version), and optional diagnostics every six hours, sent from `worker-io` to `telemetry.nojoin.co.uk`. Neither contains meeting content, names, hostnames, URLs, credentials or model names, and the collector stores nothing derived from the connection. `NOJOIN_TELEMETRY_ENABLED=false` or a network block stops both without affecting anything else. [TELEMETRY.md](TELEMETRY.md) lists every field and opt-out.

## Encryption in Transit

The api and worker images run Python against OpenSSL 3.5 or later, so the TLS connections they open to AI providers, calendar providers, Hugging Face and the telemetry collector offer the hybrid post-quantum key exchange X25519MLKEM768 by default, and use it with any server that supports it. Nojoin sets no TLS group or cipher list of its own, so the library's defaults apply.

- **Browser to server.** The proxy that terminates HTTPS in front of Nojoin chooses this key exchange. The bundled nginx is built against OpenSSL 3.5 and names no group list, so it offers X25519MLKEM768. So do Cloudflare, Caddy 2.10 or later (built with Go 1.24 or later) and nginx built against OpenSSL 3.5 or later, unless their configuration sets its own list of groups, such as nginx's `ssl_ecdh_curve`.
- **Inside the stack.** The api and workers reach PostgreSQL and Redis without TLS, over a Compose network of their own on one host. If you move either to another host, add TLS to that connection.

## Vulnerability Scanning and Severity Policy

`scripts/release.py` scans every image Nojoin builds with [Trivy](https://github.com/aquasecurity/trivy), for vulnerabilities and embedded secrets, before anything is pushed to the registry.

- A CRITICAL or HIGH finding that has a fix available fails the release (`--severity CRITICAL,HIGH --ignore-unfixed`).
- Findings with no upstream fix do not block the release. Nojoin cannot act on them, and the CUDA/PyTorch worker base image carries many. They stay visible in the scan output.
- A fixed CRITICAL or HIGH finding can be accepted only by a short-lived, documented exception in [.github/trivyignore](../.github/trivyignore) that records the CVE id, the reason, an owner and a review-by date. The entry is removed once the fix lands, usually through a Dependabot base-image or dependency update.
- Trivy cannot inspect the Codex CLI in `worker-io`, a stripped native binary, so the release script looks the installed Codex and Claude Code versions up in the GitHub advisory database and fails on any advisory ([DEVELOPMENT.md](DEVELOPMENT.md#release-gates)).
- Trivy cannot see the FFmpeg in the api and worker images either. The build compiles it from a pinned release and checks the release's signature and SHA-256, so its fixes arrive only when the maintainers move the pin, as they do for an FFmpeg security release that touches a component the build includes. A monthly job opens an issue when FFmpeg publishes a newer point release of the pinned branch ([DEVELOPMENT.md](DEVELOPMENT.md#the-ffmpeg-build)). The build has no network protocols, so a crafted file cannot make it fetch anything.
- The release script also scans the nginx, PostgreSQL and Redis images that `docker-compose.example.yml` pulls, and reports what it finds without stopping the release, because only their publishers can fix them. `docker compose pull` brings a rebuilt PostgreSQL or Redis; nginx is pinned by digest and moves with the compose file.
- CI also runs an informational Trivy scan of the npm lockfiles and the Python requirements in `requirements/`, the api image's lock included. It reports CRITICAL and HIGH findings without blocking merges. A weekly job runs the same scan over `requirements/` and opens an issue when an advisory has a fixed release.

[DEPLOYMENT.md](DEPLOYMENT.md#verifying-an-image-before-deploying) covers image signing, provenance and SBOM attestations, the release's privilege check, and how to verify an image.

## Emergency Security Release and Artifact Revocation

### Expedited Release

An out-of-band security fix skips none of the release gates; only the schedule is compressed.

1. **Draft privately.** Develop the fix on a private branch or in a GitHub Security Advisory draft, so nothing is disclosed before an image exists.
2. **Bump and release.** Merge the `docs/VERSION` bump and run `scripts/release.py` as for a normal release: a green `CI gate` on every commit since the last release, the build, the vulnerability scan, the smoke with its privilege check, the Codex CLI tools check and the CLI advisory lookup on the release host, then verification and cosign signing in the release workflow.
3. **Publish notes.** Mark the release body with the `### Security update` heading, so that outdated servers tell their owners and admins that the update is a security one. Give the affected versions, the severity and the required operator action, for example "upgrade immediately", under **Before you upgrade** in the release body and in the version's page under [docs/releases](releases/README.md) ([Release Notes](DEVELOPMENT.md#release-notes)).
4. **Advisory.** Publish or update the GitHub Security Advisory, request a CVE where appropriate, and credit the reporter.

### Artifact Revocation

If a published image is compromised or dangerously vulnerable, revoke it as well as releasing a fix, because deployments may still pull the old tag or digest.

1. **Stop the bleeding.** Cut the patched release so the rolling tags (`latest`, `major.minor`) move to it. Never leave `latest` on a known-bad image.
2. **Remove or mark the bad version.** Delete the version tag and its digest from the GitHub Container Registry, or, where deletion would break audit history, mark it deprecated in the advisory. A deleted digest fails to pull.
3. **Invalidate trust signals.** Signatures attach to digests, so list every bad digest in the advisory as untrusted, valid signature or not.
4. **Notify operators.** Give the bad digests, the exact fixed digest to move to and any data-safety steps in the advisory and the release notes.
5. **Rotate exposed secrets.** If signing material, deployment credentials or registry tokens could have been exposed, rotate them and record it in the advisory timeline.
