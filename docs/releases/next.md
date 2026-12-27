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

### Transcription and speakers

### Meetings, tags and search

- A long meeting opens much faster: its first lines appear without waiting for the rest, and the page no longer freezes while it loads (#1376).
- Opening a meeting downloads far less, and a recordings list left open downloads next to nothing while no meeting changes. A browser tab in the background stops checking for changes unless a recording it shows is in progress, and catches up when you return to it (#1376).

### Notes and AI providers

### People, tasks and calendar

### Settings and administration

### API and MCP

- `GET /api/v1/recordings/{id}` takes `lines=false`, which leaves the transcript's lines out of the reply. The recordings lists send an `ETag` and answer `If-None-Match` with a 304 while nothing in them has changed (#1376).

### Deployment and dependencies

- The bundled nginx compresses the API's replies, except those that can hold a password, token or code (#1376).

## Upgrade

<!-- Steps beyond the usual upgrade commands, which the release body and DEPLOYMENT.md give. -->

- If you keep your own `nginx.conf`, copy the `gzip` lines and the `gzip off` location from `location /api/` in the new one to have replies compressed. Nothing breaks without them (#1376).

## Migration

<!-- Each Alembic revision by id and what it adds or changes, new or retired config keys and environment variables, and the backup format. -->

## Rollback

<!-- The revision a downgrade goes back to, the order to roll back in, and what a downgrade loses. -->

## Known issues

<!-- Only problems Nojoin can fix, each with its open issue. A limit set by a dependency or a provider belongs in the guide for that feature. -->

## Browser capture

<!-- Changes to the supported browsers and operating systems, or to how capture behaves. -->
