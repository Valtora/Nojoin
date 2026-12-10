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

- **Each user accepts the terms of use.** Every account except the setup account sees the terms once, at its next page load, and cannot start a recording or import audio until it accepts. Until then the API answers that account's new captures and imports with 403 and the code `legal_acceptance_required`, so an API client acting for it needs the person to accept once in the web app (#1007).
- **The MCP connector asks for sign-in from the first request.** `MCP_ANONYMOUS_DISCOVERY` now defaults to `false`, so every unauthenticated request to `/mcp` gets `401` with the OAuth challenge, and Claude's **Add custom connector** dialog detects **Sign in now** and **Register automatically**. Codex Desktop loses the anonymous handshake it started sign-in from, so mark the server for OAuth in Codex (`codex mcp login nojoin`, or `auth = "oauth"` in `~/.codex/config.toml`), or set `MCP_ANONYMOUS_DISCOVERY=true` to keep the anonymous handshake (#1092).
- **`list_calendar_events` lists your selected calendars only, and matches dates by overlap.** All-day events now fall inside date ranges and sort by their date, a bare `end_date` covers that whole day in your Nojoin time zone, and a refusal is a JSON error object with a code. Each event keeps its first eight fields as before and gains offset-aware times, people, holds and recurrence (#1094).
- **`mcp:write` now includes calendar writes.** On a calendar Nojoin can write to (Proton), an assistant with write access can create, change and cancel events at the provider, where a cancelled event is removed, and email the people on them when asked. Sends that email attendees wait for your approval in Nojoin, under **Settings > Integrations > Pending approvals**, and nothing is written or sent until you approve. Existing grants gain this without reconnecting; revoke one under **Settings > Integrations > Connected apps** to withdraw it (#1094).

## Changes

<!-- One line per change, under the area it touches. -->

### Recording and capture

- **Import Audio** takes several files at once, up to 20 and 5 GB: each becomes its own recording, or turn on **Join into one recording** to join them in the order you set, with a note where each file begins. The meeting name, which can carry `{file}`, `{n}` and `{date}`, and new **Tags** apply to every recording, each file is dated by its own date, and a file that fails is left out alone. A single file imported on its own is now dated by its file too, and the date can still be changed before the import (#993).
- A meeting that is still recording, uploading or processing can be played back from another tab or device, by its owner or anyone it is shared with: the player covers the audio uploaded so far, moves on to newer audio as you listen, says when you have caught up with it, and switches to the final audio once it is ready. The tab doing the recording keeps its player off, and export still waits for processing (#806).
- An import the server refuses with a coded error shows the server's message in the import dialog, where the page fell to "This page couldn't load". Elsewhere, an error the server explains, such as a recording already in progress, shows its message in place of a generic one (#1015).

- After a pause, the elapsed time counts the short last segment at its real length rather than as 2 s, so a meeting paused many times no longer shows more time than it recorded, or warns that audio is missing when it is not (#881).
- **Recording source** gains **Microphone and an audio device** in every desktop browser, Firefox and Safari included: it records an input that carries the computer's sound, such as a PipeWire monitor, VB-CABLE or BlackHole, chosen as **Audio device** in **Settings > Recording**, beside the microphone with no share picker. A device that is unplugged pauses the recording, and Resume opens it again (#793).
- In Firefox and Safari, and in Chromium before the microphone is allowed, **Refresh devices** in **Settings > Recording** asks for the microphone and lists every input by name, so a **Microphone** and an **Audio device** can be chosen. Choosing a microphone no longer snaps back to **System default**, a saved choice stays selected while the browser has not named its inputs, and **Microphone and an audio device** refuses a microphone at **System default** that opens the audio device's own input (#1163).
- A new guide, [AUDIO_DEVICE.md](../AUDIO_DEVICE.md), sets up **Microphone and an audio device** step by step with VB-CABLE on Windows, BlackHole on a Mac or a PipeWire or PulseAudio monitor on Linux, including how to keep hearing the meeting, a test recording and what to check when you hear nothing, hear an echo or record one side silent (#1166).
- **Settings > Recording** keeps the name of each chosen **Microphone** and **Audio device**, so a later visit shows them by name, with a note that they may not be connected, before Firefox has named its inputs. **Refresh devices** opens the chosen microphone, as Start does, and keeps the names it found when a device change arrives meanwhile (#1167).

### Transcription and speakers

- **Max Speakers** reads the same in the live recording toolbar, the import dialog and the reprocess dialog: its hint sits behind an "i" beside the box, which opens on hover, on keyboard focus or with a tap, and a rejected entry's message still shows under the box (#1014).
- A name the AI suggested for a live speaker is withdrawn when a line it quoted moves to another speaker, and merging a speaker into one whose suggestion was dismissed drops the pending name. Turning off **Suggest speaker names during a meeting** hides names already offered until it is turned back on, an answer that is not a plausible personal name is refused, and **Accept** and **Dismiss** sit beside the name on a transcript line (#1016).
- In the live transcript, editing a line no longer sends the first words of the reply after it back to that line's speaker. While your wording still ends with a full stop, question mark or exclamation mark, they stay with the person replying (#975).
- In a processed transcript, the first words of a reply after a line you edited now move to the person replying, as they do live, while your wording ends with a full stop, question mark or exclamation mark. After a line whose speaker you chose, they keep the speaker processing found for them (#1035).
- In a processed transcript, words without timings that follow two corrected lines, one inside the other, are placed after both. They could overlap the outer line and take the speaker chosen for it (#971).
- An administrator can keep the speaker engine running in a meeting with more than eight voices, finding where one speaker stops while clustering decides who each one is, with `live_speaker_labels_keep_nemotron` set to `true` in `data/config.json`. Fewer live lines stay unlabelled, but slightly more words settle on the wrong speaker, so it is off by default (#888).
- When live speaker labels come from clustering, in larger meetings or when the automatic speaker engine is unavailable, a word's first label arrives about a second later and fewer words change speaker before it settles. The last words before **Pause** are labelled before the pause locks them, with either speaker engine, so a short reply just before it keeps its own speaker rather than taking the one before it (#813).
- Voice activity detection moves to silero-vad 6.3, whose new model misses about half as much speech in live captions. Final transcripts change by half a point of word error rate or less, and the same **Speech detection threshold** now counts a little less audio as speech (#1091).
- An administrator can send final transcripts to OVHcloud AI Endpoints, Cloudflare Workers AI or another OpenAI-compatible speech-to-text service, such as OpenAI's or a faster-whisper server on the network, under **Settings > Transcription > Transcription endpoint**, with the provider's key in `.env` (`OVH_AI_ENDPOINTS_TOKEN`, `CF_WORKERS_AI_TOKEN` or `TRANSCRIPTION_ENDPOINT_API_KEY`). It is off by default; while it is on, the audio of every processed meeting leaves the server, and speaker separation and voiceprints stay on it. **Test connection** checks the provider with a second of silence, **Retry Processing** can choose the endpoint or a local engine for one meeting, and usage diagnostics give only the provider's name (`ovh`, `cloudflare` or `openai_compatible`) (#1086, #1150).
- Live captions can go to the transcription endpoint too, with **Send live captions to the endpoint**, off by default, for meetings started after it is on: up to one request every 2 seconds, with whole lines in place of **Refine live words**. If the provider fails, this server writes the captions while it waits to try again, when its model is already downloaded, and otherwise they pause; a notice in the meeting says which, with a link to the settings for an administrator (#1143).
- While a meeting records, the live transcript no longer shows "Lines settle as the conversation continues" above its first line. The lines still show when they are settling (#1165).

### Meetings, tags and search

- An Escape pressed just before a first-visit tour appears, to close a menu say, no longer closes the tour when you let go of it once it is showing. The tour closed and counted as seen, so it did not come back. Escape pressed while the tour is showing still closes it (#988).
- When a search or filter in the recordings list hides recordings you had selected, a line above the list says how many are no longer selected, such as **2 recordings are no longer selected because they are not in these results.** They still leave the selection, so the batch bar acts only on recordings you can see, and the line goes once you change the selection or the search (#974).
- Collapsing the recordings list and expanding it again brings the list back where you left it, with the same recording at the top. It went back to the newest (#974).
- In a window narrower than 1024 px, such as a phone's, a double click on a recording's name in the list only opens the meeting. It also started a rename in the list behind the meeting. **Rename** in the recording's **⋯** menu renames it at any width (#974).
- Notifications rise above the recordings list's batch bar rather than cover its buttons, on a phone or wherever the two meet, and a recording's **⋯** menu opens over a notification rather than under it (#974).
- **Share** in a meeting's header gives other people on the installation access to it, to view or to edit, one by one or through a single sign-on group you are in. Editors change the transcript, speakers, notes and documents with you, and can generate notes and analyses on their own AI settings. A new speaker name an editor types stays in that meeting rather than joining the owner's **People**. Deleting, reprocessing, voiceprints and sharing stay with the owner. Documents and note pictures an editor adds are read with the editor's own AI settings. A meeting shared with you shows who shared it, and **Leave** removes it from your list when it was shared with you by name. While its owner has it archived or in the bin it is read-only for you, with a button that asks the owner to bring it back. When two people save the meeting notes at once, the second gets **Show their version** and **Keep mine** instead of overwriting the first (#1088).
- An ask to bring back a shared meeting is completed, with a note on the owner's task, when the owner deletes the meeting for good. It is withdrawn the same way once the person who asked can no longer open the meeting: their share removed, the meeting left, their group dropped at a sign-in, or their account deleted (#1093).
- When a meeting's side panels are collapsed above **Chat**, their bar shows each panel's icon, with the names in its tooltip, where the names had been cut short. On a phone, or a screen too short for a stack of notifications, only the newest notification shows, with a button for the others, so two that stay until dismissed no longer cover close to half the screen (#973).
- A document whose text holds a NUL character, as a PDF, Word, PowerPoint or text file can, is read with the character left out. The document failed to read (#1142).
- A text, Markdown or CSV document saved as UTF-16, as Notepad's Unicode option and Excel's Unicode Text format write, keeps its accented and other letters outside ASCII, which came out as replacement marks (#1147).
- A text, Markdown or CSV document saved in Windows-1252, as Excel's plain CSV format and Notepad's ANSI option write on English and Western European Windows, keeps its accented letters, which came out as replacement marks. A file in another code page still needs saving as UTF-8 (#1152).

### Notes and AI providers

- **Add notes set** in **Notes** creates another set from a different template, with its own edits, export and generation controls; owners and editors can manage sets, and people with view access can read them (#794).
- Extra notes sets can be generated during capture and final processing, with a label showing how much of the transcript they cover; regenerate explicitly to include later speech, while capture and **Stop** continue independently (#796).
- A meeting has a one- or two-sentence summary, shown under its title, in the agenda, and when you point at it in the recordings list, **Recent Meetings** or the calendar. It comes from the same call as the title and notes. **Live title and summary** under **Settings > Notes and live assistance** also titles a live meeting and summarises it so far after 5 minutes of recording by default, with one extra call to your AI provider. Choose **Off** to keep titles for final processing. A name you chose stays either way (#771).
- **Test connection** under **Settings > AI providers** with no model selected says the provider is reachable and asks you to choose a model, in grey, where it read as a passed test (#1009).
- With AI on a Claude or ChatGPT subscription, the live speaker naming ask stops after 90 s and **Generate structure** after 180 s, where both ran for up to 300 s (#1013).
- A slow AI provider no longer lets a second Meeting Edge refresh or live speaker naming ask start for a meeting while the first is still waiting on the provider and its fallback (#1010, #1011).
- **Retry Speaker Inference** waits at most 5 minutes for each request to Gemini or Anthropic. A Gemini request that stalled never returned, which left the meeting showing as processing and held one of the io worker's slots until the worker restarted, and Anthropic waited up to 10 minutes for each of its three attempts (#1026).
- A failed AI provider call is logged once, by the task it was for, with the provider's reason on one line and no key, web address or Ollama server address in it. Each provider also logged its own copy at ERROR with the provider's full text, so a failure during a recording appeared twice. A failed notes run shows the same shortened reason (#1047).
- Meeting Edge and the live speaker naming ask send each AI provider one request per run, held to their 90 s timeout. A failing provider was retried inside the call, waiting out any rate-limit delay it asked for, and an Anthropic or Gemini name ask had no 90 s limit at all (#994).
- When the AI provider behind Meeting Edge fails during a recording, Nojoin waits before asking it again, from 30 seconds up to every 5 minutes, and stops asking for the rest of the recording when a key is refused, a model is missing or the account is out of credit, while a fallback provider carries on. One notification per kind of failure names the provider and model and says why, and the **Meeting Edge** tab says why it is paused. Changing the AI settings lifts a stop without a restart. The recording read carries the notices as `live_ai_notices` during a capture (#994).
- With **Suggest speaker names during a meeting** on, a failing AI provider backs off for the speaker name ask as it does for Meeting Edge, and the two share the wait: neither asks a provider the other found failing until its wait is over. The notification names every feature a failure holds up, and the **Meeting Edge** tab says why it is paused when the failure came from a name ask (#994).
- A Claude or ChatGPT subscription no longer shows as disconnected in **Settings > Your AI** after a token refresh that failed on a network or server error, and another subscription cannot be connected beside it meanwhile; Nojoin refreshes it again on the next request. Only a refresh the provider refuses asks you to reconnect (#994).
- With AI on a ChatGPT subscription, the Codex CLI runs with every one of its tools turned off in its own settings and only the environment variables it needs, and on a kernel with Landlock it can reach only its own files under `data/cli-oauth/` and HTTPS. A Codex release that no longer accepts one of those settings fails the turn, which then falls back to the server's providers, and without Landlock the worker logs a warning once (#1107).
- Text you type into a notes table row you have just added stays in that row. When the notes saved just after you added the row, the caret jumped to the end of the table's last cell and your text went there, and in notes that end with a table, text typed while a save was under way could be lost (#1074).
- Text you type in **Meeting notes** while a slow save is under way stays as you typed it. When a save took more than a second, the notes it read back could replace what you had typed since and move the caret to the end, and typing on could lose that text from the saved notes too (#1077).
- The **Analytics** note comparing a person with their usual delivery reads only the meetings their **Person Details** counts. It also read meetings in the bin and meetings where all their lines had moved to other speakers or their speaker was merged into another, so the meeting count behind it could run high (#985).
- When two speakers in one meeting are the same person, the **Analytics** note comparing them with their usual delivery counts that meeting once, from all their speech in it. It counted the meeting once for each speaker, so the note could say "across 3 meetings" after two, and in the meeting you are viewing only one of the two speakers got the note (#1030).
- A link in **Meeting notes** or a **Meeting Chat** answer always opens in a new tab with no access to the Nojoin page, whatever the notes' HTML asked for, and only web and email addresses become links; any other address stays as text (#1112).
- While a long meeting's notes are written in parts on Ollama, **Regenerate Notes** reads the step they are on in place of "Generating...", such as "Drafting notes, part 2 of 5" or "Combining notes", and so does the processing view while the meeting is still processing (#939).
- While notes generate, **Cancel** beside the busy button stops the run, for **Regenerate Notes** and for the automatic notes written during processing. The notes you had stay, with your edits, and **Generate Notes** is offered again at once. A model request already under way may finish, and its answer is discarded. Cancelled during processing, the meeting also keeps its name and gets no AI speaker name suggestions, which come from the same request. A screen reader names the button "Cancel generating notes", and keeps that name while it shows **Cancelling...** (#939, #1116).
- A NUL character in an AI provider's answer is left out of what Nojoin keeps: notes, a meeting's title and summary, speaker name suggestions, Meeting Edge, an analysis, a **Meeting Chat** answer and notes the chat edits. The answer failed to save (#1142).

- A note made on one of several repeated words, such as the second "yes" in "yes yes yes", now highlights that word rather than the first, on recordings using word settling (#881).

### People, tasks and calendar

- On a phone, **Tasks** no longer scrolls sideways while **Create Task** or a task's **Edit** form is open. A long meeting name in the form's recording list is cut short to fit the screen, as it is on a wider one (#1001).
- When Nojoin rebuilds a person's voiceprint in the background, it leaves out a speaker whose lines were all moved to other speakers, as **Person Details** leaves out that meeting. That speaker's voiceprint came from those lines, so it could pull the person's voiceprint towards whoever now holds them (#1031).
- When **Split / Unmerge Speaker** leaves too little of a person to rebuild their voiceprint from, the fallback to their other meetings leaves out a speaker whose lines were all moved to other speakers, as the background rebuild does. That speaker's voiceprint came from those lines, so the person's new voiceprint could be built from someone else's voice (#1069).
- **Split / Unmerge Speaker** no longer treats a speaker whose lines were all moved to other speakers as a second speaker of the person in that meeting. The person's one speaker there now takes the voiceprint of the lines that remain, so the background rebuild can't blend the moved lines back into the person, and those remaining lines count towards the person's voiceprint even when the other speaker didn't sound like them (#1083).
- When Nojoin rebuilds a speaker's voiceprint in the background, it reads only the lines the transcript shows. A line you had split was still read whole beside its two halves, so the second half's speech counted for the original speaker even after you moved it to someone else (#1070).
- Opening a meeting from **Person Details** while the person has changes you have not saved asks first, and staying keeps the dialog open with your changes. The link used to leave at once and lose them (#972).
- **Person Details** shows a person's meetings when an older meeting's transcript holds a time too large to read, as one restored from an archive or edited by hand can, and counts that part of the transcript as no speech. The meetings failed to load (#972).
- In **Person Details**, the first Tab shows **Skip to contact details**, which takes keyboard focus straight to **Full Name**. Reaching the form used to take a Tab for every meeting listed, 53 presses with the full 50 (#972).
- **Proton Calendar** can be connected under **Settings > Integrations > Calendars**, through an unofficial route: Proton's private API, with the risks shown before you sign in. Signing in answers as soon as the account is connected, and the first sync runs in the background with a progress bar you can close. Its calendars then sync like Google and Outlook ones, and assistants can write to them (#1094).
- **Settings > Integrations > Calendars** shows what you have connected. A provider's row shows **Connected**, or how many accounts, and its button reads **Connect another**. Each account shows **Connected** or **Reconnect required**, when it last synced and, without live sync, that it syncs every 15 minutes. A Google or Outlook account that needs reconnecting gets its own **Reconnect** button (#1094).
- Calendar events keep the time zone they were written in, the organiser, each attendee's answer and your own, whether they show as busy or free, and their series. An Outlook event you organise that shows as tentative is now a hold (#1094).
- A task linked to a meeting that is no longer shared with you keeps the name the meeting had when your access ended, marked **No longer shared with you**, and no longer opens it. Editing the task keeps the link (#1093).
- The dashboard's **Join** and **Join meeting** appear only for a web (`http` or `https`) meeting link, and a Proton event's link is cleaned on sync as Google and Outlook ones are (#1112).
- A calendar event whose title, description, location or attendees hold a NUL character syncs with the character left out. One such event failed every sync of its account (#1142).
- A task title in a meeting's **Tasks** tab opens the task in **Tasks** scrolled into view and highlighted, and when the tags selected in the navigation hide it the page says so, with **Clear tag filters**. A long task title on the **Tasks** page wraps instead of running out of its card (#973).
- In a meeting's **Tasks** tab, a task being saved shows **Saving...**, and a click on another task's checkbox meanwhile no longer drops keyboard focus to the page. The checkboxes are larger targets on a touch screen. When the tasks cannot be loaded, the tab says so with **Try again**, where it was hidden behind a notification. On a phone, a meeting without tasks no longer makes the next meeting with tasks forget that **Tasks** was the tab you chose, as on desktop (#973).

### Settings and administration

- **Settings > System and logs** lists the api and the four worker lanes, read from the log files they write. PostgreSQL, Redis, nginx and the frontend are no longer in it: read their output with `docker compose logs` (#1113).
- The users table under **Settings > Users and access** has a **Terms accepted** column with the day each account accepted, or **Not yet accepted** (#1007).
- **Check speakers heard only briefly** in **Settings > Recording > Advanced > Speech and speaker tuning** stays where it is when you tick or untick it, and its description keeps a readable width beside the limits. On a wide screen the checkbox moved between the line below **Speakers heard only briefly** and the end of that line, and in a narrower window the limits could squeeze the description to a few characters (#975).
- In a narrower window, settings with a wide box beside them, such as **Colour palette**, **Timezone**, the AI model choices and the calendar sign-in fields, keep room to read their name and description, and the box narrows instead. The box had taken nearly the whole row, leaving a few characters a line (#1043).
- In **Settings > AI providers > Advanced > Model downloads**, the Nemotron row says **Waiting to retry** for the ten minutes after a failed preparation, as the word timing aligner's row does. A row in that wait no longer says **Retry** starts now while another preparation keeps the button disabled (#971).
- The **AI providers** and **Transcription** settings pages ask for a provider's model list only when the provider has a key or address and you are an administrator. The server refused each such request on a fresh install with no AI key, and from anyone who is not an administrator (#971).
- Nojoin can sign people in through an OpenID Connect provider such as Authentik or Keycloak, set up with the new `NOJOIN_OIDC_*` variables. New people get an account at their first sign-in, existing accounts link under **Settings > Profile and security > Single sign-on**, and the provider's groups can make people Admins and can be shared with. `NOJOIN_PASSWORD_LOGIN` keeps passwords for everyone, for Owners only, or for nobody (#1088).
- **Settings > Integrations** has **Changes made by assistants**: every change an assistant made to your calendars, which app made it, who was emailed and the outcome, kept for 12 months. It also has **Pending approvals**: when an assistant asks to send an invitation, an update or a cancellation, a notification with **Review** opens it, and the request shows the calendar, the sending address, every recipient, the title, the time, the description and which app asked, with **Approve** and **Decline**. A request expires unsent after 24 hours, and decided ones stay listed for 30 days. The MCP consent page and **Connected apps** say that calendar changes happen at your provider and that mail to attendees waits for your approval (#1094). **Connected apps**, **Pending approvals**, their notification and **Changes made by assistants** name an app as the consent page does: only Claude, returning to `claude.ai`, is called Claude, and any other app is an app on this computer or an unverified app, with the name it gave itself shown as its own (#1111).
- Changing a username, your own under **Settings > Profile and security** or another account's in the users table, signs that account out everywhere and disconnects its connected apps, as a password reset does. Session, API and connector tokens now name their account by its id, in a `uid` claim beside the username in `sub`, and those issued before the upgrade keep working until they expire (#1110).

### API and MCP

- `POST /api/v1/users/me/legal-acceptance` records the signed-in user's acceptance from a browser session, and `/users/me`, the users list and both sign-in answers carry `legal_acceptance_required`. The MCP consent page shows the terms first to an account that has not accepted them (#1007).
- `GET /api/v1/system/download-progress` answers 422 for a `model` it does not know, where it returned idle progress. Without `model`, a Nemotron or aligner download that a stopped worker left behind no longer outranks a newer preparation's progress. Two `POST /api/v1/system/models/prepare` requests sent together queue one preparation, and the second answers 409 (#971).
- New routes: `GET /api/v1/login/methods`, `GET /api/v1/login/oidc/start`, `GET /api/v1/login/oidc/callback` and `POST /api/v1/login/oidc/link` for single sign-on; `GET`, `PUT` and `DELETE /api/v1/recordings/{id}/shares` and `DELETE /api/v1/recordings/{id}/shares/me` and `POST /api/v1/recordings/{id}/shares/me/restore-request` for sharing; `GET /api/v1/users/directory` and `/users/directory/groups` for whom to share with; and `GET /api/v1/speakers/recordings/{id}/speaker-candidates`. `GET /api/v1/recordings` takes `scope=all|mine|shared` and each recording carries `access`, `owner` and `can_leave`. `PUT /api/v1/transcripts/{id}/notes` takes an optional `base_revision` and answers 409 with the code `notes_conflict` when the notes changed since. MCP tools act with the caller's access, so `list_recordings` and `search_context` also cover meetings shared with them, and each result of `list_recordings` carries `access` and, when shared, `owner` (#1088).
- Eight MCP calendar tools are new: `list_calendars`, `get_calendar_event`, `get_free_busy`, `create_calendar_event`, `update_calendar_event`, `cancel_calendar_event`, `respond_to_calendar_invitation` and `get_calendar_send_approval`. Writes email nobody unless `notify_attendees` is true, except a reply to an invitation, which goes to the organiser unless `notify_organiser` is false; they support holds, recurring events, dry runs, idempotency keys and revisions ([MCP.md](../MCP.md#calendars)). A create, update or cancel that would email anyone returns `outcome` "pending_approval" with an `approval` and waits for the user's approval in the web app; `get_calendar_send_approval` reads how it ended. New routes: `POST /api/v1/calendar/proton/connect` with its `/totp` and `/unlock` steps, `GET /api/v1/calendar/assistant-changes`, and `GET /api/v1/calendar/send-approvals` with `POST /api/v1/calendar/send-approvals/{id}/approve` and `/decline`, which take a browser session. `GET /api/v1/system/health` carries `calendar_send_approvals_pending`, the ids of the caller's waiting requests (#1094).
- `list_calendars` and the `calendar` block of every calendar event, write results included, carry `sends_from`: the address that calendar's invitations, updates, cancellations and replies go out from, which on Proton can differ from the address you sign in with. To send from a particular address, an assistant uses the calendar whose `sends_from` matches (#1100).
- A calendar dry run shows the event the write would store: a hold's title carries its `Hold: ` prefix, and the organiser is the calendar's sending address, where it was the sign-in address. A Proton event of yours without attendees reports that address as organiser, where it had none, so a dry run, the result and later reads agree (#1100).
- Each of a task's `linked_recordings` carries `can_open`. It is `false` for a meeting no longer shared with the task's user, whose `name` is then the name it had when their access ended and whose `is_archived` and `is_deleted` read false, and MCP's `list_tasks` gives the same name. Updating a task's `recording_ids` keeps a meeting it already links that is no longer shared (#1093).
- The MCP consent page shows where it will send you, under its heading and above **Allow**, and marks apps Nojoin can't confirm: only Claude, returning to `claude.ai`, shows Claude's logo, and Claude Code and Codex show as an app on this computer. `GET /api/v1/oauth/authorize/info` carries the page's `redirect_host`, `redirect_kind` and `verified_app` (#1108). `GET /api/v1/oauth/grants`, `GET /api/v1/calendar/send-approvals` and `GET /api/v1/calendar/assistant-changes` carry the same three fields for the app behind each entry (#1111).

- `POST /api/v1/recordings/import` takes the limits of `/upload`: it refuses a file over 250 MB with 413, a third upload at once from the same user, counted across both routes, with 429, and, like `/upload` now, an upload that would leave less than 2 GB free on the recordings volume with 507. Send larger files through the chunked import, as the web app does (#1113).
- `POST /api/v1/transcripts/{id}/notes/cancel` with a `notes_run_id` ends that notes run, and answers 409 with the current run's state when another run has replaced it. It takes the level `POST .../notes/generate` does, so someone a meeting is shared with to view gets 403. Both answer with the notes and their `notes_revision`, and while notes generate, they and the recording's `transcript` carry `notes_run_id` and `notes_progress` (#939).
- `PATCH /api/v1/tasks/{id}` answers 409 to completing or reopening an archived task, unless the same request restores it with `"archived": false`; MCP's `update_task` refuses it the same way. Neither the **Tasks** page nor a meeting's **Tasks** tab offers it (#973).
- A NUL character anywhere in a request's text, whether a path or query parameter, a JSON body, a form field or an uploaded file's name, answers 422 naming where it is, and an MCP tool refuses one in any argument. A task's title, a tag's name and the users list's `search` were among the many that answered 500 (#973, #1137).

### Deployment and dependencies

- The worker moves to Transformers 5.22.1. A capture running across the upgrade continues its live speaker labels with clustering instead of Nemotron (#947).
- The frontend moves to Next.js 16.4.6, which carries the security fixes released in 16.4.5. The API and workers move to Celery 5.7.0, SQLAlchemy 2.1.8 and psycopg 3.3.8, and the AI SDKs, still uncapped, now need at least openai 3.49.0, anthropic 2.7.0 and google-genai 3.0.0 (#1048).
- The worker-io image carries one copy of the Claude Code CLI instead of two, about 360 MB less, and the api and worker images no longer store the application files twice, about 80 MB less each. An image built from a working checkout also leaves out the Python tool caches (#1053).
- When Whisper cannot launch its Triton GPU kernels and aligns word timestamps on the CPU instead, `worker-gpu` logs a warning the first time, where it said nothing. A worker image whose Triton does not import now fails to build (#1053).
- `worker-gpu` restarts itself in place once it has gone 15 minutes without a task, never while a capture is recording or paused, and hands back about 1.4 GB of memory on a CUDA install. The first live caption after such a restart takes about 14 seconds while the models load; final transcripts are unaffected. `NOJOIN_WORKER_IDLE_RECYCLE_MINUTES` in `.env` sets the minutes, and `0` turns the restart off (#1054).
- In `docker-compose.example.yml`, `worker-cpu`, `worker-io` and `worker-parse` autoscale from one child, and a child that has used more than 400,000 KiB is replaced after its task, so an idle install runs three prefork children instead of nine (#1054).
- The worker and worker-io images carry dnspython 2.9.2 in place of 2.9.0, which fixes CVE-2026-128089 (#1072).
- `alembic.ini` moves from the repository root to `backend/alembic.ini`, and the bundled Pyannote models from `bundled_models/` to `backend/bundled_models/`. `docker compose exec api alembic ...` works as before, and in a source checkout Alembic now runs as `alembic -c backend/alembic.ini ...` (#1089).
- The api and worker-io images carry `nojoin-proton`, a small Go program that speaks Proton's API; nothing changes in Compose. With a Proton account connected, both reach `mail.proton.me` over HTTPS (#1094).
- No process in the stack runs as root, and no service mounts the Docker socket. The api and worker images run as uid 10001 from their first process, where they started as root and switched to uid 1000 with `gosu`, and their application files are read-only to it. In `docker-compose.example.yml` nginx moves to `nginx:1.31.10-alpine@sha256:7fc0fb4af7bf006aeb31aea88069976060f8f0a0a86b667126742cc17f4e31ae`, running as uid 10001 and listening on 8080 and 8443 inside the container (the host ports stay 14141 and 14443); PostgreSQL and Redis run as their images' own users; every service drops all capabilities and sets `no-new-privileges`, and nginx, PostgreSQL, Redis and the frontend have a read-only root file system. The socket proxy is removed: the log viewer reads log files the api and workers write under `data/logs`. The bundled nginx's TLS certificate moves to `data/tls`, which the api fills on its first start when it is empty. A container that cannot write its data directory or model cache stops and prints the command that fixes it, and so does Redis when it cannot read and write a file in its volume. An existing install needs these steps once, with the stack stopped, from the directory that holds `docker-compose.yml` (#1113):
  1. `git pull`, which brings the new `nginx/nginx.conf` and `docker/init-ssl.sh`. If you pull under a strict umask such as `077`, also run `chmod a+rx nginx docker/init-ssl.sh && chmod a+r nginx/*.conf`, so nginx's uid can read them.
  2. To keep your certificate and the browser exceptions made for it, `mkdir -p data/tls && sudo mv nginx/cert.crt nginx/cert.key data/tls/`. Otherwise the api makes a new one.
  3. `sudo chown -R 10001:10001 data`.
  4. Apply the change below to `docker-compose.yml`, then run `docker compose pull`.
  5. Give the `model_cache` volume to uid 10001. This runs once, as root, for this one command only: `docker compose run --rm --no-deps --user root --cap-add CHOWN --cap-add DAC_OVERRIDE --entrypoint chown worker-cpu -R 10001:10001 /home/appuser/.cache`.
  6. Give the `redis_data` volume to Redis' own user. Redis ran as root until now and wrote `dump.rdb` readable by root alone, so it stops on that file without this. It also runs once, as root: `docker compose run --rm --no-deps --user root --cap-add CHOWN --cap-add DAC_OVERRIDE --entrypoint chown redis -R redis:redis /data`.
  7. `docker compose up -d`. The PostgreSQL volume needs nothing, as PostgreSQL already ran as its image's own user. A reverse proxy that reaches `nojoin-nginx` on Docker's network moves to its ports 8080 and 8443.

  ```diff
   x-worker-base: &worker-base
     image: ghcr.io/valtora/nojoin-worker:latest
     volumes:
       - ./data:/app/data
       - model_cache:/home/appuser/.cache
       - /sys/class/drm:/sys/class/drm:ro
  +  cap_drop: [ALL]
  +  security_opt: [no-new-privileges:true]
  @@ services:
     db:
       container_name: nojoin-db
       image: pgvector/pgvector:pg18-trixie
  +    user: postgres
  +    read_only: true
  +    tmpfs: [/tmp, "/var/run/postgresql:uid=999,gid=999"]
  +    cap_drop: [ALL]
  +    security_opt: [no-new-privileges:true]
  @@
     redis:
       container_name: nojoin-redis
       image: redis:alpine
  +    user: redis
  +    read_only: true
  +    tmpfs: [/tmp]
  +    cap_drop: [ALL]
  +    security_opt: [no-new-privileges:true]
  -    command: /bin/sh -ec 'printf "requirepass %s\n" "$$REDIS_PASSWORD" > /tmp/redis.conf && exec redis-server /tmp/redis.conf'
  +    command:
  +      - /bin/sh
  +      - -ec
  +      - |
  +        for path in /data /data/* /data/appendonlydir/*; do
  +          [ -e "$$path" ] || continue
  +          [ -r "$$path" ] && [ -w "$$path" ] && { [ ! -d "$$path" ] || [ -x "$$path" ]; } && continue
  +          echo "nojoin: $$path is not readable and writable by uid $$(id -u), the user Redis runs as." >&2
  +          echo "nojoin: From the directory that holds docker-compose.yml, run this once. It runs as root, for this one command only:" >&2
  +          echo "nojoin:   docker compose run --rm --no-deps --user root --cap-add CHOWN --cap-add DAC_OVERRIDE --entrypoint chown redis -R redis:redis /data" >&2
  +          echo "nojoin: then start Nojoin again; see \"Data Directory Ownership\" in docs/DEPLOYMENT.md." >&2
  +          exit 1
  +        done
  +        printf 'requirepass %s\n' "$$REDIS_PASSWORD" > /tmp/redis.conf
  +        exec redis-server /tmp/redis.conf
  @@ remove the whole socket-proxy service:
  -  socket-proxy:
  -    container_name: nojoin-socket-proxy
  -    image: tecnativa/docker-socket-proxy
  -    volumes:
  -      - /var/run/docker.sock:/var/run/docker.sock:ro
  -    environment:
  -      CONTAINERS: "1"
  -      POST: "0"
  -    restart: unless-stopped
  -    networks:
  -      - nojoin_net
  -    logging: *default-logging
  @@ api:
       volumes:
         - ./data:/app/data
         - model_cache:/shared_model_cache:ro
  +    cap_drop: [ALL]
  +    security_opt: [no-new-privileges:true]
       environment:
         <<: *shared-app-environment
  -      DOCKER_HOST: tcp://socket-proxy:2375
  @@ api, under depends_on:
  -      socket-proxy:
  -        condition: service_started
  @@ frontend:
       container_name: nojoin-frontend
       image: ghcr.io/valtora/nojoin-frontend:latest
  +    read_only: true
  +    tmpfs: [/tmp, "/app/.next/cache:uid=1001,gid=1001,mode=0700"]
  +    cap_drop: [ALL]
  +    security_opt: [no-new-privileges:true]
  @@ nginx:
       container_name: nojoin-nginx
  -    image: nginx:alpine
  +    image: nginx:1.31.10-alpine@sha256:7fc0fb4af7bf006aeb31aea88069976060f8f0a0a86b667126742cc17f4e31ae
  +    user: "10001:10001"
  +    read_only: true
  +    tmpfs: [/tmp]
  +    cap_drop: [ALL]
  +    security_opt: [no-new-privileges:true]
       ports:
  -      - "${NOJOIN_BIND_ADDRESS:-127.0.0.1}:14141:80"
  -      - "${NOJOIN_BIND_ADDRESS:-127.0.0.1}:14443:443"
  +      - "${NOJOIN_BIND_ADDRESS:-127.0.0.1}:14141:8080"
  +      - "${NOJOIN_BIND_ADDRESS:-127.0.0.1}:14443:8443"
       volumes:
         - ./nginx/nginx.conf:/etc/nginx/nginx.conf:ro
  -      - ./nginx:/etc/nginx/certs
  -      - ./docker/init-ssl.sh:/docker-entrypoint.d/99-init-ssl.sh
  +      - ./nginx:/etc/nginx/certs:ro
  +      - ./data/tls:/etc/nginx/tls:ro
  +      - ./docker/init-ssl.sh:/docker-entrypoint.d/99-init-ssl.sh:ro
  @@ nginx, healthcheck:
  -          "curl -k -f -s -o /dev/null https://127.0.0.1/api/health && curl -k -f -s -o /dev/null https://127.0.0.1/",
  +          "curl -k -f -s -o /dev/null https://127.0.0.1:8443/api/health && curl -k -f -s -o /dev/null https://127.0.0.1:8443/",
  ```
- Release images are signed only by a release workflow run for a pushed `vX.Y.Z` tag, and the workflow can no longer be started by hand. To verify a signature, require the tag's identity and the `push` trigger as [DEPLOYMENT.md](../DEPLOYMENT.md#verifying-an-image-before-deploying) now shows. Every earlier release was signed from its tag push too, so the stricter check accepts them as well (#1113).
- Building the api and worker images from source needs Docker Engine 28 or later (BuildKit 0.20). The images give every application file mode 644 and every directory 755, whatever modes the checkout has, so a checkout made under a strict umask builds images that start, and a source build no longer copies your `docker-compose.yml` into them (#1114).
- The worker and worker-io images run Python 3.12 from python-build-standalone, which carries OpenSSL 3.5, in place of Ubuntu's Python 3.12 on OpenSSL 3.0, so their outbound TLS offers the hybrid post-quantum key exchange X25519MLKEM768, as the api image's already does. torch, CUDA and the pinned packages are unchanged (#1134).
- The api and worker images carry their own FFmpeg 8.1, built from a signed upstream release with only the formats, codecs and filters Nojoin uses, in place of Debian's and Ubuntu's ffmpeg packages and the Mesa and LLVM libraries they pulled in. The api image is about 430 MB smaller and the worker and worker-io images about 290 MB smaller, and every format import accepted before still imports (#1055).
- Chrome and Edge offer **Install Nojoin** in the address bar, which installs Nojoin as an app in a window of its own. Behind a proxy with its own sign-in, such as Cloudflare Access, the browser sends the proxy's cookie for the app's manifest and icons. If the install is still not offered there, let `/manifest.webmanifest` and `/assets/app-icons/` through without sign-in (#1159).

## Upgrade

<!-- Steps beyond the usual upgrade commands, which the release body and DEPLOYMENT.md give. -->

- Upgrade the API and the workers together, as the upgrade commands do: a 3.2.0 worker fails on the missing `users.legal_accepted_at` column until the API has migrated (#1007).
- To autoscale the prefork lanes, copy the `worker-cpu`, `worker-io` and `worker-parse` commands from `docker-compose.example.yml` into your `docker-compose.yml`, which otherwise keeps its fixed pools. The idle restart of `worker-gpu` needs no change (#1054).
- To use single sign-on, copy the `NOJOIN_OIDC_*` and `NOJOIN_PASSWORD_LOGIN` lines from `docker-compose.example.yml` into the `api` service of your `docker-compose.yml`, and set them in `.env` ([ADMIN.md](../ADMIN.md#single-sign-on)). Without them nothing changes (#1088).
- An `.env` copied from an earlier `.env.example` sets `MCP_ANONYMOUS_DISCOVERY=true`, and an api service copied from an earlier `docker-compose.example.yml` passes `${MCP_ANONYMOUS_DISCOVERY:-true}`, so the anonymous MCP handshake stays on after the upgrade. To take the new default, set `MCP_ANONYMOUS_DISCOVERY=false` in `.env`, or remove it there and change the compose line to `:-false`. Keep `true` only if people still connect Codex Desktop without marking the server for OAuth. A Claude connector added with **No sign-in** never signs anyone in: remove it and add it again with **Sign in now** (#1092).
- The first calendar sync after the upgrade fetches every selected calendar in full, to fill the new event fields. It takes a little longer than usual and needs nothing from you (#1094).
- Before starting 3.2.0, give `data/` and the `model_cache` volume to uid 10001 and the `redis_data` volume to Redis' own user, and apply the Compose change, as the steps under Deployment and dependencies give. Until then the api, the workers and Redis stop with the command each needs (#1113).
- Restart the workers with the API, as the upgrade commands do. A notes run under way at the upgrade is ended, and a notes task queued before it exits without writing, so its meeting offers **Generate Notes** again (#939).

## Migration

<!-- Each Alembic revision by id and what it adds or changes, new or retired config keys and environment variables, and the backup format. -->

- Three Alembic revisions run. `ed5d42732014` adds the nullable `users.legal_accepted_at`, with no backfill, so every account except the setup account is asked to accept the terms of use at its next visit (#1007).
- One environment variable is new: `NOJOIN_WORKER_IDLE_RECYCLE_MINUTES`, empty for 15 minutes and `0` for off, which `docker-compose.example.yml` passes to `worker-gpu`. An existing `docker-compose.yml` does not pass it, so the default applies until you add it to `worker-gpu`'s `environment:` block. No config key changed, and `nginx/` needs no action (#1054).
- Backups stay in format 3 and carry each user's acceptance time. An archive made before 3.2.0 restores its users with none, so they are asked at their next visit (#1007).
- Three more Alembic revisions run after `ed5d42732014`. `04b28b70a1fb` adds the `user_identities` table, which links an account to its single sign-on identity and holds its groups. `3885627f5053` adds `recording_shares`. `7c1d2e9a4b60` adds `recording_restore_requests`, which ties an ask to bring back a shared meeting to the owner's task for it. None changes an existing table. Eleven environment variables are new, all optional: `NOJOIN_OIDC_ISSUER`, `NOJOIN_OIDC_CLIENT_ID`, `NOJOIN_OIDC_CLIENT_SECRET`, `NOJOIN_OIDC_DISPLAY_NAME`, `NOJOIN_OIDC_SCOPES`, `NOJOIN_OIDC_USERNAME_CLAIM`, `NOJOIN_OIDC_GROUPS_CLAIM`, `NOJOIN_OIDC_ALLOWED_GROUPS`, `NOJOIN_OIDC_ADMIN_GROUPS`, `NOJOIN_OIDC_AUTO_CREATE` and `NOJOIN_PASSWORD_LOGIN`. Backups carry all three tables (#1088).
- `ac4dec3c4483` adds the event fields above to `calendar_events` with `range_start` and `range_end` backfilled (all-day events at midnight UTC until the next sync moves them into their calendar's zone), `calendar_connections.provider_secrets_encrypted`, and the `calendar_attendee_invites` and `mcp_write_audit` tables, and clears every sync cursor. Backups stay in format 3, carry both new tables, and never carry a Proton session or key passphrase: a restored Proton account shows **Reconnect required**. `9be1af9ef3f5` adds `calendar_send_approvals`, the sends waiting for approval, which backups leave out (#1094).
- `6e20171d1ef9` adds the nullable `calendar_sources.sender_email`, with no backfill: each calendar gains its address at its account's next sync, and `sends_from` is null until then. Backups carry it (#1100).
- `9287d5e583ea` adds the nullable `user_task_recordings.recording_name`, backfilled with each linked meeting's current name, which a task shows once its meeting is no longer shared with its user. Backups carry it (#1093).
- Two revisions run last, after `9be1af9ef3f5`. `e3c9a7b15d42` adds the nullable `transcripts.notes_progress`, and `f1a6c9d2e743` the nullable `transcripts.notes_run_id`. The second ends any notes run still marked generating: its meeting keeps the notes it had and reads as completed, or as pending without notes (#939).
- `ca93f15bd027` adds the nullable `recordings.gist` and the boolean `recordings.gist_live`, false by default, with no backfill: a meeting gets its summary when it is next processed. Backups carry both (#771).

## Rollback

<!-- The revision a downgrade goes back to, the order to roll back in, and what a downgrade loses. -->

- Roll the schema back before the images, because the 3.1.0 API refuses to start against a revision it does not know. With no browser recording in progress and 3.2.0 still running, run `docker compose exec api alembic downgrade bb518dd1f469`, then stop the stack and start the 3.1.0 image tags.
- The downgrade drops `users.legal_accepted_at` and every recorded acceptance, so upgrading again asks every account except the setup account once more.
- The downgrade also drops `transcripts.notes_progress` and `transcripts.notes_run_id` (#939).
- 3.1.0 restores an archive made on 3.2.0, without the acceptance times.
- 3.1.0's images start as root and take `data/` back for uid 1000 by themselves, but not the `model_cache` volume: give it back with the one-off command from the upgrade steps, with `1000:1000` in place of `10001:10001`. With the 3.1.0 `docker-compose.yml` and `nginx/` restored, its nginx makes a new certificate in `nginx/` unless you move `data/tls/cert.crt` and `cert.key` back (#1113).
- The downgrade also drops `recording_restore_requests`, `recording_shares` and `user_identities`: every share goes, the asks to bring a meeting back become ordinary tasks, and accounts created through single sign-on are left without a way to sign in until an administrator gives them a password (#1088).
- Downgrading past `9be1af9ef3f5` drops the calendar sends waiting for approval, which are then never sent. Downgrading past `ac4dec3c4483` deletes Proton connections, with their calendars and events, and drops the change log and the invite records (#1094).
- Downgrading past `9287d5e583ea` drops `user_task_recordings.recording_name`, so tasks show each linked meeting's current name again (#1093).
- Downgrading past `ca93f15bd027` drops `recordings.gist` and `recordings.gist_live`, and every meeting's summary with them (#771).

## Known issues

<!-- Only problems Nojoin can fix, each with its open issue. A limit set by a dependency or a provider belongs in the guide for that feature. -->

- Live lines can move words between speakers at a turn change before they lock, and past eight voices a live reply's first words can still go to the previous speaker (#776, #813, #888).

## Browser capture

<!-- Changes to the supported browsers and operating systems, or to how capture behaves. -->
