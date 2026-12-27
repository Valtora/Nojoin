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

## Changes

<!-- One line per change, under the area it touches. -->

### Recording and capture

- In a long meeting, new lines reach the live transcript sooner, and the database work of each live transcription step takes about half the time it did after three hours (#1375).
- Correcting a line during a long recording no longer makes the live transcript fall behind for the rest of the meeting (#1377).

### Transcription and speakers

- Changing a line's text or speaker, and **Replace All**, are about three times as fast in a long meeting (#1377).

### Meetings, tags and search

- A long meeting opens much faster: its first lines appear without waiting for the rest, and the page no longer freezes while it loads (#1376).
- Opening a meeting downloads far less, and a recordings list left open downloads next to nothing while no meeting changes. A browser tab in the background stops checking for changes unless a recording it shows is in progress, and catches up when you return to it (#1376).
- Searching your meetings and opening a transcript are faster, most of all in a large library (#1375).

### Notes and AI providers

### People, tasks and calendar

### Settings and administration

### API and MCP

- The routes that edit a line, split it, release its locks, move it to the background or replace text take `changes_only=true`, which answers with the lines that changed instead of the whole transcript, and `after_revision` to include every change since then. The default replies are unchanged (#1377).
- `GET /api/v1/recordings/{id}` takes `lines=false`, which leaves the transcript's lines out of the reply. The recordings lists send an `ETag` and answer `If-None-Match` with a 304 while nothing in them has changed (#1376).

### Deployment and dependencies

- The bundled nginx compresses the API's replies, except those that can hold a password, token or code (#1376).

## Upgrade

<!-- Steps beyond the usual upgrade commands, which the release body and DEPLOYMENT.md give. -->

- If you keep your own `nginx.conf`, copy the `gzip` lines and the `gzip off` location from `location /api/` in the new one to have replies compressed. Nothing breaks without them (#1376).
- Only if you put PgBouncer between Nojoin and PostgreSQL yourself: add `jit,options` to its `ignore_startup_parameters` before upgrading, or it refuses Nojoin's connections. The bundled Compose file has no PgBouncer and needs no change (#1375).

## Migration

<!-- Each Alembic revision by id and what it adds or changes, new or retired config keys and environment variables, and the backup format. -->

- Alembic revision `b7c2f9d41e85` adds four database indexes for transcripts and search and removes the one they replace. No row changes. It takes seconds, even with more than a thousand meetings, and needs no action (#1375).

## Rollback

<!-- The revision a downgrade goes back to, the order to roll back in, and what a downgrade loses. -->

- Downgrading `b7c2f9d41e85` goes back to `a94d3b7e1c60`: it puts the old index back, drops the four new ones and loses no data (#1375).

## Known issues

<!-- Only problems Nojoin can fix, each with its open issue. A limit set by a dependency or a provider belongs in the guide for that feature. -->

## Browser capture

<!-- Changes to the supported browsers and operating systems, or to how capture behaves. -->
