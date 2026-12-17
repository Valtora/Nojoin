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

- **Retry processing** on a meeting whose first processing failed before transcription finished no longer warns that manual edits will be lost, since the retry keeps them, and the **Transcript** tab goes on showing the meeting's lines while the retry runs (#1274).
- **Reprocess at higher quality** on a meeting recorded with **Refine live words** now says that it keeps your corrections, splits and speaker names. Before, it warned that your edits would be lost (#1296).
- On a meeting recorded with **Refine live words**, the language notice's **Reprocess in** and **Retry processing** now also say that your corrections, splits and speaker names are kept. People a meeting is shared with no longer see the language notice, since only its owner can answer it (#1286, #1297).
- A meeting whose processing failed after transcription now says so on its **Transcript** tab, such as **Speakers could not be identified.**, and its notification says it was processed with a problem instead of that processing completed. Only the owner is offered **Retry processing** there, on any failed meeting (#1281).
- The notifications for a recording whose processing fails, for a transcript that is ready and for meeting notes written or failed appear again. A failed run's gives the reason to those who can edit the meeting, and before this none of them appeared (#1281).
- While a meeting is being recorded, queued or processed, its open page's regular checks no longer have the server read the whole transcript. On a long meeting that held up the server's other requests: with 3,000 lines each check took 249 ms, and now takes 34 ms (#1294).

### Transcription and speakers

- When transcription finishes but identifying the speakers fails, a meeting recorded without **Refine live words** now shows its final transcript instead of the live lines. Corrections and names from the meeting are kept (#1264).
- On a meeting recorded with **Refine live words**, **Retry Processing** now keeps a speaker you moved to the background there when the new run merges it into another speaker, and a background speaker left with no lines no longer hides whoever the new run puts in its place (#1265).
- On a meeting recorded with **Refine live words**, a second **Retry Processing** can no longer leave two speakers merged into each other and hidden from the speaker list. A merge you or an earlier run made stays, and the speech the new run gives the merged speaker goes to the one it was merged into (#1293).

### Meetings, tags and search

- Someone a meeting is shared with to view no longer sees **Attach Docs**, or **Use in notes** and **Remove** on a note's file, and only the owner sees **Discard Recording** while the meeting is processing (#1270, #1271).

### Notes and AI providers

- Reprocessing a meeting recorded with **Refine live words** now keeps its meeting notes until new ones are written, as on any other meeting, so a reprocess with no AI provider set up no longer loses them (#1303).
- When the notes, the AI analysis or Meeting Edge fails on a shared meeting, someone who can only view it now reads that it failed, without the AI provider's error. The owner and people who can edit still see the reason (#1272).
- Someone who can only view a shared meeting now reads that it could not be processed, that a file could not be read, or that visual analysis did not read all of it, without the transcription service's or the parser's error, or the model's name, and no longer gets the notifications naming the owner's failing AI provider during a recording. The owner and people who can edit see what they did before, except that someone who can edit is now told when the owner's subscription needs reconnecting, rather than sent to reconnect it themselves (#1289).

### People, tasks and calendar

- Giving a transcript line to a speaker in the background no longer changes that speaker's voiceprint, or that of the person they are linked to. Nor does a line that is itself in the background, or one you move there before the voiceprint has been updated (#1266).
- When processing finds no speech in a meeting, a speaker you gave a live line to is no longer listed on it, and the meeting no longer counts towards that person in **People** (#1267).
- **Split / Unmerge Speaker** and **Recalibrate Voiceprint** in **People** no longer build a voiceprint from a line in the background, or from a speaker in the background. A split still moves every line you select to the new person (#1283).

### Settings and administration

### API and MCP

### Deployment and dependencies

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
