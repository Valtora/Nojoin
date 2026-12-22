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

- On a GPU, speaker separation no longer leaves long gaps where people are clearly speaking in some meetings of more than eight speakers. Where it hears nobody for 5 seconds or more, it listens to that part again, which adds up to about a tenth to the processing time of such a meeting (#1268).

### Meetings, tags and search

### Notes and AI providers

- A new **Glossary** tab on a processed meeting suggests projects, products, acronyms, jargon and likely mishearings from it for your own glossary, never people's names. It runs only when you select **Suggest terms** or **Refresh**, on the AI provider Meeting Chat uses for you, and **Add**, **Edit**, **Dismiss** and **Add all** change only your own glossary and your own view of the list. Everyone the meeting is shared with can use it, viewers included (#795).

### People, tasks and calendar

- A meeting's tasks now have a **Tasks** tab of their own after **Glossary**, on desktop as on a phone, on every meeting. It lists your tasks linked to the meeting, as the side column's **Tasks** panel did, which is gone (#1336).
- On a processed meeting, **Suggest tasks** in the **Tasks** tab lists every action item the meeting agreed, with who it is for and any deadline it gave. **Add**, **Edit** and **Add all** make them your own tasks, linked to the meeting, and **Dismiss** hides one from you. It runs only when asked, on the AI provider Meeting Chat uses for you, and everyone the meeting is shared with can use it, viewers included (#1336).
- **Review** on the notification about a calendar send now asks first when the page has a note that is not saved yet. Before, it left without asking (#1333).

### Settings and administration

- While the server is behind the latest release, owners and administrators have an **Update to** entry in the navigation that stays until it is updated. Before, dismissing the notification left nothing outside **Settings > Updates** to say so (#1333).
- A tab left open learns of a new release within about an hour. Before, only opening or reloading Nojoin checked (#1333).
- The update notification opens **Settings > Updates**, with the notes and the upgrade commands, instead of GitHub. **Later** replaces **Remind Me**, and **Snooze for a week** replaces **Skip Update**, so a release you had skipped shows again if the server is still behind it (#1333).
- The update notification waits while its tab is recording or paused, and shows once the recording ends (#1333).
- A release marked as a security release says so in the notification, the navigation and **Settings > Updates**, and cannot be snoozed for a week (#1333).
- The upgrade commands in **Settings > Updates** now match the release notes: after a backup, `git pull`, `docker compose pull`, `docker compose down` and `docker compose up -d`. Before, they left out updating the checkout and stopping the stack (#1333).
- A Settings page left open in another tab, or by another administrator, no longer puts back older values when it saves, such as a glossary changed since the page loaded. Each save now sends only the settings you changed, and a switch or a select is saved once rather than twice (#1334).

### API and MCP

- `GET /api/v1/version` adds `is_security_update`, and `is_security` on each release. `GET /api/v1/version/update-notice` answers `is_update_available`, `show_toast` and `is_security_update` in place of `show` and `release_url`, and `POST` to it takes the actions `later` and `snooze` in place of `remind` and `skip` (#1333).

- `GET /api/v1/transcripts/{id}/glossary-suggestions` reads a meeting's glossary suggestions, and `POST` to `generate`, `dismiss` and `add` under it asks for them, dismisses one and adds lines to the caller's own glossary. Each takes view access to the meeting (#795).
- `GET /api/v1/transcripts/{id}/task-suggestions` reads a meeting's suggested tasks, and `POST` to `generate`, `dismiss` and `add` under it asks for them, dismisses one and adds them to the caller's own tasks, linked to the meeting. Each takes view access to the meeting (#1336).

### Deployment and dependencies

- Indexing a document or a long transcript for search needs far less memory on the worker: a peak of about 0.5 GB for 155 transcript passages that took 4.7 GB before. Search results are unchanged and nothing is indexed again (#1342).
- The worker moves to PyTorch 2.16.0 and Transformers 5.27.1, which has a security fix. A capture running across the upgrade continues its live speaker labels with clustering instead of Nemotron (#1345, #1348).
- Speech detection (VAD) runs on the CPU on every host, because PyTorch 2.16 can no longer load the model file it used on a GPU. It finds the same speech in about a third of the time it took on a GPU (#1345).
- On a GPU, Parakeet takes about 45 ms longer for each window of 15 to 30 seconds, because of the newer cuDNN library that comes with PyTorch 2.16. Its transcripts are unchanged, and final processing as a whole took about 10% less time on the test meetings (#1345).
- Whisper on a GPU can word a few passages differently than before when a meeting is processed again, because PyTorch 2.16 rounds slightly differently. It was as accurate as before on the test meetings (#1345).
- The logs no longer list every request that the AI provider and model download libraries send (#1348).

## Upgrade

<!-- Steps beyond the usual upgrade commands, which the release body and DEPLOYMENT.md give. -->

## Migration

<!-- Each Alembic revision by id and what it adds or changes, new or retired config keys and environment variables, and the backup format. -->

- Alembic revision `a6997c008715` adds the `glossary_suggestion_lists` and `glossary_suggestion_dismissals` tables. Backups carry both, and the archive format version is unchanged (#795).
- Alembic revision `edb027025874` adds the `task_suggestion_lists` and `task_suggestion_choices` tables. Backups carry both, and the archive format version is unchanged (#1336).

## Rollback

<!-- The revision a downgrade goes back to, the order to roll back in, and what a downgrade loses. -->

- A downgrade to `97d96e9424cf` drops both glossary suggestion tables, with every meeting's suggestions and everyone's dismissals. Lines already added to a glossary stay (#795).
- A downgrade to `a6997c008715` drops both task suggestion tables, with every meeting's suggested tasks and everyone's choices about them. Tasks already added stay (#1336).

## Known issues

<!-- Only problems Nojoin can fix, each with its open issue. A limit set by a dependency or a provider belongs in the guide for that feature. -->

## Browser capture

<!-- Changes to the supported browsers and operating systems, or to how capture behaves. -->
