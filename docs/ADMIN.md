# Nojoin Administration Guide

This guide is for Owners and Admins of a self-hosted Nojoin installation. [USAGE.md](USAGE.md) covers everyday use, and [DEPLOYMENT.md](DEPLOYMENT.md) covers the stack and `.env`.

## Roles

| Role | Access |
| --- | --- |
| Owner | Everything an Admin has, plus creating, promoting, changing and deleting Owners. |
| Admin | Users, invitations, and the administrator settings. |
| User | Their own recordings, tags, People library, settings and connected services, and the meetings others share with them. |

Some actions also need superuser rights, which only the account created at first-run setup (the setup account) has: editing an existing user's username, password, active status or AI analysis limit, backup and restore, and viewing or downloading logs. Settings shows these to the setup account alone. Other Owners and Admins can still create and delete accounts and change roles in the users table, within the Owner limits above.

An installation always keeps at least one active Owner, since only an Owner can make another. Nojoin refuses to change the role of, deactivate or delete the last one and says why, so make another account an Owner first. The same goes for superuser rights: Nojoin refuses to deactivate or delete the last active account that has them, or to take them away from it. No account can deactivate itself, so the setup account cannot sign itself out for good. Each rule holds when two accounts change each other at the same moment: one change goes through and the other is refused.

## Users and Invitations

Registration is by invitation only. **Settings > Users and access** has three parts:

- **Invitations** creates a sign-up link for the User or Admin role, valid for 1 to 365 days (default 7) and 1 to 100 uses (default 1). Revoking a link stops it working and keeps it listed; a revoked link can then be deleted. People who join through a link choose their own password. A link works only while the account that made it is an active Owner, Admin or superuser: when that ends, its open links are revoked and stay revoked, and the edit and delete dialogs in the users table say so first.
- **Users** creates an account directly with a temporary password. The new user must change it at first sign-in, and until then can only view their profile, change the password and sign out. Resetting someone's password applies the same rule, signs them out everywhere and disconnects their connected apps, such as Claude and Codex. Deactivating an account disconnects them too, and so does changing its username, whether the setup account changes it or the person changes their own.
- **AI analysis** caps the meeting analyses each person can start per day, counted from midnight UTC. Each analysis is one long call against that person's AI provider quota. Leave it blank or 0 for no cap. To give one person a different cap, the setup account edits them in the users table: blank uses the installation's cap, 0 means none.

A username can have up to 64 characters, spaces included, but no line breaks or invisible characters. Spaces at either end are dropped, and a run of spaces becomes one. Two accounts cannot have names that differ only in capital letters, though sign-in still needs the capitals as they were set. These rules apply when an account is created or its username changes. An older username that breaks them keeps working, and a restored backup keeps its usernames as they were.

Passwords need at least 8 characters, and one made entirely of whitespace is refused. Passwords set before this rule keep working until they are next changed or reset.

### Terms of Use

Every account except the setup account accepts the [terms of use](LEGAL.md) for itself the first time it signs in, Owners and Admins included, whether it joined through an invitation or was created in the users table. Someone with a temporary password changes it first. Accounts that existed before 4.0.0 are asked at their next visit; the setup account accepted during setup and is not asked again. Until an account accepts, it sees the terms in place of every page, with **Sign out** the only other choice, and Nojoin refuses to start a recording or import audio for it, through the API too ([SECURITY.md](SECURITY.md#terms-of-use-acceptance)). A recording already running carries on.

The users table's **Terms accepted** column shows the day each account accepted, in your timezone, or **Not yet accepted**. The setup account of an installation set up before 4.0.0 has no recorded date and shows a dash. Nobody can accept for someone else, and no setting changes or clears the date.

## Single Sign-On

Nojoin can sign people in through an OpenID Connect provider such as Authentik, Keycloak or Entra ID. It is off until `NOJOIN_OIDC_ISSUER`, `NOJOIN_OIDC_CLIENT_ID` and `NOJOIN_OIDC_CLIENT_SECRET` are all set in `.env` and passed to the `api` service ([docker-compose.example.yml](../docker-compose.example.yml) passes them). If only some of the three are set, the api refuses to start and names the missing ones. Nojoin uses the authorization code flow with PKCE and accepts only asymmetrically signed ID tokens.

### Setting Up the Provider

Register Nojoin at the provider as a confidential web client with this redirect URI, built from `WEB_APP_URL`:

```text
https://<WEB_APP_URL host>/api/v1/login/oidc/callback
```

The issuer is the URL whose `/.well-known/openid-configuration` the provider publishes. The `api` container fetches that document and the signing keys, so it must be able to reach the issuer over the network.

In Authentik:

1. Create an **OAuth2/OpenID Provider** with client type **Confidential**, and add the redirect URI above under **Redirect URIs** (strict).
2. Leave the default scope mappings (`openid`, `email`, `profile`). Authentik's `profile` mapping includes a `groups` claim with the names of the user's groups, so set `NOJOIN_OIDC_SCOPES=openid email profile`.
3. Create an **Application** for the provider. Its slug forms the issuer: `https://<authentik host>/application/o/<slug>/`.
4. Copy the client ID and secret into `.env`, then run `docker compose up -d api`.

### Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `NOJOIN_OIDC_ISSUER` | | The issuer URL. Must be `https://`, except `http://localhost` for testing. |
| `NOJOIN_OIDC_CLIENT_ID`, `NOJOIN_OIDC_CLIENT_SECRET` | | The client registered at the provider. |
| `NOJOIN_OIDC_DISPLAY_NAME` | `SSO` | The provider's name on the sign-in button and in messages. |
| `NOJOIN_OIDC_SCOPES` | `openid profile email groups` | Space-separated. `openid` is always added. |
| `NOJOIN_OIDC_USERNAME_CLAIM` | `preferred_username` | The claim a new account's username comes from. |
| `NOJOIN_OIDC_GROUPS_CLAIM` | `groups` | The claim holding the user's group names. |
| `NOJOIN_OIDC_ALLOWED_GROUPS` | | Comma-separated. When set, only members of at least one of these groups can sign in through the provider. |
| `NOJOIN_OIDC_ADMIN_GROUPS` | | Comma-separated. When set, members become Admins and everyone else Users, at every sign-in. When empty, roles stay as administrators set them. |
| `NOJOIN_OIDC_AUTO_CREATE` | `true` | `false` lets only accounts linked beforehand sign in through the provider. |
| `NOJOIN_PASSWORD_LOGIN` | `enabled` | `enabled`, `owner_only` or `disabled`. See below. |

### Accounts

Nojoin matches a provider identity by its issuer and subject, never by email address, so an account at the provider cannot take over a Nojoin account that happens to share its email.

- **New people.** With auto-create on, the first sign-in creates a User account named after the username claim. Characters other than unaccented letters, digits, `.`, `_`, `@` and `-` become `-`, and a long name is cut to 60 characters. If that username is taken, whatever its capitals, Nojoin adds `-2`, `-3` and so on. Such an account has no password. Its owner cannot set one, and an administrator cannot give it one either. No account is created before first-run setup has made the owner, so single sign-on cannot take the place of setup.
- **Existing accounts.** Someone who already has a Nojoin account links it under **Settings > Profile and security > Single sign-on** with the **Link** button, which carries the provider's name. The provider asks them to sign in again, so a session left open on a shared computer cannot be linked to someone else's identity. An account links to one identity, and an identity to one account. The password keeps working as long as the password policy allows it.
- **Each sign-in** refreshes the account's email, display name and groups from the provider. If `NOJOIN_OIDC_ADMIN_GROUPS` changes someone's role, their other sessions end, and if they are no longer an Admin the open invitations they made are revoked. An Owner's role never changes through the provider, so an empty or misconfigured admin group cannot lock the installation out. A deactivated account cannot sign in through the provider either.
- **Taking access away** at the provider, such as removing someone from `NOJOIN_OIDC_ALLOWED_GROUPS`, stops their next sign-in through it. Sessions already open run until they expire, after at most 12 hours, and a password sign-in still works while the password policy allows it. To end someone's access at once, the setup account deactivates them in **Settings > Users and access**.

### Password Sign-In

`NOJOIN_PASSWORD_LOGIN` decides what the password form still does once SSO works:

- `enabled` keeps passwords and invitation links working as before.
- `owner_only` lets only Owners sign in with a password, as a way back in when the provider is down. Invitation links stop working, so new people arrive through the provider.
- `disabled` turns the password form off for everyone. The api refuses to start with this value when SSO is not configured, since nobody could sign in. It also stops the setup account signing in with its password, so link that account to its identity first, or it cannot sign in at all.

### Groups and Sharing

The groups from the provider are also share targets. Someone sharing a meeting can pick any group they are a member of themselves, and the meeting is then shared with everyone who is in that group at their latest sign-in. Removing a person from a group at the provider takes effect the next time they sign in through it. Nojoin does not query the provider in between, and a password sign-in does not refresh the groups. Groups exist only for accounts that sign in through the provider. An account without a linked identity has none.

## Settings Structure

Settings is grouped by subject. The setup account sees fourteen categories, other Owners and Admins thirteen, and everyone else nine. A link to a category the account cannot see opens the settings index instead.

| Group | Category | Who sees it |
| --- | --- | --- |
| General | Profile and security | Everyone |
| | Users and access | Administrators |
| | Appearance | Everyone |
| | Integrations | Everyone (calendar sign-in credentials are administrator-only) |
| Meetings | Recording | Everyone |
| | Transcription | Everyone (engine, model and transcription endpoint are administrator-only) |
| | Notes and live assistance | Everyone |
| | Your AI | Everyone |
| | AI providers | Administrators |
| Data | Backup and restore | The setup account |
| | Privacy | Administrators |
| | System and logs | Administrators (the logs: the setup account) |
| About | Updates | Everyone |
| | Help | Everyone |

Each category has its own route, such as `/settings/recording`, and older `?tab=` links redirect to the matching category.

A save sends only the settings you changed, so a Settings page left open in another tab, or by another administrator, does not put back its older copy of a setting changed since. When two pages change the same setting, the later save wins.

Settings that are rarely changed, that can degrade output if set wrong, that need outside credentials, or that only matter with several users sit in a collapsed **Advanced** block at the foot of their category. Its header shows how many settings inside differ from their default and how many need attention, and it opens when a search result or link points inside it. Search finds individual settings, including those behind **Advanced**.

On pages everyone can open, a setting marked **Everyone** applies to the whole installation and one marked **This browser** is kept only in that browser. Everything on the administrator-only pages applies to the whole installation, so those pages carry no marks.

## Administrator Settings

LLM provider API keys, the Hugging Face token and the transcription endpoint's keys are set only in `.env`, followed by a restart. No settings field accepts them. The settings page and API show administrators the first and last characters of each, and tell other users only that one is set. The addresses of the Ollama servers, the transcription endpoint and the queue, the endpoint's Cloudflare account ID and the recordings directory go to administrators alone.

### AI Providers

**Settings > AI providers** sets the AI everyone uses unless they connect their own subscription ([USAGE.md](USAGE.md#your-own-subscription-cli-oauth)).

- **Default provider** shows the install's provider, set by `LLM_PROVIDER` or, when that is empty, by the only provider key in `.env`, and lets you choose its model. No provider has a default model: until you choose one the page reads **No model selected** and every AI feature fails. **Test connection** checks the key or address, reloads the model list, and runs one short request on the selected model and on the Meeting Edge model when one is set, each model once. With no model selected it runs no request: it says the provider is reachable and asks you to choose a model. Each model gets its own line: it passed, or why it failed (the provider does not know the model, refused the key, is rate limiting it, did not answer within 20 seconds, or 60 for Ollama, which may still be loading the model, or answered without the JSON asked for). A failed model can still be saved. Nothing is tested until you press the button, and nothing is saved by it.
- Anthropic's API does not accept a temperature setting on any Claude model, so Claude's notes and titles vary more from run to run than other providers', which Nojoin runs at a low temperature.
- With Ollama, the page shows the address from `OLLAMA_API_URL` and sets the **Context window** sent as `num_ctx`, with the GPU memory it needs at about 190 KiB per token on a 14B model. `OLLAMA_CONTEXT_WINDOW` in [DEPLOYMENT.md](DEPLOYMENT.md) explains sizing, and [USAGE.md](USAGE.md#long-meetings-and-ollama) what happens to a meeting longer than the window. **Thinking** (off unless you turn it on) lets a model that supports it reason before it answers; the page checks the selected model and says whether it does ([USAGE.md](USAGE.md#thinking-with-ollama)). It is saved in the install's configuration, with no environment variable.
- **Meeting Edge** turns live guidance on or off for everyone and chooses its model.
- Under **Advanced**:
  - **Fallback provider** comes from the `SECONDARY_` variables ([DEPLOYMENT.md](DEPLOYMENT.md#configure-env)); choose its model here. Its own **Test connection** checks the fallback's own key (`SECONDARY_<PROVIDER>_API_KEY`, never the default provider's) or address, and runs its models the same way, with an Ollama fallback's own context window and thinking setting. Without a model the fallback is off, the workers log a warning once, and the **Advanced** block reads **1 needs attention**. With Ollama as the primary, a hosted fallback is recommended for long meetings. An Ollama fallback's address is checked when you change it: one that does not resolve, or that points at a loopback address or a Nojoin service, is refused with the reason, and the page saves nothing until it is corrected. An address already saved, or set in `.env`, is not checked again on save, so an Ollama server that has gone offline does not stop other changes saving. Where it is used, the fallback's own saved address is trusted as the primary's is, so a fallback on another private address or `host.docker.internal` runs beside a primary elsewhere. If it is refused all the same, as an `.env` value that is not a URL is, the fallback is off: the reason is logged on each request and **Service health** reads **Fallback off**.
  - **Hugging Face** shows whether `HF_TOKEN` is set. Speaker separation runs from the bundled models without it; the token is needed only to download them again from Hugging Face.
  - **Model downloads** lists the speech and speaker models with their state: **Ready**, **Bundled**, **External** or **Missing**. **Download** fetches a missing model with progress in place, one at a time. The optional **Nemotron** row shows its **397 MB** size and **Missing**, **Downloading**, **Ready**, **Failed** or **Waiting to retry** state; **Retry** repairs a failed preparation through the same worker action, and is disabled while another preparation runs. Like inactive transcription models, it stays listed when unused: Nemotron requires a CUDA worker and `speaker_engine=auto`. **Delete** removes a downloaded model, or clears a download that stopped part-way. It refuses while models are being downloaded or checked, however long that takes. Deletion runs on a worker, so one must be running. Bundled models cannot be deleted, and neither can a Pyannote model found in the personal cache (`~/.cache/huggingface/hub`), which is still used and shows as **External**.
    - **Unused** marks a speech model that is on disk but that nothing loads: Canary, which Nojoin no longer has, Parakeet's older int8 files, the engine you did not choose, and any Whisper size other than the chosen one. The row shows its size on disk and, for a model you can still choose, how much choosing it again downloads. **Delete** asks first and then frees that space; Nojoin never deletes one by itself. It refuses while models are being prepared, and for a model you can still choose also while a recording is being captured or processed, since a reprocess can use another engine. Nothing is marked **Unused** while `config.json` cannot be read, because Nojoin cannot tell which model you chose.
  - **Subscription usage** shows the tokens each person sent through their own Claude or ChatGPT subscription over the last 7 days, the last 30 days and all time, with a request count and a **Status** of **OK**, **Approaching** or **Limited until** a reset time. Usage is shown in tokens, never money.

### Transcription

The transcription engine and model, under **Advanced** in **Settings > Transcription**, apply to every user and are stored in `data/config.json`. A new install uses Whisper with the `turbo` model; Parakeet is the alternative. Choosing a model that is not on the server asks whether to download it now or on first use. Waiting is safe, but live transcription and Meeting Edge wait for the download when it is first needed. Parakeet transcribes in windows of at most 30 seconds ([DEPLOYMENT.md](DEPLOYMENT.md#gpu-acceleration)). The [transcription endpoint](#transcription-endpoint) can take over final transcripts, live captions or both from this engine. While it has live captions, this engine writes them only when the endpoint fails and its model is already downloaded.

#### Transcription Endpoint

**Transcription endpoint**, under **Advanced** in **Settings > Transcription**, sends meeting audio to a hosted speech-to-text service for final transcripts, live captions or both, in place of the engine above. It suits a server without a GPU, or a hosted model you prefer. It is off by default.

**While either switch is on, meeting audio leaves this server.** With final transcripts on, every recording processed on the installation, whether captured, imported or reprocessed, is uploaded to the chosen provider. With live captions on, each meeting's audio is uploaded in short clips while it runs. The provider's own terms and retention apply to that audio. Speaker separation, voiceprints and Meeting Edge stay on the server.

**Provider** chooses the service. Each provider reads its own key from `.env`, and the card names the variable the chosen one needs:

| Provider | Audio goes to | Set in Settings | Key in `.env` | Windows of at most |
|---|---|---|---|---|
| OVHcloud AI Endpoints | `oai.endpoints.kepler.ai.cloud.ovh.net` | Model | `OVH_AI_ENDPOINTS_TOKEN` | 5 minutes |
| Cloudflare Workers AI | `api.cloudflare.com` | Account ID and model | `CF_WORKERS_AI_TOKEN` | 30 seconds |
| OpenAI-compatible service | The address you enter | Address and model | `TRANSCRIPTION_ENDPOINT_API_KEY` | 5 minutes |

The OpenAI-compatible service is the default. A key is set only in `.env`, followed by `docker compose up -d` (a plain restart does not read `.env` again), and the card shows whether the chosen provider's key is set, masked as the AI provider keys are. It is sent as a bearer token and is never logged or written to `data/config.json`. OVHcloud's and Cloudflare's addresses are fixed: Nojoin sends their audio nowhere else.

Every provider shares three controls:

- **Send final transcripts to the endpoint** sends recordings for their final transcripts, once the provider's settings are filled in. The card saves with its **Save** button rather than as you type.
- **Send live captions to the endpoint** sends the live captions of meetings started after it is on ([Live Captions Through the Endpoint](#live-captions-through-the-endpoint)). It needs the provider's settings filled in too, and works with or without the switch above.
- **Test connection** sends one second of silence to the saved provider and says whether it answered. Silence often comes back with no words, so it cannot always tell whether the provider gives word timings. A key that is not set is named by its variable. While either switch is on and the chosen provider's token is not set, the card warns that every final transcript would fail, or, with live captions alone, that they could not use the endpoint. It tests what is saved, whether the endpoint is on or off. It runs in the API with a 30-second limit and no retry, so the page does not wait behind a meeting on the GPU queue.

Each provider's key reaches the containers only if your `docker-compose.yml` passes it, with `OVH_AI_ENDPOINTS_TOKEN: ${OVH_AI_ENDPOINTS_TOKEN:-}`, `CF_WORKERS_AI_TOKEN: ${CF_WORKERS_AI_TOKEN:-}` and `TRANSCRIPTION_ENDPOINT_API_KEY: ${TRANSCRIPTION_ENDPOINT_API_KEY:-}` in the shared `x-shared-app-environment` block that the api and the workers use, as `docker-compose.example.yml` has them. A `docker-compose.yml` copied before 4.0.0 lacks those lines ([DEPLOYMENT.md](DEPLOYMENT.md#upgrading-from-before-400)).

##### OVHcloud AI Endpoints

1. Create an AI Endpoints access token in the OVHcloud Control Panel, under **Public Cloud > AI Endpoints**.
2. Put it in `.env` as `OVH_AI_ENDPOINTS_TOKEN=<token>` and run `docker compose up -d`.
3. Choose **OVHcloud AI Endpoints** as the **Provider**. **Model** starts as `whisper-large-v3-turbo`; another speech-to-text model from the [AI Endpoints catalogue](https://endpoints.ai.cloud.ovh.net/) works too. Press **Save**.
4. Press **Test connection**. It should say that OVHcloud answered.
5. Turn on **Send final transcripts to the endpoint** and save. The next recording to finish processing uses it, and so does **Retry processing** on an earlier one.

OVHcloud returned word timings for every word when it was checked, so the forced aligner was not needed.

##### Cloudflare Workers AI

1. In the Cloudflare dashboard, create an API token from the **Workers AI** template, which grants Workers AI Read and Edit, and copy the **Account ID** shown on the Workers AI page ([Cloudflare's guide](https://developers.cloudflare.com/workers-ai/get-started/rest-api/)).
2. Put the token in `.env` as `CF_WORKERS_AI_TOKEN=<token>` and run `docker compose up -d`.
3. Choose **Cloudflare Workers AI** as the **Provider** and enter the **Account ID**, 32 characters of 0-9 and a-f. **Model** starts as `@cf/openai/whisper-large-v3-turbo`. The model must be one that answers with segments, as that one does. `@cf/openai/whisper` and `@cf/openai/whisper-tiny-en` give word timings without segments, so Nojoin cannot use them. Press **Save**.
4. Press **Test connection**. It should say that Cloudflare Workers AI answered. A model that answers without segments fails it with that reason.
5. Turn on **Send final transcripts to the endpoint** and save.

Cloudflare charges $0.000513 per audio minute for [Whisper large v3 turbo](https://developers.cloudflare.com/workers-ai/models/whisper-large-v3-turbo/), about 3 cents an hour, at its [published prices](https://developers.cloudflare.com/workers-ai/platform/pricing/) when this was written. Every account has a free allocation of 10,000 neurons a day, about 3.5 hours of audio at 46.63 neurons a minute. On the Workers Free plan Cloudflare refuses requests once that is used up, until it resets at 00:00 UTC: the recording fails at once with that reason instead of retrying, and **Retry processing** runs it again after the reset. The Workers Paid plan bills the audio beyond the allocation instead. A model that Cloudflare runs on the Workers Paid plan only fails each recording on the Free plan with that reason. Nojoin sends the recording's language when it has one, and leaves the model's other options (`vad_filter`, `beam_size` and the decoding thresholds) at Cloudflare's defaults. Cloudflare's [error codes](https://developers.cloudflare.com/workers-ai/platform/errors/) explain the code a failed recording's reason quotes.

##### Any OpenAI-Compatible Service

Choose **OpenAI-compatible service** for any other service that follows OpenAI's `audio/transcriptions` API (`POST {address}/audio/transcriptions`), such as OpenAI itself or a Whisper server on your network.

- **Address** is the API's base address, such as `https://api.openai.com/v1`, or `http://whisper.lan:8000/v1` for a Whisper server on your network. It must start with `http://` or `https://` and hold no user name, password or query string. A new address passes the same outbound check as an Ollama address: one that does not resolve, or that points at a loopback address or a Nojoin service, is refused with the reason. Private network addresses and `host.docker.internal` are allowed. An address already saved is not checked again.
- **Model** is the model name the service expects, such as `whisper-1`. It must answer with timestamps (`response_format=verbose_json`). A model that returns plain text fails each recording with that reason.
- **API key** comes from `TRANSCRIPTION_ENDPOINT_API_KEY`. Leave it empty for a server that needs no key. Nojoin sends the key to whatever **Address** is saved, and any administrator can change the address, so an administrator chooses where the key goes even without access to `.env`. Give the role only to people you trust with the key, or use a key that works for this service alone.
- One hosted service of this kind is [NexRoute](https://nexroute.run): **Address** `https://nexroute.run/v1`, **Model** `whisper-large-v3-turbo`, and its key in `.env` as `TRANSCRIPTION_ENDPOINT_API_KEY`. It charges $0.000079 per minute of audio, about $0.005 an hour, by the second with a 6-second minimum for each request. Transcription is not part of its free tier.

To set it up, put the key in `.env` and run `docker compose up -d`, enter the **Address** and **Model** and save, press **Test connection**, then turn the endpoint on and save.

##### How Recordings Are Sent

Each recording is sent in windows cut at its quietest moments, as 16 kHz WAV: at most five minutes, under 10 MB, for OVHcloud and an OpenAI-compatible service, so no request nears the 25 MB upload limit common to these services, and at most 30 seconds for Cloudflare. Cloudflare documents no upload limit for Whisper, but its own long-audio guide sends pieces of about 1 MB, which a 30-second window is. A window that holds only silence is not sent. A request to OVHcloud or an OpenAI-compatible service asks for segment and word timestamps; a service that refuses `timestamp_granularities` gets the window once more without them, and the rest of the recording goes without. Cloudflare's Whisper gives word timings inside its segments. Word timings from the provider are used as they come. Where it gives none, the forced aligner times the words on this server, and its model is downloaded on first use ([Forced Word Alignment](ARCHITECTURE.md#forced-word-alignment)). A rate limit, a server error or a lost connection is retried up to four times per window, waiting 2, 10 and 30 seconds or what `Retry-After` asks, up to two minutes. A recording that still fails shows the reason, such as a refused key or a model the provider does not know, and **Retry processing** runs it again. An OpenAI-compatible server behind a proxy must answer each window within the proxy's time limit: Cloudflare's proxy gives up after 100 seconds and answers 524, which the reason names.

On automatic language, the language the provider hears in the first window with speech is kept for the rest of the recording, as local Whisper keeps one language for a file. While final transcripts go to the endpoint, the language choices are Whisper's.

##### Live Captions Through the Endpoint

**Send live captions to the endpoint** suits a server whose CPU cannot keep up with live transcription. A meeting takes the switch as it is when its live captions start, so one already running keeps the engine it started with.

- Meeting audio reaches the server every 2 seconds. Each time, the speech that has finished since the last request goes to the provider in one request of at most 30 seconds, with up to 5 seconds of the audio before it so the first words are not clipped. That is at most one request every 2 seconds, 1,800 an hour, and fewer when people pause. The run-up is sent again with each request, so an hour of steady talk sends between two and three and a half hours of audio. A server that falls behind sends one request for each 30 seconds it catches up.
- Captions show whole lines. **Refine live words** is off for these meetings, on a GPU server too, since each of its steps would be a request of its own.
- Word timings are the provider's. The forced aligner does not run on live captions, so a line the provider gives no word timings for shows without them until the final transcript replaces it.
- On automatic language the provider detects the language of each request. Once three answers with words agree, the meeting keeps that language and sends it with each request after. A set language is always sent.
- When a request fails, the endpoint is not tried again for that meeting for 30 seconds, doubling to five minutes, or longer if the provider asks for longer. A refused key, a model the provider does not know, a used-up Cloudflare allocation, a model that needs a paid plan or an answer Nojoin cannot read stops it for that meeting until the endpoint settings change or the worker restarts.
- Meanwhile this server's engine writes the captions if its model is already downloaded; otherwise the captions pause. Nojoin never downloads a model during a meeting. The capture view shows a notice that says which, and when the endpoint is tried again. An administrator's notice links to **Settings > Transcription**.
- Turning the switch off stops the uploads from the meeting's next step. This server's engine writes the rest of its captions, or they pause if its model is not downloaded.

The final transcript follows **Send final transcripts to the endpoint**, whichever wrote the captions. Check how your provider bills before turning this on. On Cloudflare an hour of meeting comes to between about 6,300 and 9,800 neurons, so the free allocation of 10,000 a day covers one to one and a half hours of live captions, and the Workers Paid plan charges about 7 to 11 cents an hour beyond it. A provider that rounds each request up to a minimum length charges more than the audio suggests.

To stop sending final transcripts, switch **Send final transcripts to the endpoint** off and save: recordings processed after that use the local engine again. **Reprocess** offers the endpoint while final transcripts go to it, and selects it by default; anyone can still pick a local engine for one recording ([USAGE.md](USAGE.md#retry-processing)). A reprocess runs on the provider saved when it starts. Turning it off stops new uploads at once: a reprocess queued for it runs on the local engine instead. Speakers are always found on this server; sending audio to a hosted speaker-separation service is not supported.

Live speaker labels default to `auto` and require a CUDA worker; CPU workers do no live speaker clustering. An existing configuration without the key inherits `auto`, while a stored `off` stays off. The install-wide `live_speaker_labels` (`off` or `auto`) and `speaker_engine` (`auto` or `classic`) keys are managed in `data/config.json` or through the administrator settings API; neither has a settings-page control. Engine selection applies when a capture's labels first start and stays with that capture. Personal settings cannot override it. See [Live Speaker Labels](DEPLOYMENT.md#live-speaker-labels).

`sentence_start_correction` (in `data/config.json`, on by default) is install-wide too, and has no setting on the page. On, the first words of a reply that the speaker model gave to the previous speaker move to the person replying, live and when a recording is processed ([USAGE.md](USAGE.md#live-transcription)); set it to `false` to assign speakers as without it. A change reaches the next live step and the next processing run.

Live word settling is install-wide too, set as **Refine live words** under **Advanced** in **Settings > Transcription**, with its timing under **Fine-tune** beneath it, or as keys in `data/config.json`: `live_text_settling` (`off`, shown as **Off**; `auto`, the default, **On with a GPU**, which settles on CUDA workers only; or `always`, **On, also without a GPU (heavy)**, which also settles on CPU workers at a high CPU and RAM cost), `live_text_settling_k` (**How soon a word is fixed**: matching checks before a word settles, 1 to 10, default 3) and `live_text_settling_window_s` (**Audio checked again**: audio per pass, 2 to 30 seconds, default 10). Settling steps every 2 seconds, so a window of 2 × (K + 1) seconds or less can fix words before they are checked K more times; the page warns about such a pair, which it does not refuse. A configuration without the mode inherits `auto`, while a stored `off` stays off. A meeting whose live captions go to the [transcription endpoint](#live-captions-through-the-endpoint) has settling off whatever the mode. See [Live Transcription](USAGE.md#live-transcription).

With automatic selection, verified Nemotron assets improve live labels for small meetings. Missing assets keep clustering labels for the whole capture; live labels do not request a download. An eligible final pass requests preparation after the capture ends, so a later eligible capture can use Nemotron once preparation completes. Prepare before recording through **Settings > AI providers > Advanced > Model downloads > Nemotron** to avoid first-use fallback and queue delays. The model-status API reports the download state separately from asset verification (`missing`, `partial`, `verified` or `invalid`); explicit preparation repairs an interrupted or invalid copy, and deletion removes the managed cache. The preparation the server queues when it starts also repairs an invalid copy, so one prepared before an upgrade that changed the pinned Transformers version needs no **Retry**. These assets are optional: their absence does not make the installation's core services unready. [Optional Native Speaker Assets](DEPLOYMENT.md#optional-native-speaker-assets) lists the preparation, status and deletion endpoints.

`speaker_engine` also chooses the final speaker pass on a CUDA worker, for captures, imports and reprocessing, whether live labels are on or off. On `auto`, the first eligible recording queues the Nemotron download (about 397 MB, to the model cache) and keeps community-1. Once the assets are verified, final processing combines community-1 with Nemotron unless all eight of Nemotron's speaker channels hold real speech, and merges that combination's smallest extra speakers into their nearest voices for a recording with a speaker cap it would exceed ([Final Speaker Pass](ARCHITECTURE.md#final-speaker-pass)). `classic` keeps community-1 and downloads nothing.

### Notes Structure and Glossary

**Notes structure** (in **Settings > Notes and live assistance**) and **Glossary** (in **Settings > Transcription**) each have a shared value you maintain for everyone, beside each user's own.

- Shared notes structures are visible to everyone and editable only by an administrator. Mark one as the shared default for anyone who has not chosen their own. Users who want different text copy a shared structure into their own list.
- Only the section structure is editable. Accuracy, attribution, table formatting and the response format are fixed by Nojoin.
- Each set of notes keeps the structure text it was generated from, so editing or deleting a structure never changes past notes.
- The shared glossary is read-only to users and merged with each user's own. Where both define a term, the user's definition wins.

### Calendar

**Settings > Integrations**, under **Advanced**, holds the installation's Google and Microsoft calendar sign-in credentials. [CALENDAR.md](CALENDAR.md) covers registering the apps.

### Exported Files

**Settings > Appearance > Exported files** sets whether PDF, Word and text exports carry Nojoin branding: the logo and name on the letterhead, and a "Generated by Nojoin" footer line linking to nojoin.co.uk. It is on by default and applies to everyone. Off, exports keep the same layout on a plain letterhead in neutral slate, for documents sent under your own name. The analytics explanations still name Nojoin where they say how a figure was measured.

### Privacy

**Settings > Privacy** turns the six-hourly usage diagnostics on or off and shows this installation's random ID, the endpoints, what each payload contains, and when each was last sent or why it failed. The daily install heartbeat is shown too but has no switch here; `NOJOIN_TELEMETRY_ENABLED=false` in `.env` stops it. [TELEMETRY.md](TELEMETRY.md) has the full disclosure.

### Backup and Restore

**Settings > Backup and restore** exports and restores the whole installation, and only the setup account sees it. Read [BACKUP_RESTORE.md](BACKUP_RESTORE.md) first: an archive holds every user's password hash and calendar credentials, so treat it as a secret.

### System and Logs

**Settings > System and logs** shows:

- Service health, refreshed every 30 seconds: database, queue, worker, FFmpeg, storage, transcription model, speaker separation, processing device and AI. The AI check reads **Configured** when the default provider has a credential and a model, **No model selected** when it has a credential but no model, **Fallback only** when only the fallback can answer, **Fallback off** when the fallback Ollama's address is refused, and **Not configured** when there is no provider.
- Live logs from the api or one of the four worker lanes, or all of them, filtered by text, regular expression or level. Only the setup account sees these. **Download** saves the chosen service's whole log, or with **All services** the newest 10,000 lines of each service in one file, in time order and marked with the service's name as in the live view. They come from the log files those services write under `data/logs` ([DEPLOYMENT.md](DEPLOYMENT.md#service-logs)). PostgreSQL, Redis, nginx and the frontend are not listed: read their output with `docker compose logs` on the server.

### Updates

**Settings > Updates** shows the installed and latest versions and each release's notes ([USAGE.md](USAGE.md#updates)). Administrators also see the upgrade commands, which are those in [DEPLOYMENT.md](DEPLOYMENT.md#updating-a-deployment), and whether the update includes a security fix. While the server is behind the latest release, Owners and Admins have an **Update to** entry in the navigation that nothing hides, and get a notification they can put off until their next sign-in or for a week. A security release cannot be put off for a week. Users without an administrator role see only the versions and the notes.

## Operational Notes

- Back up before upgrading ([DEPLOYMENT.md](DEPLOYMENT.md#upgrading-and-migration)).
- For remote access, set a trusted public origin with `WEB_APP_URL` ([DEPLOYMENT.md](DEPLOYMENT.md#remote-access-and-trusted-public-origin)).
- [CAPTURE.md](CAPTURE.md) covers browser support and missing audio. For a failed upload, transcode, live transcription, finalise or discard, check the API and worker logs.
- Paused recordings, and captures interrupted without a pause, are kept indefinitely and never cleaned up automatically.
