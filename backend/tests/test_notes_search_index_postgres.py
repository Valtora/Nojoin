"""Search holds the current AI notes of every finished meeting (#1316).

Only Regenerate Notes used to index the notes it wrote. Notes written as a
meeting finished were never indexed, and an edit, a rename, a restore or a
reprocess left the index without them or with their old text.

Runs on PostgreSQL: the sweep hashes the stored notes in the database, and the
index and an edit meet on the transcript's row lock. The embedding service is a
fake, and every name here is made up.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from httpx import AsyncClient
from sqlalchemy import delete
from sqlmodel import Session, col, select

import backend.worker.tasks as tasks_module
from backend.api.v1.endpoints.transcripts import routes_chat
from backend.celery_app import celery_app
from backend.models.context_chunk import ContextChunk
from backend.models.document import Document, DocumentStatus
from backend.models.document_page import DocumentPage
from backend.models.recording import Recording, RecordingStatus
from backend.models.transcript import Transcript
from backend.processing.text_embedding_version import (
    TEXT_EMBEDDING_DIMENSIONS,
    TEXT_EMBEDDING_VERSION,
)
from backend.services.context_search import search_context_chunks
from backend.tests.test_people_rename_merge_postgres import (
    Database,
    Speaker,
    _meeting,
    _notes,
    _person,
    _rename,
)
from backend.tests.test_people_rename_merge_postgres import (
    anyio_backend as anyio_backend,
)
from backend.tests.test_people_rename_merge_postgres import client as client
from backend.tests.test_people_rename_merge_postgres import db as db
from backend.utils.generation_claim import NOTES_RUN
from backend.utils.generation_run import acquire_run
from backend.utils.meeting_intelligence import AutomaticMeetingIntelligenceResult
from backend.utils.notes_revision import notes_revision, stored_notes_revision
from backend.worker.tasks import followups, notes_index

pytestmark = pytest.mark.anyio

ALICE = "Alice Exampel"
USER_SECTION = "\n\n## User Notes\n- [User] My own words"
MARKER = "[[capture:7b0f2c1e-4a53-4d6f-9d0b-2f6f5f6a1c3d]]"
REDIS_DOWN = "redis unreachable"
VECTOR = [1.0] + [0.0] * (TEXT_EMBEDDING_DIMENSIONS - 1)
FAR = [0.0, 1.0] + [0.0] * (TEXT_EMBEDDING_DIMENSIONS - 2)


@pytest.fixture(autouse=True)
def claims(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The sweep's claims in memory; clearing them is their expiry.

    Holding ``REDIS_DOWN`` makes every claim fail open, as ``claim`` does when
    Redis cannot be reached.
    """
    held: set[str] = set()

    def claim(name: str, *, ttl_seconds: int) -> str | None:
        if REDIS_DOWN in held:
            return name
        if name in held:
            return None
        held.add(name)
        return name

    monkeypatch.setattr(notes_index, "claim", claim)
    monkeypatch.setattr(
        notes_index, "release_claim", lambda name, token: held.discard(name)
    )
    return held


@pytest.fixture(autouse=True)
def worker_session(monkeypatch: pytest.MonkeyPatch, db: Database) -> None:
    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(db.engine))


def _run(task: Any, *args: Any, **kwargs: Any) -> None:
    task._session = None
    try:
        task.run(*args, **kwargs)
    finally:
        if task._session is not None:
            task._session.close()
        task._session = None


def _sweep(**kwargs: Any) -> None:
    _run(tasks_module.index_outdated_notes_task, **kwargs)


def _set(db: Database, recording_id: int, **values: Any) -> None:
    with Session(db.engine) as session:
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == recording_id)
        ).one()
        transcript.sqlmodel_update(values)
        session.add(transcript)
        session.commit()


def _add_chunk(db: Database, recording_id: int, content: str, **fields: Any) -> None:
    values = {"embedding": VECTOR, "meta": {"source": "notes"}, **fields}
    with Session(db.engine) as session:
        session.add(ContextChunk(recording_id=recording_id, content=content, **values))
        session.commit()


def _indexed(db: Database, recording_id: int) -> list[str]:
    """The meeting's notes chunks, each stamped with the notes it came from."""
    with Session(db.engine) as session:
        chunks = session.exec(
            select(ContextChunk)
            .where(ContextChunk.recording_id == recording_id)
            .where(
                ContextChunk.embedding_version != notes_index.NOTHING_TO_INDEX_VERSION
            )
            .order_by(col(ContextChunk.id))
        ).all()
        stored = notes_revision(
            session.exec(
                select(Transcript.notes).where(Transcript.recording_id == recording_id)
            ).one()
        )
    for index, chunk in enumerate(chunks):
        assert chunk.meta == {
            "chunk_index": index,
            "source": "notes",
            "notes_revision": stored,
        }
        assert chunk.embedding_version == TEXT_EMBEDDING_VERSION
    return [chunk.content for chunk in chunks]


def _public_id(db: Database, recording_id: int) -> str:
    with Session(db.engine) as session:
        return str(session.get_one(Recording, recording_id).public_id)


# --- what puts notes in the index ---------------------------------------------


@pytest.mark.parametrize("automatic", [False, True], ids=["regenerated", "automatic"])
async def test_new_notes_are_indexed_as_they_are_written(
    db: Database, monkeypatch, stub_text_embedding, automatic: bool
) -> None:
    recording_id = _meeting(db, [Speaker("SPEAKER_00"), Speaker("SPEAKER_01")])
    body = "## Summary\n\nThe launch moved to spring."

    class FakeLLM:
        def generate_meeting_notes(self, *_: Any, **__: Any) -> str:
            return body

        def generate_meeting_intelligence(self, *_: Any, **__: Any) -> Any:
            return AutomaticMeetingIntelligenceResult(
                speaker_mapping={}, title="Launch", notes_markdown=body
            )

    monkeypatch.setattr(
        "backend.processing.llm_backends.factory.get_llm_backend",
        lambda *args, **kwargs: FakeLLM(),
    )
    settings = {"llm_provider": "anthropic", "anthropic_model": "claude-test"}
    monkeypatch.setattr(tasks_module.config_manager, "get_all", lambda: settings)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-valid")
    with Session(db.engine) as session:
        transcript = acquire_run(session, recording_id, NOTES_RUN)
        assert transcript is not None
        token = str(transcript.notes_run_id)
        session.commit()

    _run(
        tasks_module.generate_meeting_intelligence_task
        if automatic
        else tasks_module.generate_notes_task,
        recording_id,
        notes_run_id=token,
    )

    assert _indexed(db, recording_id) == [body]


async def test_a_finished_pass_queues_the_notes(monkeypatch) -> None:
    """Notes written inline on the GPU lane, or kept through a reprocess whose
    publication dropped their chunks, do not wait for the sweep."""
    queued: list[tuple[str, tuple[Any, ...]]] = []
    for name in (
        "index_notes_task",
        "index_transcript_task",
        "compute_delivery_analytics_task",
        "compute_overlap_analytics_task",
    ):
        monkeypatch.setattr(
            getattr(tasks_module, name),
            "delay",
            lambda *args, name=name: queued.append((name, args)),
        )
    monkeypatch.setattr(
        followups, "dispatch_meeting_analysis_if_opted_in", lambda recording_id: False
    )

    followups.dispatch_post_processing_followups(7)

    assert ("index_notes_task", (7,)) in queued


async def _edit(client: AsyncClient, db: Database, recording_id: int) -> None:
    response = await client.put(
        f"/api/v1/transcripts/{_public_id(db, recording_id)}/notes",
        json={"notes": "## Summary\n\nThe budget was cut."},
    )
    assert response.status_code == 200, response.text


async def _replace(client: AsyncClient, db: Database, recording_id: int) -> None:
    response = await client.post(
        f"/api/v1/transcripts/{_public_id(db, recording_id)}/replace",
        json={"find_text": "opened", "replace_text": "closed", "case_sensitive": True},
    )
    assert response.status_code == 200, response.text


async def _rename_alice(client: AsyncClient, db: Database, recording_id: int) -> None:
    assert (await _rename(client, 1, "Alice Example")).is_success


async def _lose_chunks(client: AsyncClient, db: Database, recording_id: int) -> None:
    """As a restore and a reprocess leave a meeting, and every one before this."""
    with Session(db.engine) as session:
        session.execute(delete(ContextChunk))
        session.commit()


async def _old_model(client: AsyncClient, db: Database, recording_id: int) -> None:
    with Session(db.engine) as session:
        for chunk in session.exec(select(ContextChunk)):
            chunk.embedding_version = TEXT_EMBEDDING_VERSION - 1
        session.commit()


@pytest.mark.usefixtures("stub_celery_dispatch")
@pytest.mark.parametrize(
    "change", [_edit, _replace, _rename_alice, _lose_chunks, _old_model]
)
async def test_the_sweep_follows_every_change(
    db: Database, client: AsyncClient, stub_text_embedding, change: Callable[..., Any]
) -> None:
    alice = _person(db, ALICE)
    assert alice == 1
    recording_id = _meeting(db, [Speaker("SPEAKER_00", alice), Speaker("SPEAKER_01")])
    _sweep()
    assert _indexed(db, recording_id)

    await change(client, db, recording_id)
    _sweep()

    generated = _notes(db, recording_id).split("\n\n## User Notes")[0]
    assert _indexed(db, recording_id) == [generated]
    embedded = len(stub_text_embedding.calls)
    _sweep()
    assert len(stub_text_embedding.calls) == embedded
    async with db.sessions() as session:
        for user, found in ((db.owner, [generated]), (db.other, [])):
            hits = await search_context_chunks(
                session, user=user, query_embedding=VECTOR, limit=5
            )
            assert [chunk.content for chunk, _ in hits] == found


async def test_chunks_from_before_the_revision_stamp_are_written_again_once(
    db: Database, stub_text_embedding
) -> None:
    recording_id = _meeting(db, [])
    _add_chunk(db, recording_id, "## Summary\n\nText of older notes.")

    _sweep()

    assert _indexed(db, recording_id) == [
        _notes(db, recording_id).split("\n\n## User Notes")[0]
    ]


async def test_cleared_notes_leave_the_index(db: Database, stub_text_embedding) -> None:
    recording_id = _meeting(db, [])
    for _ in range(2):  # cleared twice within the retry wait
        _set(db, recording_id, notes="## Summary\n\nSomething.")
        _sweep()
        assert _indexed(db, recording_id)
        _set(db, recording_id, notes=" ")
        _sweep()
        assert _indexed(db, recording_id) == []


async def test_meetings_in_the_bin_or_unfinished_wait(
    db: Database, stub_text_embedding
) -> None:
    binned, unfinished = _meeting(db, []), _meeting(db, [])
    with Session(db.engine) as session:
        session.get_one(Recording, binned).is_deleted = True
        session.get_one(Recording, unfinished).status = RecordingStatus.PROCESSING
        session.commit()

    _sweep()

    assert stub_text_embedding.calls == []


# --- the sweep converges ------------------------------------------------------


@pytest.mark.parametrize("redis", ["up", "down"])
@pytest.mark.parametrize("notes", [MARKER, USER_SECTION.strip(), "\n"])
async def test_notes_with_nothing_to_index_are_not_tried_again(
    db: Database, notes: str, redis: str, monkeypatch, request
) -> None:
    stub_text_embedding = request.getfixturevalue("stub_text_embedding")
    if redis == "down":
        request.getfixturevalue("claims").add(REDIS_DOWN)
    recording_id = _meeting(db, [])
    _add_chunk(db, recording_id, "What the notes said before.")
    _set(db, recording_id, notes=notes)
    tried: list[int] = []
    index_notes = notes_index.index_notes
    monkeypatch.setattr(
        notes_index,
        "index_notes",
        lambda session, id: tried.append(id) or index_notes(session, id),
    )

    _sweep()
    _sweep()

    assert _indexed(db, recording_id) == []
    assert tried == [recording_id]
    assert stub_text_embedding.calls == []
    async with db.sessions() as session:
        hits = await search_context_chunks(
            session, user=db.owner, query_embedding=VECTOR, limit=5
        )
    assert hits == []


async def test_notes_with_nothing_to_index_never_hold_up_older_ones(
    db: Database, stub_text_embedding, claims: set[str]
) -> None:
    """Redis is down, so no claim spaces anything out."""
    claims.add(REDIS_DOWN)
    older = _meeting(db, [])
    for _ in range(3):
        _set(db, _meeting(db, []), notes=MARKER)

    _sweep(batch_size=2)
    _sweep(batch_size=2)

    assert _indexed(db, older)


async def test_a_meeting_that_always_fails_does_not_hold_up_the_others(
    db: Database, stub_text_embedding, claims: set[str], monkeypatch
) -> None:
    fine, bad = _meeting(db, []), _meeting(db, [])
    _add_chunk(db, bad, "What search still finds.")
    _set(db, bad, notes="## Summary\n\nPoison.")
    embed = stub_text_embedding.embed
    asked: list[str] = []

    def refuse(texts: list[str]) -> list[list[float]]:
        asked.extend(text for text in texts if "Poison" in text)
        return [] if any("Poison" in text for text in texts) else embed(texts)

    monkeypatch.setattr(stub_text_embedding, "embed", refuse)

    for _ in range(3):
        _sweep(batch_size=1)

    assert len(asked) == 1
    assert _indexed(db, fine)
    with Session(db.engine) as session:
        # A failure leaves what was indexed before.
        kept = select(ContextChunk.content).where(ContextChunk.recording_id == bad)
        assert session.exec(kept).all() == ["What search still finds."]

    claims.clear()  # the wait is over
    _sweep()
    assert len(asked) == 2

    _set(db, bad, notes="## Summary\n\nSound again.")  # a change is tried at once
    _sweep()
    assert _indexed(db, bad) == ["## Summary\n\nSound again."]


async def test_a_sweep_takes_a_batch_at_a_time(
    db: Database, stub_text_embedding
) -> None:
    for _ in range(3):
        _meeting(db, [])

    remaining = []
    for _ in range(3):
        with Session(db.engine) as session:
            remaining.append(
                len(notes_index.outdated_notes_indexes(session, limit=100))
            )
        _sweep(batch_size=2)

    assert remaining == [3, 1, 0]


async def test_the_sweep_reads_its_list_a_page_at_a_time(
    db: Database, stub_text_embedding, claims: set[str], monkeypatch
) -> None:
    """Meetings waiting out a failed try fill the first page, not the sweep."""
    monkeypatch.setattr(notes_index, "SWEEP_PAGE", 2)
    oldest, *waiting = (_meeting(db, []) for _ in range(3))
    with Session(db.engine) as session:
        first = notes_index.outdated_notes_indexes(session, limit=2)
        assert [recording_id for recording_id, _, _ in first] == waiting[::-1]
        second = notes_index.outdated_notes_indexes(
            session, limit=2, after=first[-1][2]
        )
        assert [recording_id for recording_id, _, _ in second] == [oldest]
    claims.update(f"notes-index:{id}:{revision}" for id, revision, _ in first)

    _sweep(batch_size=1)

    assert _indexed(db, oldest)
    assert not any(_indexed(db, recording_id) for recording_id in waiting)


# --- writing one meeting ------------------------------------------------------


async def test_notes_edited_while_they_embed_are_indexed_as_edited(
    db: Database, stub_text_embedding, monkeypatch
) -> None:
    recording_id = _meeting(db, [])
    embed = stub_text_embedding.embed

    def edit_meanwhile(texts: list[str]) -> list[list[float]]:
        if not stub_text_embedding.calls:
            _set(db, recording_id, notes="## Summary\n\nThe newer text.")
        return embed(texts)

    monkeypatch.setattr(stub_text_embedding, "embed", edit_meanwhile)

    _run(tasks_module.index_notes_task, recording_id)

    assert _indexed(db, recording_id) == ["## Summary\n\nThe newer text."]


async def test_only_passages_that_changed_are_embedded(
    db: Database, stub_text_embedding
) -> None:
    recording_id = _meeting(db, [])
    long = "## Summary\n\n" + "".join(f"Point {n:04d} stands. " for n in range(150))
    _set(db, recording_id, notes=long + USER_SECTION)
    _run(tasks_module.index_notes_task, recording_id)
    first = _indexed(db, recording_id)
    assert len(first) > 2
    # Each passage overlaps the one before it, and none lies inside another.
    assert all(later not in earlier for earlier, later in zip(first, first[1:]))

    _set(db, recording_id, notes=long + "One more." + USER_SECTION + ", changed")
    _run(tasks_module.index_notes_task, recording_id)

    assert _indexed(db, recording_id)[:-1] == first[:-1]
    assert [len(call) for call in stub_text_embedding.calls] == [len(first), 1]


async def test_a_stop_while_notes_embed_is_raised(
    db: Database, stub_text_embedding, monkeypatch
) -> None:
    recording_id = _meeting(db, [])

    def stop(texts: list[str]) -> list[list[float]]:
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(stub_text_embedding, "embed", stop)

    with pytest.raises(SoftTimeLimitExceeded):
        _run(tasks_module.index_notes_task, recording_id)
    with pytest.raises(SoftTimeLimitExceeded):
        _sweep()


async def test_the_database_hashes_notes_as_the_application_does(db: Database) -> None:
    texts = [None, "", "Plain", "Žluťoučký kůň\r\n\t— 🎉", "a" * 5000]
    ids = [_meeting(db, []) for _ in texts]
    for recording_id, notes in zip(ids, texts):
        _set(db, recording_id, notes=notes)

    with Session(db.engine) as session:
        stored = session.execute(
            select(stored_notes_revision(Transcript.notes)).order_by(
                col(Transcript.recording_id)
            )
        ).scalars()

        assert list(stored) == [notes_revision(notes) for notes in texts]


# --- readers of the chunks ----------------------------------------------------


async def test_notes_do_not_crowd_the_transcript_out_of_chats_excerpts(
    db: Database, monkeypatch
) -> None:
    """A meeting too long to send whole is answered from its own lines' times."""
    recording_id = _meeting(db, [])
    for n in range(2 * routes_chat.CHAT_EXCERPT_CANDIDATES):
        _add_chunk(db, recording_id, f"Note {n}")
    meta = {"source": "transcript", "start": 1.0, "end": 2.0, "speakers": []}
    _add_chunk(db, recording_id, "Alice: yes", embedding=FAR, meta=meta)
    monkeypatch.setattr(routes_chat, "async_session_maker", db.sessions)

    excerpts = await routes_chat._transcript_excerpts(recording_id, VECTOR)

    assert excerpts.ranges == ((1.0, 2.0),)


async def test_the_notes_reach_the_index_as_one_meetings(
    db: Database, stub_text_embedding
) -> None:
    """Indexing one meeting leaves another's chunks and its own transcript's."""
    one, other = _meeting(db, []), _meeting(db, [])
    _add_chunk(db, one, "Alice: yes", meta={"source": "transcript"})
    _run(tasks_module.index_notes_task, other)
    _run(tasks_module.index_notes_task, one)
    _run(tasks_module.index_notes_task, one)

    with Session(db.engine) as session:
        chunks = session.exec(select(ContextChunk)).all()
    assert sorted((chunk.recording_id, chunk.meta["source"]) for chunk in chunks) == [
        (one, "notes"),
        (one, "transcript"),
        (other, "notes"),
    ]


# --- documents after a model change -------------------------------------------


def _document(db: Database, recording_id: int, *pages: str, **fields: Any) -> int:
    with Session(db.engine) as session:
        document = Document(
            recording_id=recording_id,
            title="Budget deck",
            file_path=f"/tmp/budget-{recording_id}-{len(pages)}-{len(fields)}.pdf",
            **{"status": DocumentStatus.READY, **fields},
        )
        session.add(document)
        session.flush()
        for number, content in enumerate(pages, start=1):
            session.add(
                DocumentPage(
                    document_id=document.id, page_number=number, content=content
                )
            )
        session.commit()
        return int(document.id or 0)


def _rebuild_queue(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    queued: list[tuple[str, Any]] = []
    monkeypatch.setattr(
        celery_app,
        "send_task",
        lambda name, args=None, **kwargs: queued.append((name.rsplit(".", 1)[1], args)),
    )
    return queued


async def test_documents_are_rebuilt_after_the_notes_were_indexed_first(
    db: Database, stub_text_embedding, monkeypatch
) -> None:
    """A model change empties the index, and the notes sweep is quicker (#1316)."""
    recording_id = _meeting(db, [])
    _document(db, recording_id, "Q3 budget: 40,000.")
    _sweep()
    assert _indexed(db, recording_id)
    queued = _rebuild_queue(monkeypatch)

    _run(tasks_module.rebuild_text_embeddings_task)

    assert queued == [("rebuild_recording_index_task", [recording_id])]
    _run(tasks_module.rebuild_recording_index_task, recording_id)
    with Session(db.engine) as session:
        held = session.exec(
            select(ContextChunk.content).where(
                col(ContextChunk.document_id).is_not(None)
            )
        ).all()
    assert held == ["Q3 budget: 40,000."]
    queued.clear()
    _run(tasks_module.rebuild_text_embeddings_task)
    assert queued == []


async def test_documents_with_nothing_to_embed_are_not_rebuilt(
    db: Database, monkeypatch
) -> None:
    recording_id = _meeting(db, [])
    _document(db, recording_id, " ", "")
    _document(db, recording_id, "Unread text.", status=DocumentStatus.ERROR)
    _document(db, recording_id, status=DocumentStatus.PENDING)
    queued = _rebuild_queue(monkeypatch)

    _run(tasks_module.rebuild_text_embeddings_task)

    assert queued == []
