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
- While one recording is processed, the live transcript of another meeting keeps up instead of falling minutes behind, on a GPU with room for both: an 8 GB card with Parakeet or Whisper Turbo. Other hosts work as before (#1384).
- Correcting a line during a long recording no longer makes the live transcript fall behind for the rest of the meeting (#1377).
- Correcting a line while a long recording is paused takes effect at once instead of after several seconds, and pausing is quicker (#1383).
- A long recording transcribed on the CPU, or with **Refine live words** off, stays quick too: after three hours, correcting a line takes effect at once instead of after three seconds, and each live transcription step no longer spends about five seconds on the database (#1385).
- Live text shows about a second sooner after it is spoken. Three hours into a meeting, an open page downloads under 1 MB a minute instead of about 14 MB, and audio uploads no longer wait while pages read the whole transcript again (#1381).
- While recording, the box for naming a speaker on the newest line stays open as more speech arrives. It used to close after about two seconds and lose the name (#1381).
- The daily clean-up no longer deletes the audio of a recording that has been paused, or cut off from its tab, for more than a day (#1391).
- A damaged stretch of audio no longer makes a recording impossible to stop. Nojoin keeps what it can read of it, leaves out the rest, says so in a message, and processes the recording as usual (#1392).
- Stopping a recording of several hours no longer holds up everyone else on the server: after four hours, for under a second instead of about eleven. The stop itself is faster too, at about 15 seconds instead of 25 (#1392).
- When the server's disk fills while you stop a recording, audio still waiting to be converted is no longer left out, and the recording can no longer be saved with its end missing. Stop it again once there is space (#1392).
- A recording sent as WAV in more than one format, by an API client or an older tab, is now converted and processed. It used to end in an error, and its audio was deleted later. WAV from a program that never fills in the length is no longer lost without a word (#1392).
- Recorded audio is written to the disk before the browser drops its own copy, so a power cut on the server no longer costs up to half a minute of a meeting (#1392).
- After an import fails while Nojoin puts it together, the uploaded parts are kept for a full 24 hours, and the message says so (#1392).
- An import that fails because of the server, for example a full disk or a file it cannot read, no longer loses the file. Nojoin keeps it, no longer calls it unreadable, and **Retry processing** starts it again. Nojoin also reads each file to its end before importing it. If the server's disk cannot, the import fails and says so, where the end of the audio could go missing without a word (#1392, #1394).
- A failed recording with nothing left to process, such as an import whose file was refused or has gone from the server, no longer offers a **Retry processing** that can only fail, and shows what went wrong (#1394).
- Discarding or deleting a recording whose stop failed no longer leaves its audio file on the server (#1392).
- When the audio cannot be saved as you stop a recording, as on a full disk, the recording stays as it was, so you can stop it again or resume it. Its audio used to be set aside and deleted after a day, and new audio could replace the start of the meeting if you resumed (#1391).
- After a **Stop** that failed, **Not now** closes the dialog that offers the recording. It used to open again at once. **Resume** stays on the recording's page, and the recording keeps its **Paused, needs attention** badge. If it has been stopped or discarded elsewhere, **Start Meeting** in that tab now starts the new meeting, where it used to refuse until you reloaded the page (#1393).
- During a meeting, when someone merges two speakers in another tab or on another device, an open page also updates who it shows as talking over a line. It used to take up to 15 minutes (#1393).
- A page left open while the database is restored shows the restored transcript as soon as it reaches the server again. When the meeting went on meanwhile, it could show lines that were gone for up to 15 minutes. An edit on the open page of a finished recording then also shows the restored transcript (#1393).

### Transcription and speakers

- Changing a line's text or speaker, and **Replace All**, are about three times as fast in a long meeting (#1377).
- The final transcript of a long meeting is ready sooner: about 17 seconds sooner after 90 minutes (#1379).
- Splitting, merging or deleting a speaker while recording on the CPU, or with **Refine live words** off, is no longer undone by the next live text or lost when you stop (#1385).
- A line whose speaker you had set by hand no longer shows a label such as `MANUAL_1a2b3c4d` after you delete that speaker, or merge them into another while recording (#1385).
- An API client's find and replace, edit of a line by its position or save of the whole transcript is no longer lost when it is made between the end of a recording and its final transcript. Where it cannot be kept, it is refused with 409 (#1385, #1386).
- Parakeet takes about 650 MB less of a GPU's memory (#1384).
- Whisper takes about half the GPU memory it did, 2.5 GB instead of 5.3 GB for Turbo, and transcribes a little faster (#1387).
- Final processing of a long recording takes about half the host's memory it did: the GPU worker peaks at about 2.7 GB instead of 5.7 GB for 90 minutes, and 4.6 GB instead of 9.2 GB for two and a half hours, with Parakeet. On a processor where that would change the speakers in any way, it works as before and the worker's log says so (#1388).
- When Parakeet or Whisper runs out of GPU memory in final processing, the second attempt starts with the first one's memory free. It used to start with that memory still taken, and could end in **Error** for want of it (#1384).
- A model file that turns out damaged when it is first used is named in the worker's log with what to do about it, and is checked in full at the next start (#1378).
- A speaker change made just as a reprocess starts is refused with a message instead of being accepted and then lost, and splitting a person, extracting a voiceprint or scanning for matching voices no longer holds up live text or undoes a change made meanwhile. A speech model can no longer be deleted while it is being downloaded, however long that takes (#1382).
- **Split / Unmerge Speaker** now moves every line you choose, including one whose speaker you had set by hand, and the new person's voiceprint learns from it. Lines you did not choose stay, even inside a chosen one, and so do someone else's words. If the transcript has changed since you opened the list, nothing is split and a message says so (#1386).
- Splitting a speaker to the name of one you had merged into them no longer reports success with nothing moved, and splitting to the name they already have is refused with a message (#1386).
- Splitting, merging or deleting a speaker while a meeting's speakers are being inferred, or between the end of a recording and its final transcript, now reaches the transcript. In the seconds before the first lines of an import are written, a split or a deletion is refused with a message instead of being lost (#1386, #1390).
- Deleting a speaker while **Retry Speaker Inference** is running no longer leaves the meeting processing for 15 minutes or more, and the names found for the other speakers are kept. Deleting one while the first notes are being written no longer costs the notes (#1390).
- Notes no longer end in an error because speaker inference finished, or was started again, as they were being saved. When a local model's notes cannot be saved, the meeting shows a notes error instead of a processing one (#1390).
- People no longer counts a meeting for someone whose last line in it you split away (#1386).

### Meetings, tags and search

- A long meeting opens much faster: its first lines appear without waiting for the rest, and the page no longer freezes while it loads (#1376).
- Opening a meeting downloads far less, and a recordings list left open downloads next to nothing while no meeting changes. A browser tab in the background stops checking for changes unless a recording it shows is in progress, and catches up when you return to it (#1376).
- Searching your meetings and opening a transcript are faster, most of all in a large library (#1375).
- The words of a recording in which live transcription heard no speech no longer go missing from search, backups and the page if its final processing ends in an error after transcribing (#1385).
- A failure while a meeting's delivery figures are being saved now shows as an error you can retry, instead of leaving them generating (#1391).

### Notes and AI providers

### People, tasks and calendar

### Settings and administration

- **Model downloads**, under **Settings > AI providers > Advanced**, marks the speech models left on disk that nothing loads as **Unused**, with the space each takes: Canary, Parakeet's older int8 files, and the engine or Whisper size you did not choose. An administrator can delete each one. Nojoin asks first and never deletes one by itself (#1380).

### API and MCP

- `GET /api/v1/system/models/unused` lists those unused models for an administrator, and `DELETE /api/v1/system/models/unused/{id}` deletes one, or answers 409 when it may be in use. `GET /api/v1/system/models/status` is unchanged (#1380).
- The routes that edit a line, split it, release its locks, move it to the background or replace text take `changes_only=true`, which answers with the lines that changed instead of the whole transcript, and `after_revision` to include every change since then. The default replies are unchanged (#1377).
- `GET /api/v1/recordings/{id}` takes `lines=false`, which leaves the transcript's lines out of the reply. The recordings lists send an `ETag` and answer `If-None-Match` with a 304 while nothing in them has changed (#1376).
- `GET /api/v1/recordings` and `GET /api/v1/recordings/{id}` say in `can_retry` whether reprocessing a failed recording has anything to work on (#1394).
- `GET /api/v1/transcripts/{id}/utterances` and the MCP tool `get_transcript_utterances` also say when the newest event and the one named by `after_revision` were written (`revision_at`, `after_revision_at`), so that a client keeping a copy can tell when its cursor no longer holds, and which speakers were merged into which (`merged_speakers`) (#1393).

### Deployment and dependencies

- The bundled nginx compresses the API's replies, except those that can hold a password, token or code (#1376).
- The database grows by less than 4 MB for each hour recorded live, down from about 20 MB: once a meeting is processed, the working data of the lines live transcription replaced is cleared (#1378).
- Starting Nojoin no longer loads every speech model to check it. A model that has not changed since it last loaded is ready at once, which leaves the GPU worker about 500 MB smaller until its first task. **Download** and **Retry** still check in full (#1378).
- The six-hourly voiceprint check no longer loads the speech libraries when there is nothing to rebuild (#1378).
- An idle Nojoin uses about half the CPU it did, and health checks that succeed no longer fill the api's log (#1378).

## Upgrade

<!-- Steps beyond the usual upgrade commands, which the release body and DEPLOYMENT.md give. -->

- If you keep your own `nginx.conf`, copy the `gzip` lines and the `gzip off` location from `location /api/` in the new one to have replies compressed. Nothing breaks without them (#1376).
- Only if you put PgBouncer between Nojoin and PostgreSQL yourself: add `jit,options` to its `ignore_startup_parameters` before upgrading, or it refuses Nojoin's connections. The bundled Compose file has no PgBouncer and needs no change (#1375).
- Your own `docker-compose.yml` keeps the old health checks, which work as before but use more CPU at rest. To change them, copy the `healthcheck` blocks of `db`, `redis`, `api` and `nginx` from `docker-compose.example.yml` (#1378).
- Optional: the migration below frees space inside the database, which PostgreSQL reuses but does not give back to the disk. To shrink it once, run the three commands under [Upgrading From Before 4.4.0](../DEPLOYMENT.md#upgrading-from-before-440) (#1378).

## Migration

<!-- Each Alembic revision by id and what it adds or changes, new or retired config keys and environment variables, and the backup format. -->

- Alembic revision `b7c2f9d41e85` adds four database indexes for transcripts and search and removes the one they replace. No row changes. It takes seconds, even with more than a thousand meetings, and needs no action (#1375).
- Alembic revision `c4e7a1d95b30` clears the word evidence (`transcript_utterances.confidence_payload`) of lines that processed meetings have replaced. No line is removed and nothing you can see changes. The api's first start took about 6 seconds longer with 155 meetings and under two minutes longer with 1,550. It works in batches, so an interrupted upgrade carries on where it stopped. In a larger library `docker compose up -d` may call the api unhealthy while it still works: wait until `docker compose ps` shows it healthy, then run the command again (#1378).

## Rollback

<!-- The revision a downgrade goes back to, the order to roll back in, and what a downgrade loses. -->

- Downgrading `b7c2f9d41e85` goes back to `a94d3b7e1c60`: it puts the old index back, drops the four new ones and loses no data (#1375).
- Downgrading `c4e7a1d95b30` goes back to `b7c2f9d41e85` and changes nothing: the cleared evidence cannot be brought back, and earlier versions work without it. Only a copy of the database made before the upgrade still holds it (#1378).

## Known issues

<!-- Only problems Nojoin can fix, each with its open issue. A limit set by a dependency or a provider belongs in the guide for that feature. -->

## Browser capture

<!-- Changes to the supported browsers and operating systems, or to how capture behaves. -->
