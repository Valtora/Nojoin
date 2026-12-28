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

Nojoin 4.4.0 makes long meetings and large libraries faster, keeps live text up to date, and uses less memory. It also fixes several ways to lose part of a recording.

### Before you upgrade

- Let any recording finish first.
- Two database migrations run on the first start. With more than a thousand meetings it can take a couple of minutes longer. If `docker compose up -d` calls the api unhealthy, wait until it is healthy and run it again.
- If you keep your own `nginx.conf`, copy the new `gzip` lines to have replies compressed.
- To use less CPU at rest, copy the new `healthcheck` blocks into your `docker-compose.yml`.
- If you added PgBouncer yourself, change its `ignore_startup_parameters` first, as the full notes show.

### What's new

- Long meetings open much faster, the page no longer freezes while loading, and correcting a line or using **Replace All** is about three times as fast.
- Live text appears about a second sooner, and keeps up while another meeting is processed on a GPU with room for both.
- Final processing takes about half the host memory for a long recording, and Whisper about half the GPU memory.
- A full disk, a damaged piece of audio or a recording left paused for a day no longer costs you the recording.
- **Model downloads** shows the speech models nothing uses, so an administrator can delete them.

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
