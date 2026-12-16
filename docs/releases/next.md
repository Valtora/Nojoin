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

- The Canary transcription engine is removed. An installation set to Canary transcribes with Parakeet from the upgrade, with nothing to do, and so does a reprocess queued for Canary before it; Parakeet detects the language itself, and an API or MCP request that names Canary is refused like any unknown engine (#1210).
- The `live_speaker_labels_keep_nemotron` setting is removed, so a meeting with more than eight voices always hands its live labels to clustering at the eighth voice. An install that had turned it on gets the default's live labels, which on a replay of a 2.5 hour sitting put slightly fewer words on the wrong speaker and left slightly more without one. A meeting recording through the upgrade keeps the labels it already shows (#1212).
- **Faster speaker separation** is gone from **Settings > Recording > Advanced**, and speaker separation always hears the whole recording, which tells speakers apart better. Where it was turned on, speaker separation on a server without a GPU can take up to about a third longer on long recordings (#1211).

## Changes

<!-- One line per change, under the area it touches. -->

### Recording and capture

### Transcription and speakers

- Speakers and single lines that were not part of the meeting, such as a television, can be moved to the background from the speaker panel's **Move to background...**, several speakers at once, or a line's **⋯** menu. Their lines leave the transcript until you turn on **Show background**, and leave the AI notes, chat, exports, analytics, search, People counts and voiceprints; **Restore** brings them back and nothing is deleted. Moving them marks the AI notes out of date, with **Regenerate**, rather than regenerating them (#1204).
- **Retry Processing** now keeps the speakers and lines you moved to the background. Each choice goes to the speaker or line of the new transcript that holds the same speech, unless processing joined it with other speech, which then comes back into the transcript. Before, the new transcript started with nothing in the background (#1207).
- With **Refine live words** on, the live transcript now keeps what was said while live transcription was behind, for example while the server processed another recording. Before, it kept only the last 10 seconds of that stretch (**Audio checked again**), so notes taken during it had no lines beside them until the meeting was processed (#1200).
- Live transcription now catches up between the steps of another recording's processing, so it falls behind for one step at most instead of stopping until that processing ends. Each catch-up adds a few seconds to the other recording's processing (#1201).
- Speech the speaker model missed now takes the speaker of the speech it runs on from, or of the speaker on both sides of it. Before, processing left it with no speaker, so on a long meeting with many people minutes of real speech were hidden from the transcript and left out of analytics. Reprocess a meeting to apply it (#1205).
- On a server with a GPU, a line of speech the speaker model missed now goes to the speaker whose voice it matches, when the match is close enough and the line lasts a second or more, rather than to the speaker beside it. Lines it cannot match keep the rule above. Reprocess a meeting to apply it (#1206).
- Words spoken while people talk over each other now go to the right speaker more often. Reprocess a meeting to apply it (#1235).
- A recording with **Max Speakers** set now keeps the better speaker separation on a server with a GPU when it hears more speakers than the limit, and merges the speakers heard least into the closest voices. Before, it switched to the weaker separation, which put more words on the wrong speaker (#1234).
- Recordings are no longer loudness-normalised before processing, which told speakers apart slightly better in testing. Reprocess a meeting to apply it (#1233).
- Meetings of about six or more people on a server with a GPU now keep the better speaker separation unless every one of the diariser's eight speaker slots holds real speech, so a sound lasting a second or two no longer switches a whole meeting to the weaker one. Reprocess a meeting to apply it (#1239).
- On a processed meeting, a line you give a person from **People** now goes to the speaker already suggested as that person, such as **Alex** marked **Suggested**, and confirms it. Before, the line got a new speaker and the meeting showed Alex twice (#1222).
- A line corrected through the API or MCP during a meeting without **Refine live words** now keeps the correction when processing finishes, with **Review final wording** showing the final wording beside it. Before, processing replaced it unless its final line started and ended at the same millisecond, so the correction was lost (#1218).
- A meeting recorded without **Refine live words** in which processing finds no speech now says no speech was detected. Before, its transcript kept the live lines, which notes, chat, exports and MCP read too. A live line corrected through the API or MCP is kept. A meeting already processed this way loses its live lines when you reprocess it, along with any correction made to them (#1255).
- When processing fails before transcription finishes on a meeting recorded without **Refine live words**, **Retry Processing** now keeps the lines corrected through the API or MCP during the meeting, and the names given to its speakers. Before, the retry deleted them (#1263).

### Meetings, tags and search

### Notes and AI providers

- AI meeting notes no longer keep a speaker's label, such as `N:L1` or `SPEAKER_02`, after you rename, link or merge that speaker. New notes show a speaker the AI could not name as the transcript does, such as **Speaker 1**, and the upgrade names the labels left in your existing notes (#1197).
- Generated meeting notes now show the images on your notes, such as stills of the shared screen, in the section each belongs to, with its caption and time, whether **Use in notes** is on or off; you can move or remove them in the editor. Notes already written show them once you regenerate them (#1242).
- Images on your notes, such as stills of the shared screen, now go to your AI provider by default, so the meeting notes, Meeting Chat and search can use the text, tables and charts in them. An image you add while recording waits until you stop: turn **Use in notes** off for it before then and it is never sent. Images you already have keep their setting, and other files still start off (#1242).
- PDF and Word exports of the meeting notes now show those images where the notes place them, with their time and text, and text exports name each one there. They belong to the meeting notes, so unticking **Include your notes** does not leave them out (#1243).
- Someone a meeting is shared with to view now sees a line at the top of **Meeting notes** while its AI notes generate, with the step a long meeting's notes are on (#1117).

### People, tasks and calendar

- **Create Voiceprint** and **Scan Library for Matches** no longer compare a voiceprint with one saved before the current voiceprint method, so they no longer suggest or link the wrong person from an outdated voiceprint. That person is matched again once the automatic rebuild updates their voiceprint (#1232).
- With **Learn voiceprints from unconfirmed names** on, **Retry Processing** no longer lets a speaker that stays in the background change a person's voiceprint. Before, a television that sounded like someone in People could. With that setting on, one voice matched in a meeting also no longer affects how the meeting's other voices are matched (#1254).

### Settings and administration

- Restoring a backup a second time no longer adds a second copy of each task, notes structure, calendar invitation record and assistant change-log entry, and a restored task keeps its link to a meeting **Skip** kept (#1199).
- **Overwrite** now replaces only meetings. Calendars and their sign-ins, people, voiceprints and tags merge as **Skip** does, and a task linked to a replaced meeting is linked to its replacement (#1199).
- **Clear all existing data** keeps each kept user's single sign-on link and this machine's own settings, such as the processing device and the web app address, and also empties a separate uploads folder (#1199).
- A backup now carries the names you gave speakers and the suggested names you removed on every recording, not only those that used word settling, and a restored meeting's analytics no longer read as out of date or hide a later edit (#1199).
- Taking a backup now also warns when attached documents were archived without their files, because a file was missing on disk, could not be read, or would have taken another document's name in the archive (#1199).
- A meeting restored from a backup now takes transcript and speaker edits as it did before the backup, keeping your corrections and locks. Before, every restored meeting refused edits until it was reprocessed, and the reprocess deleted those corrections. A meeting already restored by an earlier release takes edits once you restore the same archive again with **Overwrite**, which discards what you changed in that archive's meetings since the backup; otherwise it still needs reprocessing (#1217, #1253).
- Processing now keeps a record of what each recording's last two runs decided about speakers, in the database, about 0.1 to 0.2 MB a run for a 90-minute meeting. Nothing in the app shows it yet, and backups leave it out (#1216).

### API and MCP

- `get_meeting_analytics` no longer lists delivery figures under a key such as `rs:12` for a speaker merged into another after the figures were measured, and the **Analytics** tab no longer counts that speaker in its delivery comparisons (#1205).

### Deployment and dependencies

- The Proton Calendar helper in the `api` and `worker-io` images is built with Go 1.27.5 and `golang.org/x/net` 0.64.0, which fix five high severity advisories (#1275).

## Upgrade

<!-- Steps beyond the usual upgrade commands, which the release body and DEPLOYMENT.md give. -->

- Canary's downloaded model, up to about 4 GB, stays in the `model_cache` volume: free the space with `docker compose exec worker-cpu rm -rf /home/appuser/.cache/huggingface/hub/models--istupakov--canary-1b-v2-onnx`, and delete the **Word timing aligner**, about 1.8 GB, under **Model downloads** in **Settings > AI providers > Advanced** unless the transcription endpoint is on (#1210).

## Migration

<!-- Each Alembic revision by id and what it adds or changes, new or retired config keys and environment variables, and the backup format. -->

- The backup format stays at 3. A transcript row in a new archive can carry its speakers' naming acts under `name_anchors`, which an older release ignores (#1199).
- The `live_speaker_labels_keep_nemotron` key in `config.json` is retired and ignored on load, and a settings save that still sends it is accepted without it. Live speaker label state is saved as version 2 again, which 4.0 also reads; a version 3 state that 4.0 saved during a meeting loads once and carries on by the default route (#1212).
- The per-user `vad_mute_diarization` setting is retired. A value on a user's settings or in `config.json` is ignored, and dropped from the user's settings on their next save; an older settings page that still sends it is ignored too (#1211).
- The `enable_canonical_transcript_writes` key in `config.json` is retired and ignored on load. An install that had set it to `false` by hand now stores transcripts as every other install does, so line splits, background speakers and transcript corrections from MCP work there too (#1213).
- `transcription_backend` set to `canary` in `data/config.json` reads as `parakeet`, and is written as `parakeet` the next time an administrator saves a setting there. `canary_model` is retired: it is ignored, dropped from `config.json` on that save and from a user's settings on their next save (#1210).
- `b7e4c1a9d2f6` changes no table. In each meeting's AI notes, outside **User Notes**, it replaces a speaker's label with the name the transcript shows for that speaker, and leaves a label it cannot name for certain as it is. An archive made before the upgrade restores its notes with their labels: renaming the speaker, even to the same name, or regenerating the notes names them (#1197).

## Rollback

<!-- The revision a downgrade goes back to, the order to roll back in, and what a downgrade loses. -->

- A meeting recording through a downgrade to 4.0 keeps its live labels, because 4.0 reads the version 2 state this release saves (#1212).
- Downgrading past `b7e4c1a9d2f6` changes nothing: the notes keep the names it gave them (#1197).
- A downgrade keeps Parakeet once an administrator has saved a setting; choose Canary again under **Settings > Transcription** to go back to it (#1210).
- After a downgrade, meeting notes generated by this release show a line such as `[[capture:...]]` where each image was. Regenerate them, or delete the lines; a later upgrade shows the images again where the lines are still there (#1242).

## Known issues

<!-- Only problems Nojoin can fix, each with its open issue. A limit set by a dependency or a provider belongs in the guide for that feature. -->

## Browser capture

<!-- Changes to the supported browsers and operating systems, or to how capture behaves. -->
