"""The recording API exposes the gist and whether it was written live.

The gist is part of the meeting, so whoever may read the meeting reads it,
a view-only sharee included. A rename protecting the title is covered by
test_recording_name_choice.py (#889).
"""

from __future__ import annotations

import pytest

from backend.models.recording import Recording
from backend.tests.sso_sharing_support import build_harness

GIST = "Alice Example walked the team through the release plan."


@pytest.fixture
async def harness():
    async for built in build_harness():
        yield built


@pytest.mark.anyio
async def test_gist_and_its_live_marker_reach_owner_and_view_only_sharee(
    harness,
) -> None:
    owner = await harness.add_user("alice")
    viewer = await harness.add_user("bob")
    recording = await harness.add_recording(owner, name="Release plan")
    async with harness.session_maker() as session:
        row = await session.get(Recording, recording.id)
        assert row is not None
        row.gist = GIST
        row.gist_live = True
        await session.commit()
    async with harness.client(owner) as client:
        shared = await client.put(
            f"/api/v1/recordings/{recording.public_id}/shares",
            json={"user_id": viewer.id, "level": "view"},
        )
        assert shared.status_code == 200, shared.text

    for caller in (owner, viewer):
        async with harness.client(caller) as client:
            detail = await client.get(f"/api/v1/recordings/{recording.public_id}")
            listing = await client.get("/api/v1/recordings/")
        assert detail.status_code == 200, detail.text
        assert listing.status_code == 200, listing.text
        (row,) = [r for r in listing.json() if r["id"] == recording.public_id]
        for body in (detail.json(), row):
            assert body["gist"] == GIST
            assert body["gist_live"] is True
            assert "title_user_edited" not in body


@pytest.mark.anyio
async def test_a_recording_without_a_gist_reads_as_none(harness) -> None:
    owner = await harness.add_user("alice")
    recording = await harness.add_recording(owner)
    async with harness.client(owner) as client:
        detail = await client.get(f"/api/v1/recordings/{recording.public_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["gist"] is None
    assert detail.json()["gist_live"] is False
