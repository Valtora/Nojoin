<!--
Maintainer: this is the body of the GitHub release, which Settings > Updates in
the app shows too. When the release is published, release.yml fills in the
version, the image digests and the commit list where the double-brace
placeholders stand. Keep all three, the link to the full notes and the two
collapsed blocks: Docs validation fails without them.

Rewrite the hand-written parts in the version-bump pull request, from
docs/releases/<version>.md, which scripts/cut_release_notes.py makes from
docs/releases/next.md. Docs validation caps the hand-written part at 350 words
and What's new at five bullets of at most 40 words each
(scripts/validate_docs.py). Everything else belongs in the full notes.
-->

## Nojoin {{VERSION}}

Nojoin 4.0.0 is the biggest update in a while, with single sign-on, meeting sharing, calendar writes, cloud transcription and a lot more besides.

### Before you upgrade

- **Nothing in the stack runs as root.** Before starting 4.0.0, give `data/` and the `model_cache` volume to uid 10001 and `redis_data` to Redis' user, and apply the Compose change, as [Upgrading From Before 4.0.0](https://github.com/Valtora/Nojoin/blob/main/docs/DEPLOYMENT.md#upgrading-from-before-400) shows. Until then the api, the workers and Redis stop (#1113).
- **Each user accepts the terms of use once** before they can record or import (#1007).
- **The MCP connector asks for sign-in from the first request.** Mark the server for OAuth in Codex Desktop, or set `MCP_ANONYMOUS_DISCOVERY=true` (#1092).
- **`list_calendar_events` lists selected calendars only**, and **`mcp:write` now covers calendar writes** (#1094).

### What's new

- Sign in through your own OpenID Connect provider, such as Authentik or Keycloak, and share a meeting with other people on your installation to view or edit.
- Send transcription to OVHcloud AI Endpoints, Cloudflare Workers AI or any OpenAI-compatible speech-to-text service, for final transcripts and, if you choose, live captions.
- Assistants connected over MCP can create, change and cancel events in Proton Calendar, and anything that would email attendees waits for your approval in Nojoin.
- Import up to 20 audio files at once, as separate recordings or joined into one, and play back a meeting from another tab or device while it is still recording.
- Each meeting gets a one-line summary under its title, and Nojoin installs as an app from Chrome and Edge.

### Upgrade

Back up your instance, then update your checkout, pull the new images, stop the stack and start it again. Database migrations run on the first start.

```bash
git pull
docker compose pull
docker compose down
docker compose up -d
```

Every change, the migration, rollback steps and known issues are in the [full notes for {{VERSION}}](https://github.com/Valtora/Nojoin/blob/v{{VERSION}}/docs/releases/{{VERSION}}.md).

<details>
<summary>Container images</summary>

All images are cosign-signed and ship build-provenance and SBOM attestations; verification steps are in the [deployment guide](https://github.com/Valtora/Nojoin/blob/main/docs/DEPLOYMENT.md#verifying-an-image-before-deploying). Pin to a digest for reproducible deployments.

{{IMAGE_DIGESTS}}

</details>

<details>
<summary>Commits</summary>

{{CHANGELOG}}

</details>
