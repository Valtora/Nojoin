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

Nojoin 4.1.1 fixes speaker and retry problems found after 4.1.0, keeps the owner's AI errors from people a meeting is shared with to view, and tells you when processing fails after transcription.

### Before you upgrade

- Nothing to change. This release has no database migration, and 4.1.0's images run against the same database if you need to go back.

### What's new

- When identifying speakers fails, the meeting shows its final transcript, keeps your corrections and names, and says what failed on its Transcript tab, with Retry processing for the owner.
- Retrying a meeting recorded with Refine live words keeps background choices, hand merges and moved lines, and no longer leaves two speakers merged into each other.
- Lines and speakers in the background no longer teach any voiceprint, including when you give a line to a background speaker or split a person.
- People a meeting is shared with to view see a short line instead of the AI provider's or transcription service's errors, and only see the controls they can use.
- Failed processing, ready transcripts and meeting notes raise their notifications again, and an open page during a long recording puts far less load on the server.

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
