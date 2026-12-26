"""What a shared meeting leaves behind when it goes, or when someone's access
to it ends (issue #1093).

- A meeting deleted for good closes the open ask to bring it back.
- An ask is withdrawn once the person who made it can no longer open the
  meeting: their share removed, the share left, their group dropped at a
  sign-in, or their account deleted.
- A task keeps the name its meeting had when its user's access ended, and
  later renames no longer reach them. The owner and current sharees see the
  live name.
"""

from __future__ import annotations

import pytest
from sqlmodel import select

from backend.core.oidc_config import OIDCSettings
from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_restore_request import RecordingRestoreRequest
from backend.models.recording_share import RecordingShare
from backend.services.oidc_accounts import resolve_user
from backend.services.oidc_service import VerifiedIdentity
from backend.tests.sso_sharing_support import build_harness

DELETED_NOTE = "The meeting was deleted, so this ask is closed."


def _withdrawn_note(who: str) -> str:
    return f"{who} can no longer open the meeting, so this ask is withdrawn."


@pytest.fixture
async def harness():
    async for built in build_harness():
        yield built


@pytest.fixture
async def shared(harness):
    owner = await harness.add_user("owner")
    editor = await harness.add_user("editor")
    viewer = await harness.add_user("viewer")
    recording = await harness.add_recording(owner, name="Budget review")
    async with harness.session_maker() as session:
        session.add(
            RecordingShare(recording_id=recording.id, user_id=editor.id, level="edit")
        )
        session.add(
            RecordingShare(recording_id=recording.id, user_id=viewer.id, level="view")
        )
        await session.commit()
    return owner, editor, viewer, recording


def _base(recording) -> str:
    return f"/api/v1/recordings/{recording.public_id}"


async def _ask(harness, user, recording) -> dict:
    async with harness.client(user) as client:
        response = await client.post(f"{_base(recording)}/shares/me/restore-request")
    assert response.status_code == 200, response.text
    return response.json()


async def _task(harness, user, task_id: int) -> dict:
    async with harness.client(user) as client:
        response = await client.get("/api/v1/tasks/", params={"status": "all"})
    assert response.status_code == 200, response.text
    [task] = [task for task in response.json() if task["id"] == task_id]
    return task


async def _open_task_ids(harness, user) -> set[int]:
    async with harness.client(user) as client:
        response = await client.get("/api/v1/tasks/", params={"status": "open"})
    return {task["id"] for task in response.json()}


async def _asks(harness) -> list[RecordingRestoreRequest]:
    async with harness.session_maker() as session:
        return list(
            (await session.execute(select(RecordingRestoreRequest))).scalars().all()
        )


async def _rename(harness, owner, recording, name: str) -> None:
    async with harness.client(owner) as client:
        response = await client.patch(_base(recording), json={"name": name})
    assert response.status_code == 200, response.text


async def _share_id(harness, owner, recording, *, user=None, group=None) -> int:
    async with harness.client(owner) as client:
        shares = (await client.get(f"{_base(recording)}/shares")).json()
    for share in shares:
        if user is not None and share["user"] and share["user"]["id"] == user.id:
            return share["id"]
        if group is not None and share["group"] == group:
            return share["id"]
    raise AssertionError("no such share")


async def _remove_share(harness, owner, recording, share_id: int) -> None:
    async with harness.client(owner) as client:
        response = await client.delete(f"{_base(recording)}/shares/{share_id}")
    assert response.status_code == 200, response.text


async def _linked_task(harness, user, recording, title: str) -> int:
    async with harness.client(user) as client:
        response = await client.post(
            "/api/v1/tasks/",
            json={"title": title, "recording_ids": [recording.public_id]},
        )
    assert response.status_code == 200, response.text
    return response.json()["id"]


# Point 1: a meeting deleted for good closes the ask to bring it back.


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["permanent", "batch", "delete", "discard"])
async def test_deleting_a_meeting_for_good_closes_the_ask_to_bring_it_back(
    harness, shared, how: str
) -> None:
    owner, editor, _, recording = shared
    if how == "discard":
        # Discard deletes a meeting that never finished processing.
        async with harness.session_maker() as session:
            stored = await session.get(Recording, recording.id)
            stored.status = RecordingStatus.QUEUED
            stored.first_processed_at = None
            await session.commit()
    shelve = "archive" if how == "delete" else "soft-delete"
    async with harness.client(owner) as client:
        assert (await client.post(f"{_base(recording)}/{shelve}")).status_code == 200
    ask = await _ask(harness, editor, recording)

    async with harness.client(owner) as client:
        if how == "permanent":
            gone = await client.delete(f"{_base(recording)}/permanent")
        elif how == "discard":
            gone = await client.post(f"{_base(recording)}/discard")
        elif how == "batch":
            gone = await client.post(
                "/api/v1/recordings/batch/permanent",
                json={"recording_ids": [recording.public_id]},
            )
        else:
            gone = await client.delete(_base(recording))
    assert gone.status_code == 200, gone.text

    task = await _task(harness, owner, ask["task_id"])
    assert task["completed_at"] is not None
    assert task["linked_recordings"] == []
    assert task["body"].endswith(DELETED_NOTE)
    assert ask["task_id"] not in await _open_task_ids(harness, owner)
    assert await _asks(harness) == []


@pytest.mark.anyio
async def test_an_ask_the_owner_already_completed_keeps_its_body(
    harness, shared
) -> None:
    owner, editor, _, recording = shared
    async with harness.client(owner) as client:
        await client.post(f"{_base(recording)}/soft-delete")
    ask = await _ask(harness, editor, recording)
    async with harness.client(owner) as client:
        done = await client.patch(
            f"/api/v1/tasks/{ask['task_id']}", json={"completed": True}
        )
        before = done.json()
        await client.delete(f"{_base(recording)}/permanent")

    task = await _task(harness, owner, ask["task_id"])
    assert task["body"] == before["body"]
    assert task["completed_at"] == before["completed_at"]


# Point 2: an ask is withdrawn with its asker's access.


@pytest.mark.anyio
async def test_removing_a_share_withdraws_that_persons_ask(harness, shared) -> None:
    owner, editor, viewer, recording = shared
    async with harness.client(owner) as client:
        await client.post(f"{_base(recording)}/archive")
    ask = await _ask(harness, editor, recording)

    share_id = await _share_id(harness, owner, recording, user=editor)
    await _remove_share(harness, owner, recording, share_id)

    task = await _task(harness, owner, ask["task_id"])
    assert task["completed_at"] is not None
    assert task["body"].endswith(_withdrawn_note("editor"))
    assert await _asks(harness) == []

    # Anyone still sharing the meeting can ask again.
    again = await _ask(harness, viewer, recording)
    assert again["already_asked"] is False
    assert again["task_id"] != ask["task_id"]


@pytest.mark.anyio
async def test_leaving_a_meeting_withdraws_your_ask(harness, shared) -> None:
    owner, _, viewer, recording = shared
    async with harness.client(owner) as client:
        await client.post(f"{_base(recording)}/soft-delete")
    ask = await _ask(harness, viewer, recording)

    async with harness.client(viewer) as client:
        left = await client.delete(f"{_base(recording)}/shares/me")
    assert left.status_code == 204, left.text

    task = await _task(harness, owner, ask["task_id"])
    assert task["completed_at"] is not None
    assert task["body"].endswith(_withdrawn_note("viewer"))
    assert await _asks(harness) == []


@pytest.mark.anyio
async def test_removing_a_group_share_withdraws_a_members_ask(harness) -> None:
    owner = await harness.add_user("owner")
    member = await harness.add_user(
        "member", groups=["research"], display_name="Alice Example"
    )
    recording = await harness.add_recording(owner)
    async with harness.session_maker() as session:
        session.add(
            RecordingShare(
                recording_id=recording.id, group_name="research", level="view"
            )
        )
        await session.commit()
    async with harness.client(owner) as client:
        await client.post(f"{_base(recording)}/archive")
    ask = await _ask(harness, member, recording)

    share_id = await _share_id(harness, owner, recording, group="research")
    await _remove_share(harness, owner, recording, share_id)

    task = await _task(harness, owner, ask["task_id"])
    assert task["completed_at"] is not None
    assert task["body"].endswith(_withdrawn_note("Alice Example"))


@pytest.mark.anyio
async def test_an_ask_stands_while_its_asker_can_still_open_the_meeting(
    harness,
) -> None:
    owner = await harness.add_user("owner")
    member = await harness.add_user("member", groups=["research"])
    recording = await harness.add_recording(owner)
    async with harness.session_maker() as session:
        session.add(
            RecordingShare(recording_id=recording.id, user_id=member.id, level="edit")
        )
        session.add(
            RecordingShare(
                recording_id=recording.id, group_name="research", level="view"
            )
        )
        await session.commit()
    async with harness.client(owner) as client:
        await client.post(f"{_base(recording)}/archive")
    ask = await _ask(harness, member, recording)

    share_id = await _share_id(harness, owner, recording, user=member)
    await _remove_share(harness, owner, recording, share_id)

    task = await _task(harness, owner, ask["task_id"])
    assert task["completed_at"] is None
    assert len(await _asks(harness)) == 1


async def _delete_account(harness, user) -> None:
    admin = await harness.add_user(f"admin-for-{user.username}", role="admin")
    async with harness.client(admin) as client:
        response = await client.delete(f"/api/v1/users/{user.id}")
    assert response.status_code == 200, response.text


@pytest.mark.anyio
async def test_deleting_the_askers_account_withdraws_their_ask(harness, shared) -> None:
    owner, editor, viewer, recording = shared
    async with harness.client(owner) as client:
        await client.post(f"{_base(recording)}/archive")
    ask = await _ask(harness, editor, recording)

    await _delete_account(harness, editor)

    task = await _task(harness, owner, ask["task_id"])
    assert task["completed_at"] is not None
    assert task["body"].endswith(_withdrawn_note("editor"))
    assert await _asks(harness) == []

    # Anyone still sharing the meeting can ask again.
    again = await _ask(harness, viewer, recording)
    assert again["already_asked"] is False
    assert again["task_id"] != ask["task_id"]


@pytest.mark.anyio
async def test_deleting_another_account_leaves_the_ask_standing(
    harness, shared
) -> None:
    owner, editor, viewer, recording = shared
    async with harness.client(owner) as client:
        await client.post(f"{_base(recording)}/soft-delete")
    ask = await _ask(harness, editor, recording)

    await _delete_account(harness, viewer)

    task = await _task(harness, owner, ask["task_id"])
    assert task["completed_at"] is None
    [row] = await _asks(harness)
    assert row.requested_by_id == editor.id


# Point 3: a former sharee's task keeps the name from when their access ended.


@pytest.mark.anyio
async def test_a_former_sharee_keeps_the_name_from_when_their_access_ended(
    harness, shared
) -> None:
    owner, editor, viewer, recording = shared
    viewer_task = await _linked_task(harness, viewer, recording, "Send the figures")
    editor_task = await _linked_task(harness, editor, recording, "Check the totals")
    owner_task = await _linked_task(harness, owner, recording, "Book the room")
    await _rename(harness, owner, recording, "Budget review, draft")

    share_id = await _share_id(harness, owner, recording, user=viewer)
    await _remove_share(harness, owner, recording, share_id)
    await _rename(harness, owner, recording, "Budget review, final")
    async with harness.client(owner) as client:
        await client.post(f"{_base(recording)}/archive")

    [former] = (await _task(harness, viewer, viewer_task))["linked_recordings"]
    assert former["id"] == recording.public_id
    assert former["name"] == "Budget review, draft"
    assert former["can_open"] is False
    # What the owner does with the meeting since is theirs too.
    assert former["is_archived"] is False and former["is_deleted"] is False
    assert former["status"] is None and former["duration_seconds"] is None
    for user, task_id in ((editor, editor_task), (owner, owner_task)):
        [live] = (await _task(harness, user, task_id))["linked_recordings"]
        assert live["name"] == "Budget review, final"
        assert live["can_open"] is True
        assert live["is_archived"] is True
        assert live["status"] == "PROCESSED" and live["duration_seconds"] == 60.0


@pytest.mark.anyio
async def test_a_former_sharee_can_still_edit_a_task_that_links_the_meeting(
    harness, shared
) -> None:
    owner, _, viewer, recording = shared
    task_id = await _linked_task(harness, viewer, recording, "Send the figures")
    share_id = await _share_id(harness, owner, recording, user=viewer)
    await _remove_share(harness, owner, recording, share_id)

    async with harness.client(viewer) as client:
        edited = await client.patch(
            f"/api/v1/tasks/{task_id}",
            json={
                "title": "Send the figures on Friday",
                "recording_ids": [recording.public_id],
            },
        )
        # A meeting they can no longer open cannot be linked afresh.
        refused = await client.post(
            "/api/v1/tasks/",
            json={"title": "Another", "recording_ids": [recording.public_id]},
        )
        unlinked = await client.patch(
            f"/api/v1/tasks/{task_id}", json={"recording_ids": []}
        )
    assert edited.status_code == 200, edited.text
    assert [link["name"] for link in edited.json()["linked_recordings"]] == [
        "Budget review"
    ]
    assert refused.status_code == 404
    assert unlinked.status_code == 200 and unlinked.json()["linked_recordings"] == []


@pytest.mark.anyio
async def test_shared_again_the_live_name_comes_back(harness, shared) -> None:
    owner, _, viewer, recording = shared
    task_id = await _linked_task(harness, viewer, recording, "Send the figures")
    share_id = await _share_id(harness, owner, recording, user=viewer)
    await _remove_share(harness, owner, recording, share_id)
    await _rename(harness, owner, recording, "Budget review, final")
    async with harness.client(owner) as client:
        await client.put(
            f"{_base(recording)}/shares", json={"user_id": viewer.id, "level": "view"}
        )

    [link] = (await _task(harness, viewer, task_id))["linked_recordings"]
    assert link["name"] == "Budget review, final"
    assert link["can_open"] is True


@pytest.mark.anyio
async def test_leaving_keeps_the_name_the_meeting_had_then(harness, shared) -> None:
    owner, _, viewer, recording = shared
    task_id = await _linked_task(harness, viewer, recording, "Send the figures")
    await _rename(harness, owner, recording, "Budget review, draft")
    async with harness.client(viewer) as client:
        assert (await client.delete(f"{_base(recording)}/shares/me")).status_code == 204
    await _rename(harness, owner, recording, "Budget review, final")

    [link] = (await _task(harness, viewer, task_id))["linked_recordings"]
    assert link["name"] == "Budget review, draft"
    assert link["can_open"] is False


def _sso_settings() -> OIDCSettings:
    return OIDCSettings(
        issuer="https://idp.test/",
        client_id="nojoin-client",
        client_secret="client-secret-value",
        display_name="Single sign-on",
        scopes=("openid",),
        username_claim="preferred_username",
        groups_claim="groups",
        allowed_groups=frozenset(),
        admin_groups=frozenset(),
        auto_create=False,
    )


async def _sign_in(harness, username: str, groups: tuple[str, ...]) -> None:
    identity = VerifiedIdentity(
        issuer="https://idp.test/",
        subject=f"sub-{username}",
        username=username,
        email=None,
        display_name=None,
        groups=groups,
    )
    async with harness.session_maker() as session:
        await resolve_user(
            session, _sso_settings(), identity, mode="login", link_user_id=None
        )


@pytest.mark.anyio
async def test_a_sign_in_that_drops_a_group_ends_access_the_same_way(
    harness,
) -> None:
    owner = await harness.add_user("owner")
    member = await harness.add_user("member", groups=["research", "staff"])
    recording = await harness.add_recording(owner)
    async with harness.session_maker() as session:
        session.add(
            RecordingShare(
                recording_id=recording.id, group_name="research", level="view"
            )
        )
        await session.commit()
    task_id = await _linked_task(harness, member, recording, "Send the figures")
    await _rename(harness, owner, recording, "Research sync, draft")
    async with harness.client(owner) as client:
        await client.post(f"{_base(recording)}/archive")
    ask = await _ask(harness, member, recording)

    # Still in the group: nothing changes.
    await _sign_in(harness, "member", ("research", "staff"))
    assert (await _task(harness, owner, ask["task_id"]))["completed_at"] is None

    await _sign_in(harness, "member", ("staff",))
    await _rename(harness, owner, recording, "Research sync, final")

    [link] = (await _task(harness, member, task_id))["linked_recordings"]
    assert link["name"] == "Research sync, draft"
    assert link["can_open"] is False
    owner_task = await _task(harness, owner, ask["task_id"])
    assert owner_task["completed_at"] is not None
    assert owner_task["body"].endswith(_withdrawn_note("member"))
