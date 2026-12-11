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

Nojoin 4.0.1 fixes a handful of problems found after 4.0.0. There is nothing to do before upgrading.

### What's fixed

- A Gemini request for notes, a title or a chat answer now gives up after 10 minutes when Gemini stops answering, rather than waiting for ever.
- Editing a line in a live transcript no longer lets the still-settling lines either side of it join into one.
- A first-visit tour no longer covers a dialog such as **Choose what to record**.
- The `api` and `frontend` containers exit 0 after `docker compose stop`, so a monitor no longer reports a clean stop as a failure.
- The workers no longer log TorchCodec's `bits_per_sample` warning.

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
