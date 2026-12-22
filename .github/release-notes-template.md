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

Nojoin 4.2.0 suggests glossary terms and tasks from your meetings, closes gaps in speaker separation on large meetings, and keeps an update in view until it is installed.

### Before you upgrade

- Let any recording finish first. One that runs across the upgrade carries on, with simpler live speaker labels.
- This release has two database migrations, which run on the first start. Going back to 4.1.2 needs a schema downgrade first, described in the full notes.

### What's new

- A **Glossary** tab on a processed meeting suggests projects, products, acronyms and likely mishearings for your own glossary, when you ask for them.
- A **Tasks** tab on every meeting replaces the side panel. On a processed meeting, **Suggest tasks** lists the action items it agreed, for you to add, edit or dismiss.
- On a server with a GPU, large meetings no longer lose the speaker for long stretches of clear speech. Reprocess an older meeting to apply it.
- An available update stays in the navigation for owners and administrators until the server has it, and a tab left open learns of a new release within about an hour.
- A Settings page left open in another tab no longer puts back older values when it saves.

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
