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

Nojoin 4.1.0 tells speakers apart better, lets you move background voices out of a meeting, and puts your screen captures in the notes.

### Before you upgrade

- New images on your notes, such as screen captures, now go to your AI provider unless you turn **Use in notes** off. One added while you record waits until you stop, so you can turn it off first. One added later is sent at once. Images you already have keep their setting.
- The Canary engine is removed. An installation set to Canary moves to Parakeet by itself, and the [full notes](https://github.com/Valtora/Nojoin/blob/v{{VERSION}}/docs/releases/{{VERSION}}.md#upgrade) give the command that frees up to 4 GB.
- **Faster speaker separation** is removed. Where it was on, speaker separation on a server without a GPU can take up to about half as long again on long recordings.
- The `live_speaker_labels_keep_nemotron` setting is removed. Meetings with more than eight voices get the default live labels.

### What's new

- Meeting notes show your screen captures beside the text about them and can use the text, tables and charts in them. PDF and Word exports include them.
- Move speakers or single lines, such as a television, to the background, and they leave the transcript, notes, search and exports until you restore them.
- Speech the speaker model missed now usually gets a speaker, and words spoken over each other go to the right person more often. Reprocess a meeting to apply it.
- Live transcription catches up between the steps of another recording's processing, and keeps what was said while it was behind.
- Backups restore more faithfully, and a restored meeting takes edits without being reprocessed first.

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
