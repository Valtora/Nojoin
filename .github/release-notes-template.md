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

A security release also has a section headed exactly `### Security update`, on
a line of its own above Before you upgrade. The app reads that heading and
warns the owners and admins of every older server. Word it neutrally, with no
detail of the problem, and take it out again for the next release
(docs/DEVELOPMENT.md, "Release Notes").
-->

## Nojoin {{VERSION}}

Nojoin 4.3.0 tightens security across accounts, uploads, connected apps and the Docker setup, and keeps your notes safe while a meeting is processed.

### Security update

- This release fixes security problems. Update as soon as you can.

### Before you upgrade

- Let any recording finish first.
- Do not clear or change `DATA_ENCRYPTION_KEY` in your `.env`. If it is empty, check that `data/.data_encryption_key` is not, as the full notes show.
- To give the database its own network, edit your `docker-compose.yml` as [Upgrading From Before 4.3.0](https://github.com/Valtora/Nojoin/blob/main/docs/DEPLOYMENT.md#upgrading-from-before-430) shows. Everything works without it.
- Behind a proxy or tunnel, list it in `NOJOIN_TRUSTED_PROXIES`, or remote users can share one rate limit.
- API clients: settings, people, recordings and documents return fewer fields, and chat no longer saves notes by itself.
- An assistant's answer to an invitation waits for your approval if it carries a note.
- Two database migrations run on the first start. Rolling back needs a schema downgrade first.

### What's new

- Meeting Chat shows the changes it proposes to your notes, and saves them only when you choose **Accept**.
- Notes you edit while a meeting is processed are kept and saved afterwards, and you choose if someone else changed them too.
- Disconnecting an app ends its access at once, and signing out clears your notifications and Nojoin's cached files from the browser.
- A document that is too large to read in full keeps the pages read so far, with a warning.
- Cloudflare's request log is now off for the telemetry service. It had held IP addresses for up to seven days, although the documentation said otherwise.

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
