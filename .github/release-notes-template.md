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

Nojoin 4.1.2 gets Proton Calendar working again, lets you rename and merge people linked to older meetings, puts every meeting's AI notes in search, and keeps notes and transcripts safe through retries and restores.

### Before you upgrade

- Nothing to change. This release has no database migration, and 4.1.1's images run against the same database if you need to go back.
- A Proton account that shows **Reconnect required** after the upgrade needs **Connect** once more. One that shows an error syncs again by itself.

### What's new

- Proton Calendar connects and syncs again after Proton moved a request Nojoin relies on. If Proton changes something again, Nojoin says to check for an update instead of to try later.
- Renaming or merging people works for meetings made by older versions, and a rename also updates the AI notes of every meeting they are in.
- Renaming a speaker no longer changes the transcript or your own notes, and renames made while notes are being written reach those notes.
- Search and Meeting Chat across tagged meetings now find every meeting's AI notes as they are now. Existing meetings are added in the background.
- Retrying a failed meeting keeps its notes, and after a restore keeps its previous transcript until the new one is ready.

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
