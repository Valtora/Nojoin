# Nojoin Backup and Restore Guide

**Settings > Backup and restore** backs up the whole installation to a ZIP archive and restores one. Both need superuser rights, which only the account created at first-run setup has ([ADMIN.md](ADMIN.md#roles)).

## What a Backup Contains

- Recordings with their transcripts, notes, speakers, tags, chat history and attached documents (records, files and the text read from each page), the files on notes among them, each restored on its note with its **Use in notes** switch, and each image shown where the meeting notes place it. Also who each meeting is shared with, any ask to unarchive or restore a shared meeting, and the record of how a browser recording was captured ([CAPTURE.md](CAPTURE.md#capture-settings)). An archive made before that record existed restores its recordings without one.
- The names you gave speakers and the suggested names you removed, each with the point in the meeting it was given at.
- Each meeting's glossary suggestions and the ones each person dismissed, and its task suggestions and the ones each person dismissed or added. A list that was being generated when the backup was taken restores as it was before that request.
- Tasks, with their tags and recording links.
- People records, people tags and voiceprints, including which meeting speakers were kept out of a person's voiceprint because their voices did not match.
- User accounts with their password hashes, settings, single sign-on links and the time each accepted the terms of use, and the notes structures, shared and personal.
- Calendar sign-in credentials, each connected Google or Outlook calendar's tokens, selected calendars, colours and cached events, each meeting's link to its event, Nojoin's record of whom it invited to events, and the change log of what assistants changed in calendars.
- Proton connections, with their calendars and events but not their sign-in: the Proton session and the key passphrase are never archived, because the passphrase could decrypt the user's Proton Mail. A restored Proton connection shows **Reconnect required**; reconnecting it keeps its calendars, events and links. A Proton connection already signed in on the target is kept as it is.
- The system configuration, with keys, tokens and passwords redacted.
- Optionally, each recording's audio.

## What Is Not Included

- **Set again on the target:** LLM provider API keys and the Hugging Face token, which live in `.env`, and each person's own Claude or ChatGPT subscription, which they reconnect in **Settings > Your AI**.
- **The encryption key:** the archive holds the calendar secrets decrypted, and a restore encrypts them again with the target's own key. Moving an install by copying `data/` and the database instead needs the old key as well ([DATA_ENCRYPTION_KEY Guidance](DEPLOYMENT.md#data_encryption_key-guidance)).
- **Tied to the source installation:** MCP connector registrations and tokens (reconnect each assistant), calendar sends waiting for your approval, calendar push channels, outstanding invitations, and the session revocation list. Subscription usage figures and the day's AI analysis counts start again from zero.
- **Which app made an assistant's change:** **Changes made by assistants** is restored, but not the connector registrations each app is checked against, so restored entries show the name each app gave itself as unverified. New entries in that log do not make the saved backup out of date, so it can be a few entries behind.
- **Live capture data:** audio that paused or in-progress browser recordings have not yet finalised. Finish, resume or discard paused recordings before backing up.
- **Import bookkeeping:** the list of files a joined import was made from. The notes that mark where each file begins are backed up with your other notes.
- **Processing records:** what each recording's last two processing runs decided about speakers, kept for checking a change to speaker handling against real meetings. A reprocess on the target writes a new one.
- **Rebuilt after a restore:** playback files, the meeting chat search index, and the transcript pipeline's per-line records. Restored recordings may show as processing while this runs. Manual transcript and speaker corrections survive, along with their locks. A restored recording takes further transcript and speaker edits as it did before the backup. A recording from before Nojoin's current transcript pipeline still needs reprocessing first, as it did on the original installation, and an ordinary reprocess deletes its corrections, locks or not. Only a recording that used word settling keeps them through a reprocess. So does a meeting name you chose, which a reprocess keeps; an archive made before Nojoin recorded that counts every name as chosen except a default one such as **Sunday 1st Nov, Morning Meeting**, as the upgrade did. Recordings that used word settling also retain protected replacement text, word identities and split boundaries; selection notes retain their original quote and time span. Every recording retains the names you gave its speakers and the suggested names you removed (**Not Alice**), with their time anchors. Edit history (who changed what and when), per-window speaker separation results and confidence scores do not, so an archive is not audit evidence. An archive made by an earlier release carries those names only for recordings that used word settling. On the others a suggested name you removed is forgotten, so **Retry Speaker Inference**, or **Scan Library for Matches** after recalibrating a voiceprint, may suggest it again.

## Sensitive Contents

> **Warning:** the archive is an unencrypted ZIP holding every user's password hash, the calendar sign-in client secrets (including any set in `.env`), and each connected calendar's access and refresh tokens. The calendar secrets are stored decrypted so that they restore onto an installation with a different encryption key. Store and move archives as you would a secrets file.

## Creating a Backup

1. Open **Settings > Backup and restore** and select **Back up now**.
2. Turn **Include audio** on or off. Without audio the archive is much smaller, but restored meetings cannot be played.
3. With audio, choose **Compressed** or **Original** (see [Archive Quality](#archive-quality)).
4. Select **Create backup**, and store the downloaded ZIP somewhere secure.

If nothing has changed since the saved backup of the same kind was made, that one downloads at once. Otherwise Nojoin builds a new one in the background, which can take hours for a large library with audio. You can keep working or close the tab. When it is ready, a notification with **Download Now** appears. It stays until you use or close it, and comes back if you reload or return later in the same browser. The download streams to disk, and an interrupted one can be resumed.

### The Saved Backup

Nojoin keeps the most recent finished backup on the server. **Settings > Backup and restore** shows when it was made, what kind it is, its size, and **Up to date** or **Changes since**, with **Download** and **Delete** buttons. Its time is the moment its data was read, and the downloaded file is named for that time.

It stays until a newer backup replaces it or you delete it, and downloading it does not remove it. A new backup is built beside the old one, which is removed only once the new one is complete, so allow disk space for both, especially with Original quality.

Any change to what it carries makes it out of date, including audio or document files changing on disk and upgrading Nojoin. The calendar sync's routine writes every fifteen minutes (refreshed tokens, sync cursors and cached events) do not count, and restoring the older copy loses nothing because a restored connection syncs again. Connecting or disconnecting a calendar, or changing which calendars are selected or their colours, does count. A single sign-on does not count either, although it refreshes the account's email address, name and groups from the identity provider, since the next sign-on refreshes them again.

### One Backup at a Time

One backup is built at a time. Asking for the same kind while it runs follows the running one, and asking for a different kind is refused until it finishes. A backup is refused while a restore runs, and a restore while a backup is being built.

The browser that asked is notified when it is ready. Opening **Settings > Backup and restore** on another device shows the progress there and notifies that browser too.

A backup that reports no progress for 30 minutes is abandoned, because its worker restarted or never picked it up, and the next request starts a new one. A large backup reports progress after every recording, so one is never abandoned for taking a long time.

### Archive Quality

**Compressed** (the default) re-encodes every recording's audio to 64 kbps Opus, whatever its format; only `.opus` files are copied unchanged. Each recording keeps one audio track and no video. In testing, re-encoding ran at about 260 times real time, roughly half a minute per two-hour recording, so a large library can take hours.

**Original** stores each recording's file exactly as captured, with every track. The archive is much larger, but restored recordings can be reprocessed without compounding compression loss, so choose it if you may re-run transcription or speaker separation. Imports keep only their audio, but a video imported by an earlier version still carries its video, which can be several gigabytes for a long screen recording.

Either way, the archive holds each recording's master audio, never its playback copy.

A large library can produce an archive bigger than the restore upload limit, which is 25 GB by default and checked only when the archive is uploaded for restore. 2,000 two-hour browser recordings come to about 290 GB in Original quality and 115 GB in Compressed. Raise [`UPLOAD_LIMIT_BACKUP`](#housekeeping) on the server that will restore it before you need it.

### Recordings Without Audio

If a recording's audio file is missing, empty or unreadable, cannot be re-encoded, or clashes with another recording's name in the archive, its metadata, transcript and notes are still archived. An attached document whose file would take another document's name in the archive is archived without it, and counts as failed. A file a recording or document names outside Nojoin's recordings or documents directory counts as missing. The download tells you how many recordings and attached documents were affected, and `backup_info.json` in the archive records the counts (`recordings_without_audio`, `recordings_audio_failed`, and `documents_without_files` and `documents_failed` for attached documents). Those recordings restore without playable audio, and those documents without their files.

Archives made before 2.6.0 left out the audio of WebM browser recordings and of AAC, MP4, WMA and WebM imports, so those recordings are metadata only. Take a new backup to capture their audio.

> **Warning:** restoring one of those older archives with **Clear all existing data** deletes those recordings' audio from the server, because the archive has none to put back. **Skip** keeps the audio already on disk. **Overwrite** keeps it when the file has the name it had when the backup was taken, as on the server the backup came from, and otherwise deletes it with the meeting it replaces. If you need to clear existing data, take a new backup and restore that instead.

## Restoring a Backup

1. In **Settings > Backup and restore**, choose the backup ZIP under **Restore** and select **Restore**.
2. Choose what happens to meetings that are already here (**Skip** or **Overwrite**), or turn on **Clear all existing data**, then select **Start restore**.
3. Keep the tab open until the upload finishes. The server then restores the archive and you can leave: a notification reports the result, and the page lists any records that could not be restored until you dismiss them. Reload Nojoin afterwards to see the restored data.

A restore takes the archive on trust: the accounts it adds keep their archived roles and password hashes, and with **Clear all existing data** the system configuration comes from it as well, so restore only archives made by your own installations.

Before changing anything, the restore checks the archive's format version, that every record file is readable, that no recording or document names its file by a path leading out of its folder, and that there is enough free disk space, and refuses an archive that fails any of them. Only files unpacked from the archive move into the recordings and documents directories. The database changes are a single transaction, and files move into place only after it commits, so a restore that fails at any point leaves the installation as it was, even with **Clear all existing data**.

### Conflict Modes

| Mode | Effect |
| --- | --- |
| **Skip** (default) | A meeting already here keeps its current copy, audio included. Only new meetings are added. |
| **Overwrite** | A meeting already here is deleted, with everything attached to it, and replaced by the backup's copy. Once the restore has committed, its audio, playback file and document files are deleted from disk, except a file the backup's copy uses: a meeting restored without audio keeps the audio file of the same name already here. Only meetings are replaced. Calendars and their sign-ins, people and voiceprints, tags, tasks and the other records not attached to a meeting merge as **Skip** does, and a task linked to a replaced meeting is linked to its replacement. |
| **Clear all existing data** | Deletes every recording, transcript, document, task, tag, person, calendar connection and other archived record, and empties the recordings and documents folders, before restoring. It also empties the folder uploads are saved to when that is a different one, unless that folder holds Nojoin's data, documents or recordings folder. User accounts and their single sign-on links are kept so nobody is locked out. Only this mode restores the archived system configuration, apart from this machine's own settings, which it keeps: the processing device, the web app and worker addresses, the recordings folder, the default audio devices, and the telemetry choice and notice. |

A meeting counts as already here when its `meeting_uid` or `public_id` matches, or, for archives older than those identifiers, its audio file name. Both identifiers are restored, so recording links keep working and later backups from the same source merge without duplicates. A restored recording whose file name or identifier clashes with an unrelated one here gets a new one instead of failing.

A meeting restored by a release from 1.7.0 to 4.0.1 refuses transcript and speaker edits, even after an upgrade. To make it editable without reprocessing it, restore the same archive again with **Overwrite**, which keeps the corrections and locks the archive holds; **Skip** leaves the meeting as it is, and a backup made after that first restore does not help. **Overwrite** replaces every meeting in the archive that is already here, so what you changed in those meetings since the backup is lost (names, notes, tags and any reprocess), and meetings you deleted since come back. To unlock only some of them, use **Delete Permanently** on those meetings first and then restore with **Skip**, so the other meetings here keep their later changes. Deleting a meeting also deletes its audio, so do this only with an archive that includes audio.

### What Else to Expect

- A user whose username already exists here keeps their current account and password, and the archive's records for that username are given to them. Other users are created with their archived password hashes and acceptance times. An archive made before 4.0.0 has no acceptance times, so the users it creates are asked to accept the terms of use at their next visit, as an upgrade asks them.
- Usernames match only when they are exactly the same. An older username that breaks the [current rules](ADMIN.md#users-and-invitations), such as one ending in a space, cannot be made again on a fresh install, so a restore there adds that user as a second account.
- Restoring an archive a second time, or one whose records are already here, adds no second task, notes structure, invitation record or change-log entry. A task counts as already here when its owner has one with the same title and creation time; it keeps its links to meetings, including a meeting **Skip** kept as it was.
- A user the restore adds keeps their choice of default notes structure, pointing at the restored copy. A user already here keeps their own choice, except after **Clear all existing data**, which deleted it.
- A tag or people tag whose owner already has one of that exact name, here or earlier in the archive, is not added again. Its sub-tags, meetings, tasks and people go to the tag already there, which keeps its colour and place. An archive made by 2.10.0 or earlier can hold a name twice for one user, and the copy nearest the top of the tag tree is the one kept.
- Recordings that were still processing when the backup was taken are restored as processed if their transcript came across, and as errored otherwise. Reprocess an errored one to finish it.
- A recording that was being reprocessed when the backup was taken is restored as errored, with its previous transcript and speakers. They can be read and edited as usual until you reprocess it.
- An attached document that was waiting or being read when the backup was taken is restored as failed, and **Parse again** reads it. One with no text stored yet is read by Nojoin itself, without visual analysis. A file on a note is read again when you turn **Use in notes** off and on, and an image that was waiting for its recording to stop is read the next time the meeting's notes are written.
- A recording that had failed keeps its reason. One whose reprocess failed keeps its previous transcript too, and **Retry processing** leaves it in place until the new one is ready, as it did before the backup. Retrying one that 4.1.1 or an earlier release restored clears its previous transcript first, unless you restore the archive again with **Overwrite** before you retry.
- A recording that was processed with a problem still says so, even if **Retry Speaker Inference** was running when the backup was taken.
- A restore can finish while skipping some records, most often because their owner or parent could not be matched. The notification then says how many could not be restored, and the page lists which kinds of record were skipped and why under **Some records could not be restored**.

### Archive Compatibility

Archives carry a format version. A server restores any archive at or below the format version it understands, so older backups keep working after an upgrade. An archive with a newer format version is refused with a message to upgrade the server first. An archive from a newer Nojoin release with the same format version still restores, with a warning in the API log.

An archive older than format 3 holds each meeting's notes as one text, which restores as a single note at the top of the meeting. The note is added only when the restore inserts the transcript, so Skip mode or a second restore adds no duplicate.

An archive made by 2.10.0 or earlier can hold people and people tags with no owner, and links into another user's People library. Before writing anything, the restore settles them as upgrading that installation does:

- A person with no owner goes to the user whose meetings link them most, the earliest account on a tie. A people tag with no owner goes to the user whose people use it most, and a tag nobody uses goes to the first Owner account.
- A link from one user's meeting to another user's person moves to the linking user's own person of that name. When they have none, one is created with the name and colour only. A person's link to another user's people tag moves the same way.
- A people tag nested under another user's tag moves to the top level, or under the user's own copy when the parent had no owner. A recording tag nested under another user's tag moves to the top level.
- A person or tag given to a user who already has that name is renamed "Name (2)", or the next free number.
- A person no owned meeting links keeps no owner and is not restored, as before.

Archives made since hold nothing to settle.

## Housekeeping

The saved backup lives in `data/backups`, and uploads and restore staging under `data/`; [DEPLOYMENT.md](DEPLOYMENT.md) describes the layout. Uploaded archives, abandoned uploads, restore staging and archives from failed backups are deleted once they are 24 hours old. The saved backup is not.

- `UPLOAD_LIMIT_BACKUP`: the largest archive that may be uploaded for restore, in bytes. Defaults to 25 GB. `docker-compose.example.yml` does not pass it through from `.env`, so add it under the `api` service's `environment:` in your `docker-compose.yml`, for example `UPLOAD_LIMIT_BACKUP: "107374182400"` for 100 GB, then recreate the container with `docker compose up -d api`. Give it a number: an empty value stops the API from starting.
- `BACKUP_EXPORT_DIR`: where archives are written, `data/backups` by default. Set it to put them on another disk. The API and the workers must agree on the value, or the API cannot serve what a worker wrote.

Back up before every upgrade, keep at least one copy offline, and test a restore before you rely on it.
