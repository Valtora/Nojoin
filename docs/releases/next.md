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

- A first-visit tour no longer covers a dialog, such as **Choose what to record** after **Start Meeting**. A tour due while a dialog is open waits until it has closed, and a dialog opened while a tour is showing closes the tour, which comes back on your next visit (#1162).

### Transcription and speakers

- In a live transcript, editing a line that sits between two still-settling lines of one speaker no longer lets those two lines join into one around it (#1036).

### Meetings, tags and search

### Notes and AI providers

- A Gemini request for notes, a meeting title, a chat answer or the text of an attached document's images now gives up after 10 minutes when Gemini stops answering, and goes to the secondary provider if one is set or fails with an error. Until now it could wait for ever, and the notes, chat or document stayed in progress until Nojoin was restarted (#1174).

### People, tasks and calendar

### Settings and administration

### API and MCP

### Deployment and dependencies

- The workers no longer log TorchCodec's warning that `bits_per_sample` is not supported. Nojoin writes its working WAV files as 16-bit PCM itself, sample for sample as before (#1178).
- After `docker compose stop` the `api` container exits 0 again, as it did before 4.0.0, and the `frontend` exits 0 rather than 143, so a monitor that treats a non-zero exit as a failure no longer flags a clean stop. A crash, or a container killed after the stop timeout, still exits non-zero (#1182).

## Upgrade

<!-- Steps beyond the usual upgrade commands, which the release body and DEPLOYMENT.md give. -->

## Migration

<!-- Each Alembic revision by id and what it adds or changes, new or retired config keys and environment variables, and the backup format. -->

## Rollback

<!-- The revision a downgrade goes back to, the order to roll back in, and what a downgrade loses. -->

## Known issues

<!-- Only problems Nojoin can fix, each with its open issue. A limit set by a dependency or a provider belongs in the guide for that feature. -->

## Browser capture

<!-- Changes to the supported browsers and operating systems, or to how capture behaves. -->
