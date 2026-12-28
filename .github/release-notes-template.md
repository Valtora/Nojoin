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

Nojoin 4.4.1 fixes one fault in 4.4.0: on some servers the GPU never rested between meetings. No meeting was affected.

### Before you upgrade

- Let any recording finish first.
- If you come from 4.3.0 or earlier, read [what to do before 4.4.0](https://github.com/Valtora/Nojoin/releases/tag/v4.4.0) too. Coming from 4.4.0, there is nothing else to do and no migration.

### What's new

- With a GPU that has room for live and final transcription together, Nojoin no longer loads the speech model again every minute while nobody records.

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
