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

- Search from a connected assistant (`search_context`) and Meeting Chat across tagged meetings now find the AI notes of every finished meeting, as they are now. Before, they found only notes made with **Regenerate Notes**, in their wording from then (#1316).

### Notes and AI providers

- **Retry processing** on a failed meeting now always keeps its meeting notes until new ones are written. Before, it cleared them on a meeting restored from a backup after a reprocess had failed (#1309).

### People, tasks and calendar

- Renaming a person in **People** works when they are linked to meetings made by an older version, and also updates their name in the AI notes of those meetings and every other one they are in. Your own notes stay as you wrote them (#1307).
- Two people can be merged whatever version made their meetings, and an older meeting with both of them ends with one speaker (#1307).
- When adding, saving or merging a person is refused, a notification gives the reason and the dialog stays open with what you typed (#1307).

### Settings and administration

### API and MCP

### Deployment and dependencies

## Upgrade

<!-- Steps beyond the usual upgrade commands, which the release body and DEPLOYMENT.md give. -->

- The AI notes of existing meetings join the search index in the background, ten every five minutes, newest first. It needs no AI provider (#1316).

## Migration

<!-- Each Alembic revision by id and what it adds or changes, new or retired config keys and environment variables, and the backup format. -->

## Rollback

<!-- The revision a downgrade goes back to, the order to roll back in, and what a downgrade loses. -->

## Known issues

<!-- Only problems Nojoin can fix, each with its open issue. A limit set by a dependency or a provider belongs in the guide for that feature. -->

## Browser capture

<!-- Changes to the supported browsers and operating systems, or to how capture behaves. -->
