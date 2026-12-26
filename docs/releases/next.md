# Next release

<!--
Notes for the next release. A pull request that changes what a user, an
operator or an API client would notice adds its line here, under the heading
that fits, as a bullet:

- **Test connection** with no model selected asks you to choose one (#1009).

One or two sentences on what they would notice, with UI labels in bold as the
guides write them and the issue or pull request number in brackets at the end.
British English, no em dashes, no emojis, and no real people, companies or
meeting titles: use made-up names such as Alice Example. A dependency bump gets
a line only when an operator would notice it.

Keep every heading, empty or not. Cutting the release drops the empty ones
(scripts/cut_release_notes.py), and Docs validation fails when one is missing.
.github/CONTRIBUTING.md, "Release Notes", has the rule.
-->

## Breaking changes

<!-- What stops working or behaves differently after the upgrade, and what to do about it. Each also goes under Before you upgrade in the release body. -->

- `GET /api/v1/settings` tells a caller who is not an administrator only that an API key is set, as `***`, and leaves out `worker_url`, `recordings_directory`, `ollama_api_url`, `secondary_ollama_api_url`, `transcription_endpoint_url` and `transcription_endpoint_cloudflare_account_id` (#1361).
- Recordings no longer carry `audio_path`, and documents no longer carry `file_path`. Download the files through their own routes, as before (#1361).
- Creating, updating and merging people under `/api/v1/speakers/` answers with the person as the list gives them, tags included, without `embedding`, `embedding_version` and `user_id` (#1361).
- `POST /api/v1/transcripts/{id}/chat` no longer changes the meeting notes or sends `event: notes_update`. When the answer proposes notes it sends `event: notes_proposal` with the `message_id` and the `notes_proposal`, and `POST /api/v1/transcripts/{id}/chat/{message_id}/notes-proposal/accept` saves them. That answers `409` with the code `notes_conflict` when the notes have changed since, and `notes_busy` while the notes are being generated or the meeting is processed (#1365).
- When an assistant answers a calendar invitation with a note, the answer and the note now wait for your approval under **Settings > Integrations > Pending approvals**, as its other calendar mail does: `respond_to_calendar_invitation` returns `outcome` "pending_approval". An answer without a note still goes at once (#1363).

## Changes

<!-- One line per change, under the area it touches. -->

### Recording and capture

### Transcription and speakers

### Meetings, tags and search

- In a meeting shared with you, the Analytics tab, exports and the MCP connector compare people with each other but not with their usual figures, which come from the owner's other meetings. The owner still gets both (#1361).
- Filtering by a tag, in the recordings list, a connected assistant's search and the **Context** tags of Meeting Chat, matches your own tags only (#1361).
- The dashboard shows only your own tags on a meeting you share (#1366).
- A document that takes the server too long or too much memory to read keeps the pages read so far, with a warning on its card that says how many and what to do. It is marked failed if no page could be read, or if a Word, PowerPoint or Excel file unpacks to far more than a real document holds. Waiting for your AI model does not count towards the time. Word files with a great many paragraphs are read much faster (#1371).
- A PDF page whose tables take more than 20 seconds to find keeps its text without them, and the card says so (#1371).
- An attached document that was still being read when a backup was taken is restored as failed, so **Parse again** works on it, where it could stay in progress for good. One with no text stored yet is read again by itself, without visual analysis (#1371).
- If the API stops during an upload, that upload counts towards the user's limit on uploads at once for two more minutes, where it used to count until Redis was cleared (#1371).

### Notes and AI providers

- With AI on a Claude subscription, the Claude CLI now offers the model no tools and gets only the environment variables it needs, and on a kernel with Landlock it can reach only its own folders and the network ports it needs, as the Codex CLI already did (#1360).
- Connecting a ChatGPT subscription now runs one sign-in at a time: starting again replaces one you left unfinished. A user can start 10 subscription sign-ins in 10 minutes (#1360).
- Meeting Chat now proposes changes to the meeting notes instead of saving them. The chat shows the lines it would add and remove, and nothing is saved until you choose **Accept**. If the notes change before that, the proposal is marked out of date and the notes stay as they are. **Accept** is withheld while the notes are being generated or the meeting is processed (#1365).
- Notes you edit while the meeting is processed or its notes are being generated are no longer lost. The page keeps your text, says that it is not saved yet and saves it once the run has ended, so keep it open until then. If someone else or a run changed the notes meanwhile, your text stays until you have chosen which to keep. An edit that cannot be saved, or that you leave behind, comes with the reason and **Copy the notes** (#1372).
- A find and replace that would change the notes is refused during that time, and what you typed stays in the find and replace fields (#1372).

### People, tasks and calendar

- What an assistant writes into a calendar event, an invitation or a reply no longer carries characters that show nothing or that change the order of the text. What you read under **Pending approvals** is what is sent. Emoji and the letters of every script stay, with the joiners that Persian and Hindi need. The marks that set the direction of Arabic or Hebrew text are removed (#1372).

### Settings and administration

- A new or changed username can have up to 64 characters and no line breaks or invisible characters, and is refused when another account has it in different capitals. Spaces at either end are dropped. Usernames you already have keep working (#1364).
- An invitation stops working when the account that made it is no longer an administrator, is deactivated or is deleted. **Settings > Users and access** says so before you save the change (#1364).
- **Invitations** loads again after the account that made one has been deleted (#1364).
- Changing your password allows 10 attempts in 10 minutes for each user and client address (#1364).
- The live log view closes within about a minute once its user can no longer open it, for example after they sign out in another tab or are deactivated (#1364).
- The live log no longer skips a line written while it opens (#1366).
- **Notifications** lists only what was shown to the account signed in, and signing out clears the list. Entries from before the upgrade are removed (#1372).
- Signing out also empties the browser's cache of recordings, images and documents, without making you wait, and so does the sign-in page after a session has ended by itself. Audio still waiting to upload stays. If the server does not confirm the sign-out, the page says so instead of showing the sign-in page (#1372).
- The security warning about example secrets says what to do about each one, and to leave `DATA_ENCRYPTION_KEY` as it is while calendars or AI subscriptions are connected. Only administrators see it (#1372).
- The notice that a backup is ready appears only for the account that asked for the backup, or that opened **Settings > Backup and restore** while it was being made (#1372).
- An error that the API gives as a code, such as `insufficient_access`, is shown as a sentence (#1372).
- Cloudflare's request log is now switched off for the service that receives Nojoin's telemetry. Since telemetry began on 25 July 2026 that log held each request's IP address, approximate location and User-Agent for up to seven days, although [TELEMETRY.md](../TELEMETRY.md) said they were not recorded. They were never stored in the telemetry database (#1367).

### API and MCP

- A token or session of a deactivated account gets `401` with the detail "Inactive user", where it got `400`. A browser that is still uploading a recording for that account asks for a sign-in instead of trying again (#1366).
- A part of a chunked import or of a backup restore can be up to 15 MB; the web app sends 10 MB. A larger one gets `413`, and one that does not fit on the disk `507`. A joined import answers `400` to a part number its files did not declare (#1371).
- A capture segment longer than 10 minutes is left out of the recording, like one Nojoin cannot decode, and the number of a segment or part can be at most 2,000,000. The web app sends two seconds at a time (#1371).
- In the tasks API, a linked meeting that is no longer shared with the caller has a null `status` and `duration_seconds` (#1361).
- Disconnecting an app under **Settings > Integrations > Connected apps** ends its access at its next request, not when its access token expires within the hour (#1363).
- A connected app that exchanges its sign-in code twice, or uses a refresh token that has already been replaced, loses access at once and must be connected again (#1363).
- `GET /api/v1/calendar/send-approvals` lists an answer to an invitation with `action` "respond", its `note`, and the organiser as a recipient of `kind` "reply" (#1363).
- `PUT /api/v1/transcripts/{id}/notes` answers `409` with the code `notes_busy` while the notes are being generated or the meeting is processed, and so does `POST /api/v1/transcripts/{id}/replace` when it would change the notes (#1372).
- `GET /api/v1/system/health` includes `deployment_warnings` for administrators only (#1372).
- The new `POST /api/v1/login/clear-cache` has a browser empty its cache for Nojoin, and needs no session (#1372).

### Deployment and dependencies

- The bundled nginx limits a request to the size its route needs: 500 MB for a recording or backup sent in one request, 255 MB for documents and files on notes, 40 MB for a whole transcript saved through the API, 16 MB for capture segments and upload parts, 4 MB for the MCP connector and 2 MB for everything else. It checks the sign-in of an upload or a whole transcript before it accepts the body, and an upload that is too large gets a message the web app shows (#1362, #1366).
- In `docker-compose.example.yml`, PostgreSQL and Redis move to an internal network that only the api and the workers join, `worker-parse` receives only the settings and folders that reading documents needs, and nginx's temporary storage is capped at 256 MB (#1362).
- `.env.example` leaves `DATA_ENCRYPTION_KEY` empty, so that a new install generates its own key and keeps it in `data/.data_encryption_key` (#1362). Every process uses the one key when several need it at the same moment, and an empty key file is reported by name in the log instead of being used (#1366).
- A restore reads its archive only from `data/temp_restores`, where Nojoin puts uploaded archives (#1362).
- Rate limits count an IPv6 client by its /64 network, or by its own address when that is a private one, such as a Tailscale device's. If Nojoin sits behind an edge proxy, tunnel or other gateway, list it in `NOJOIN_TRUSTED_PROXIES`, or all your remote users share one limit ([DEPLOYMENT.md](../DEPLOYMENT.md#trusted-proxy-ips-for-rate-limiting)) (#1364).
- The API image installs its Python packages from a lock with fixed versions and hashes, so rebuilding a release from source gives the same packages. The worker images still take the newest versions their requirements allow (#1367).
- Before it signs a release's images, the release workflow now also checks that the release's commit is on `main` and passed CI (#1367).
- The web app's Content-Security-Policy allows a WebSocket to Nojoin's own origin only, and to the API's when the frontend was built with an absolute `NEXT_PUBLIC_API_URL` (#1372).

## Upgrade

<!-- Steps beyond the usual upgrade commands, which the release body and DEPLOYMENT.md give. -->

- An existing install works as before with its own `docker-compose.yml` and `.env`. `git pull` brings the new nginx limits. To gain the separate database network, the reduced `worker-parse` and the cap on nginx's temporary storage, edit `docker-compose.yml` as [Upgrading From Before 4.3.0](../DEPLOYMENT.md#upgrading-from-before-430) shows. A port published on `db` or `redis` stops working once they are on the new network (#1362).
- If `DATA_ENCRYPTION_KEY` is empty, check that `data/.data_encryption_key` is not: `sudo wc -c data/.data_encryption_key` prints more than 1. An install whose file has always been blank ran without a key until now, and its calendars and AI subscriptions stop on this upgrade. Delete the file and restart, so that Nojoin makes a key. An administrator then enters the Google and Microsoft client IDs and secrets again, unless they are set in `.env`, and people connect their calendars and subscriptions again ([DEPLOYMENT.md](../DEPLOYMENT.md#data_encryption_key-guidance)) (#1366).
- Do not clear or change the `DATA_ENCRYPTION_KEY` in an existing `.env`, even if it is the example value of earlier releases: the stored calendar and AI subscription sign-ins would become unreadable (#1362).

## Migration

<!-- Each Alembic revision by id and what it adds or changes, new or retired config keys and environment variables, and the backup format. -->

- Alembic revision `c81f5e0a9d24` revokes open invitations whose maker has been deleted, is deactivated or is no longer an administrator. It changes no table and no backup format (#1364).
- Alembic revision `a94d3b7e1c60` adds `chat_messages.notes_proposal`, a nullable column for the notes a chat answer proposes. No existing row changes (#1365).

## Rollback

<!-- The revision a downgrade goes back to, the order to roll back in, and what a downgrade loses. -->

- Downgrading `a94d3b7e1c60` goes back to `c81f5e0a9d24` and drops the proposals nobody had accepted or dismissed. The meeting notes stay as they are (#1365).
- Going on from there to `edb027025874` changes no data: the invitations the upgrade revoked stay revoked, and you can make new ones (#1364).

## Known issues

<!-- Only problems Nojoin can fix, each with its open issue. A limit set by a dependency or a provider belongs in the guide for that feature. -->

## Browser capture

<!-- Changes to the supported browsers and operating systems, or to how capture behaves. -->
