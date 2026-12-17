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

- In a meeting's **Speakers** panel, or when you rename a speaker from the transcript, a refused change now shows the reason instead of only that it failed (#1318).
- A live speaker you named as someone in **People** keeps up when you rename that person or merge them into someone else before processing finishes. Before, the old name could come back on the processed transcript (#1318).

### Meetings, tags and search

- A meeting whose processing fails after its transcript is saved now gives one notification, that it was processed with a problem. Before, an error notification could come first (#1311).
- Search from a connected assistant (`search_context`) and Meeting Chat across tagged meetings now find the AI notes of every finished meeting, as they are now. Before, they found only notes made with **Regenerate Notes**, in their wording from then (#1316).

### Notes and AI providers

- **Retry processing** on a failed meeting now always keeps its meeting notes until new ones are written. Before, it cleared them on a meeting restored from a backup after a reprocess had failed (#1309).
- Renaming or merging speakers or people while a meeting's notes are being generated now reaches those notes, and the title written with them. Before, they were saved with the old names (#1318).

### People, tasks and calendar

- Renaming a person in **People** works when they are linked to meetings made by an older version, and also updates their name in the AI notes of those meetings and every other one they are in. Your own notes stay as you wrote them (#1307).
- Two people can be merged whatever version made their meetings, and an older meeting with both of them ends with one speaker (#1307).
- When adding, saving or merging a person is refused, a notification gives the reason and the dialog stays open with what you typed (#1307).
- Connecting a Proton account works again, and so does syncing one, after Proton moved a request Nojoin relies on. An account that was already connected syncs again by itself at its next sync after the upgrade, with no need to reconnect (#1322).
- If Proton changes its service again in a way Nojoin cannot follow, connecting or syncing says so and to check for a Nojoin update, rather than to try again later (#1322).
- Renaming or merging a speaker in a meeting's **Speakers** panel no longer changes the words of the transcript or your own notes. The AI notes still take the new name, as whole words only, so renaming Sam no longer changes Samantha and renaming **Speaker 1** leaves **Speaker 10** alone (#1325).
- A name you dismissed with **Not** for a speaker linked to someone in **People** is not suggested for that speaker again after you rename that person or merge them into someone else (#1325).

### Settings and administration

- **Retry processing** on a meeting restored from a backup now keeps its previous transcript and speakers until the new ones are ready, if a reprocess of it had failed. Before, it deleted them first. For a meeting restored by 4.1.1 or earlier, restore the archive again with **Overwrite** before retrying (#1317).
- A meeting that was being reprocessed when the backup was taken is restored with its previous transcript, ready to read, edit or reprocess. Before, retrying it deleted that transcript (#1317).
- A restored meeting whose processing had failed, or had failed after its transcript was saved, now says so and why. Before, one that was processed with a problem read as completed (#1311).

### API and MCP

### Deployment and dependencies

## Upgrade

<!-- Steps beyond the usual upgrade commands, which the release body and DEPLOYMENT.md give. -->

- The AI notes of existing meetings join the search index in the background, ten every five minutes, newest first, about 120 meetings an hour. It needs no AI provider. [DEPLOYMENT.md](../DEPLOYMENT.md) shows how to fill a large library sooner (#1316).

## Migration

<!-- Each Alembic revision by id and what it adds or changes, new or retired config keys and environment variables, and the backup format. -->

## Rollback

<!-- The revision a downgrade goes back to, the order to roll back in, and what a downgrade loses. -->

## Known issues

<!-- Only problems Nojoin can fix, each with its open issue. A limit set by a dependency or a provider belongs in the guide for that feature. -->

## Browser capture

<!-- Changes to the supported browsers and operating systems, or to how capture behaves. -->
