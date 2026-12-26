"""Celery stopping a task must get out of the tasks that call a language model or
the text embedding model, and is not recorded as a failure (#1288, #1308).

#1298 let the text embedding model raise a time limit or a termination, and
#1308 the AI providers (test_llm_task_interruption.py). The tasks that call
them caught every exception there and carried on, or recorded the stop as a
failed run. These tests raise one inside
each of those handlers and check that it reaches Celery and leaves what a lost
worker would leave, beside a test that any other error there is handled as
before.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import logging
import signal
import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from billiard.exceptions import Terminated
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import create_engine, text
from sqlmodel import Session

import backend.utils.llm_config as llm_config_module
import backend.worker.tasks as tasks_module
import backend.worker.tasks.documents as documents_task
import backend.worker.tasks.intelligence as intelligence
from backend.models.document import Document, DocumentParseMode, DocumentStatus
from backend.models.recording import Recording
from backend.models.transcript import Transcript
from backend.processing import text_embedding
from backend.processing.documents.types import PageSource
from backend.processing.documents.vision import PageTranscription
from backend.services import meeting_captures
from backend.services.timeline_note_service import RecordingTimelineNotes
from backend.tests import test_meeting_analysis_task as analysis_tests
from backend.tests import test_meeting_chat_task as chat_tests
from backend.tests.sqlite_schemas import DOCUMENT_PAGES_SCHEMA, DOCUMENTS_SCHEMA
from backend.tests.test_automatic_meeting_intelligence_worker import (
    _create_worker_ai_database,
    _sample_llm_config,
)
from backend.tests.test_generate_notes_task import (
    _create_notes_task_database,
    _run_generate_notes_task,
)
from backend.tests.test_infer_speakers_task import (
    _create_infer_speakers_task_database,
    _run_infer_speakers_task,
)
from backend.tests.test_live_title_task import live_brief as live_brief
from backend.tests.test_meeting_edge_toggle import (
    _live_edge_session,
    _run_live_edge_refresh,
)
from backend.tests.test_reprocess import CONTEXT_CHUNKS_SCHEMA
from backend.utils import long_meeting_captures, notes_templates
from backend.utils.canonical_pipeline import core as canonical_core
from backend.utils.capture_placement import MeetingCapture
from backend.utils.generation_claim import NOTES_RUN
from backend.utils.generation_run import acquire_run
from backend.utils.speaker_name_suggestions import (
    SpeakerInferenceResult,
    SpeakerInferenceSuggestion,
    SpeakerSuggestionEvidenceSpan,
)
from backend.utils.vision import VisionImage
from backend.worker.tasks import capture_reading, cli_login, live_title

STOPS = pytest.mark.parametrize("stop", [SoftTimeLimitExceeded, Terminated])

AI_SETTINGS = {"llm_provider": "anthropic", "anthropic_model": "claude-test"}


def _raising(error: Exception):
    def fail(*args, **kwargs):
        raise error

    return fail


def _rows(engine, query: str) -> list:
    """Read with an engine of its own, as another process would."""
    check = create_engine(str(engine.url), future=True)
    try:
        with Session(check) as session:
            return list(session.exec(text(query)).all())
    finally:
        check.dispose()


class _Embedder:
    """Stands in for the text embedding service: every call raises ``error``."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def embed(self, texts):
        raise self._error


def _embedding_raises(monkeypatch, error: Exception) -> None:
    monkeypatch.setattr(
        text_embedding, "get_text_embedding_service", lambda: _Embedder(error)
    )


# --- Notes: the model call and the indexing after it ------------------------------


def _written(*args, **kwargs) -> str:
    return "## Summary\nShip on Friday."


def _notes_database(tmp_path, monkeypatch):
    """A meeting whose notes model answers with ``_written``."""
    monkeypatch.setattr(tasks_module.config_manager, "get_all", lambda: {})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-valid")
    engine = _create_notes_task_database(tmp_path, owner_settings=AI_SETTINGS)
    model = SimpleNamespace(generate_meeting_notes=_written)
    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(
        "backend.processing.llm_backends.factory.get_llm_backend",
        lambda *args, **kwargs: model,
    )
    return engine


def _notes(engine) -> tuple:
    (row,) = _rows(
        engine,
        "SELECT notes, notes_status, notes_run_id IS NOT NULL, error_message "
        "FROM transcripts WHERE id = 1",
    )
    return tuple(row)


@STOPS
def test_a_stop_while_notes_wait_for_files_leaves_the_run_to_expire(
    tmp_path, monkeypatch, stop
):
    """Not marked failed: the claim stays until it expires, as a lost run's does.

    The wait for files still being read can last minutes, so a time limit may
    well fall in it.
    """
    engine = _notes_database(tmp_path, monkeypatch)
    monkeypatch.setattr(intelligence, "wait_for_captures", _raising(stop()))

    with pytest.raises(stop):
        _run_generate_notes_task(engine)

    assert _notes(engine) == ("Existing notes", "generating", True, None)


def test_a_failed_notes_run_is_recorded_on_the_notes(tmp_path, monkeypatch):
    engine = _notes_database(tmp_path, monkeypatch)
    error = RuntimeError("files unreadable")
    monkeypatch.setattr(intelligence, "wait_for_captures", _raising(error))

    _run_generate_notes_task(engine)

    assert _notes(engine) == ("Existing notes", "error", False, "files unreadable")


@STOPS
def test_a_stop_while_notes_are_indexed_ends_the_task(tmp_path, monkeypatch, stop):
    engine = _notes_database(tmp_path, monkeypatch)
    _embedding_raises(monkeypatch, stop())

    with pytest.raises(stop):
        _run_generate_notes_task(engine)

    notes, status, claimed, error = _notes(engine)
    assert notes.startswith(_written())
    assert (status, claimed, error) == ("completed", False, None)
    assert _rows(engine, "SELECT id FROM context_chunks") == []


def test_notes_that_cannot_be_indexed_are_kept(tmp_path, monkeypatch, caplog):
    engine = _notes_database(tmp_path, monkeypatch)
    _embedding_raises(monkeypatch, RuntimeError("no model"))

    _run_generate_notes_task(engine)

    assert _notes(engine)[1:] == ("completed", False, None)
    assert "Failed to index the AI notes of 1: no model" in caplog.text


# --- Meeting intelligence on the IO lane -------------------------------------------


def _intelligence_on_the_io_lane(tmp_path, monkeypatch, error: Exception, *, at: str):
    """The IO lane's task, with ``error`` raised ``at`` reading the meeting's own
    notes ("notes") or asking the model ("model").

    Returns the engine and a call that runs the task once.
    """
    monkeypatch.setattr(tasks_module.config_manager, "get_all", lambda: {})
    engine = _create_notes_task_database(tmp_path, owner_settings=AI_SETTINGS)
    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    if at == "notes":
        monkeypatch.setattr(
            intelligence, "load_recording_timeline_notes", _raising(error)
        )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-valid")
    model = SimpleNamespace(generate_meeting_intelligence=_raising(error))
    monkeypatch.setattr(tasks_module, "_llm_backend_from_config", lambda config: model)
    with Session(engine) as session:
        token = str(acquire_run(session, 1, NOTES_RUN).notes_run_id)
        session.commit()

    def run() -> None:
        task = tasks_module.generate_meeting_intelligence_task
        task._session = None
        try:
            task.run(1, token)
        finally:
            if task._session is not None:
                task._session.close()
            task._session = None

    return engine, run


@STOPS
@pytest.mark.parametrize("at", ["notes", "model"])
def test_a_stop_in_meeting_intelligence_leaves_the_run_to_expire(
    tmp_path, monkeypatch, at, stop
):
    engine, run = _intelligence_on_the_io_lane(tmp_path, monkeypatch, stop(), at=at)

    with pytest.raises(stop):
        run()

    assert _notes(engine) == ("Existing notes", "generating", True, None)


def test_failed_meeting_intelligence_is_recorded_on_the_notes(tmp_path, monkeypatch):
    engine, run = _intelligence_on_the_io_lane(
        tmp_path, monkeypatch, RuntimeError("notes unreadable"), at="notes"
    )

    run()

    assert _notes(engine) == ("Existing notes", "error", False, "notes unreadable")


@STOPS
def test_a_stop_in_the_pipelines_own_notes_stage_reaches_the_pipeline(
    tmp_path, monkeypatch, stop
):
    """Ollama's notes are written inside the pipeline, which owns the recording
    and ends it. Any other failure there is recorded as a notes error, which
    test_automatic_meeting_intelligence_worker.py covers."""
    engine = _create_worker_ai_database(tmp_path)
    model = SimpleNamespace(generate_meeting_intelligence=_raising(stop()))
    monkeypatch.setattr(tasks_module, "_llm_backend_from_config", lambda config: model)

    with Session(engine) as session:
        recording = session.get(Recording, 1)
        with pytest.raises(stop):
            tasks_module._run_automatic_meeting_intelligence_stage(
                session=session,
                task=None,
                recording=recording,
                transcript=session.get(Transcript, 1),
                speakers=[],
                transcript_text="[00:00:00 - 00:00:04] SPEAKER_00: Opening update.",
                unresolved_speakers=(),
                llm_config=_sample_llm_config(),
                prefer_short_titles=True,
                device_suffix="",
                timeline_notes=RecordingTimelineNotes(),
            )

    assert _notes(engine) == (None, "generating", True, None)
    assert _recording_state(engine) == ("PROCESSING", "Generating meeting notes...")


# --- Files and captures around a notes run ----------------------------------------


class _WaitingFile:
    """A session holding one file that waits for the recording to stop. It
    raises ``error`` at its ``fails_at``-th commit."""

    def __init__(self, error: Exception, fails_at: int) -> None:
        self.document = SimpleNamespace(id=1, parse_stage=None)
        self.rolled_back = 0
        self._error = error
        self._commits_left = fails_at

    def exec(self, statement):
        # The first read is of files with their note's author.
        rows = (
            [(self.document, 7)]
            if self.document.parse_stage is None
            else [self.document]
        )
        return SimpleNamespace(all=lambda: rows)

    def add(self, row) -> None:
        pass

    def commit(self) -> None:
        self._commits_left -= 1
        if self._commits_left == 0:
            raise self._error

    def rollback(self) -> None:
        self.rolled_back += 1


@STOPS
def test_a_stop_while_waiting_files_are_claimed_is_raised(stub_celery_dispatch, stop):
    session = _WaitingFile(stop(), fails_at=1)

    with pytest.raises(stop):
        capture_reading.queue_waiting_captures(session, 10)

    assert session.rolled_back == 1
    assert stub_celery_dispatch == []


@STOPS
def test_a_stop_while_waiting_files_are_sent_puts_them_back(monkeypatch, stop):
    """Claimed but never sent, they would be read by nobody."""
    monkeypatch.setattr(capture_reading.celery_app, "send_task", _raising(stop()))
    session = _WaitingFile(RuntimeError("unused"), fails_at=0)

    with pytest.raises(stop):
        capture_reading.queue_waiting_captures(session, 10)

    assert session.document.parse_stage is None


@STOPS
def test_a_stop_while_unsent_files_are_put_back_is_raised(monkeypatch, stop):
    monkeypatch.setattr(
        capture_reading.celery_app, "send_task", _raising(ConnectionError("no broker"))
    )
    session = _WaitingFile(stop(), fails_at=2)

    with pytest.raises(stop):
        capture_reading.queue_waiting_captures(session, 10)

    assert session.rolled_back == 1


@STOPS
@pytest.mark.parametrize("read", ["load_attached_documents", "load_meeting_captures"])
def test_a_stop_while_the_notes_prompt_is_built_is_raised(monkeypatch, read, stop):
    """Taken for a file that could not be read, it would let the model be asked."""
    for module, name in (
        (notes_templates, "load_attached_documents"),
        (meeting_captures, "load_meeting_captures"),
    ):
        fake = _raising(stop()) if name == read else lambda session, recording_id: []
        monkeypatch.setattr(module, name, fake)

    with pytest.raises(stop):
        notes_templates.build_notes_prompt_context(
            None,
            recording=SimpleNamespace(id=10),
            speakers=[],
            settings=None,
            user_id=None,
        )


@STOPS
def test_a_stop_in_the_transcript_read_does_not_fall_back(monkeypatch, stop):
    monkeypatch.setattr(
        canonical_core, "serialize_canonical_utterances", _raising(stop())
    )
    session = SimpleNamespace(begin_nested=contextlib.nullcontext, execute=None)

    with pytest.raises(stop):
        canonical_core.build_transcript_segments_for_read(
            session, 10, transcript=Transcript(recording_id=10, segments=[])
        )


@STOPS
def test_a_stop_while_captures_are_placed_in_notes_is_raised(monkeypatch, stop):
    monkeypatch.setattr(meeting_captures, "load_meeting_captures", _raising(stop()))
    session = SimpleNamespace(begin_nested=contextlib.nullcontext)

    with pytest.raises(stop):
        meeting_captures.place_generated_captures(session, 1, _written(), ())


@STOPS
def test_a_stop_while_a_parts_captures_are_checked_starts_no_other_part(
    monkeypatch, stop
):
    monkeypatch.setattr(long_meeting_captures, "complete_part_notes", _raising(stop()))
    capture = MeetingCapture(number=1, note_id="note-1", at_ms=0, caption="")
    captures = long_meeting_captures.PartCaptures([capture], str)

    with pytest.raises(stop):
        captures.drafted(_written(), [capture])


# --- The other calls to a language model ------------------------------------------


@STOPS
def test_a_stop_in_a_live_title_ends_the_task(
    live_brief, fake_single_flight, monkeypatch, stop
):
    """The next attempt is the next trigger's, as after a lost worker."""
    model = SimpleNamespace(generate_text=_raising(stop()))
    monkeypatch.setattr(live_title, "_llm_backend_from_config", lambda config: model)

    with pytest.raises(stop):
        live_title.generate_live_title_task.run(1)

    assert fake_single_flight.keys == {}


@STOPS
def test_a_stop_in_meeting_edge_is_not_shown_as_a_failed_refresh(
    monkeypatch, fake_single_flight, stop
):
    session = _live_edge_session()
    model = SimpleNamespace(generate_meeting_edge=_raising(stop()))

    with pytest.raises(stop):
        _run_live_edge_refresh(monkeypatch, session, model)

    assert session.transcript.meeting_edge_status == "updating"
    assert session.transcript.meeting_edge_error_message is None


@STOPS
def test_a_stop_in_a_chat_turn_leaves_the_error_to_the_relay(monkeypatch, stop):
    """The relay sees the failed task within seconds and ends the answer."""
    engine = chat_tests._engine()
    chat_tests._wire(monkeypatch, engine, chat_tests._FakeBackend(raise_exc=stop()))

    with pytest.raises(stop):
        tasks_module.meeting_chat_task.run(1, "When do we ship?", None)

    [publisher] = chat_tests._FakePublisher.instances
    assert publisher.events == [("close", None)]
    assert chat_tests._chat_rows(engine) == []


@STOPS
def test_a_stop_in_the_ai_analysis_leaves_the_run_to_expire(
    tmp_path, monkeypatch, stop
):
    engine = analysis_tests._make_engine(tmp_path, "stopped")
    with engine.begin() as connection:
        analysis_tests._seed(connection)

    with pytest.raises(stop):
        analysis_tests._run(
            engine,
            monkeypatch,
            config=analysis_tests._configured(),
            backend=analysis_tests.FakeBackend(error=stop()),
        )

    status, message, payload, _ = analysis_tests._row(engine)
    assert (status, message, payload) == ("generating", None, None)


@STOPS
def test_a_stop_in_a_subscription_sign_in_wipes_it_and_is_raised(
    monkeypatch, tmp_path, stop
):
    """The clean-up of any failed sign-in still runs: the credential on disk
    goes, and the browser is told."""
    published: list[dict] = []
    monkeypatch.setattr(cli_login, "run_device_login", _raising(stop()))
    monkeypatch.setattr(cli_login, "codex_home_for", lambda user_id: tmp_path)
    monkeypatch.setattr(
        cli_login.codex_oauth,
        "publish_login_state",
        lambda user_id, attempt, state: published.append(state),
    )
    monkeypatch.setattr(
        cli_login.codex_oauth, "login_is_current", lambda user_id, attempt: True
    )
    auth = tmp_path / "auth.json"
    auth.write_text("{}")

    with pytest.raises(stop):
        cli_login.codex_device_login_task.run(7, "attempt-1")

    assert [state["status"] for state in published] == ["failed"]
    assert not auth.exists()


# --- Retry speaker inference ------------------------------------------------------


def _infer_speakers(tmp_path, monkeypatch, error: Exception):
    """A meeting held for speaker inference, whose model names SPEAKER_00 Alex,
    with storing the suggestions raising ``error`` once that name is applied."""
    engine = _create_infer_speakers_task_database(
        tmp_path,
        owner_settings={
            "llm_provider": "openai",
            "openai_api_key": "sk-openai-valid",
            "openai_model": "gpt-test",
        },
    )
    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(llm_config_module.config_manager, "get_all", lambda: {})
    alex = SpeakerInferenceSuggestion(
        diarization_label="SPEAKER_00",
        suggested_name="Alex",
        confidence=0.92,
        rationale="The speaker introduces themselves as Alex.",
        evidence_spans=(
            SpeakerSuggestionEvidenceSpan(
                quote="Hello team.",
                reason="self_introduction",
                start_seconds=0.0,
                end_seconds=1.5,
            ),
        ),
    )
    model = SimpleNamespace(
        infer_speaker_suggestions=lambda *a, **k: SpeakerInferenceResult((alex,))
    )
    monkeypatch.setattr(tasks_module, "_llm_backend_from_config", lambda config: model)
    monkeypatch.setattr(
        tasks_module,
        "_supersede_pending_speaker_name_suggestions_for_labels",
        _raising(error),
    )
    return engine


def _recording_state(engine) -> tuple:
    (row,) = _rows(engine, "SELECT status, processing_step FROM recordings")
    return tuple(row)


@STOPS
def test_a_stop_in_speaker_inference_hands_the_meeting_back(
    tmp_path, monkeypatch, stop
):
    """Handing back the hold is clean-up, so a stopped run still does it, then
    reaches Celery. The name it had applied but not committed is not kept."""
    engine = _infer_speakers(tmp_path, monkeypatch, stop())

    with pytest.raises(stop):
        _run_infer_speakers_task(engine)

    assert _recording_state(engine) == ("PROCESSED", "Completed")
    names = _rows(engine, "SELECT local_name FROM recording_speakers")
    assert names == [(None,), (None,)]


def test_a_failed_speaker_inference_hands_the_meeting_back(
    tmp_path, monkeypatch, caplog
):
    engine = _infer_speakers(tmp_path, monkeypatch, RuntimeError("store failed"))

    _run_infer_speakers_task(engine)

    assert _recording_state(engine) == ("PROCESSED", "Completed")
    assert "Speaker inference task failed: store failed" in caplog.text


# --- Transcript indexing ----------------------------------------------------------


def _index_transcript(tmp_path, monkeypatch, error: Exception):
    """A transcript indexed once already, with the model raising ``error``.

    Returns the engine and a call that indexes it again.
    """
    engine = _create_notes_task_database(tmp_path, owner_settings={})
    now = datetime.now(UTC).replace(tzinfo=None)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO context_chunks (id, created_at, updated_at, "
                "recording_id, content, meta) VALUES (7, :now, :now, 1, "
                "'SPEAKER_00: Hello team.', :meta)"
            ),
            {"now": now, "meta": json.dumps({"source": "transcript"})},
        )
    _embedding_raises(monkeypatch, error)

    def run() -> None:
        task = tasks_module.index_transcript_task
        task._session = Session(engine)
        try:
            task.run(1)
        finally:
            task._session.close()
            task._session = None

    return engine, run


@STOPS
def test_a_stop_while_a_transcript_is_indexed_keeps_its_chunks(
    tmp_path, monkeypatch, stop
):
    engine, run = _index_transcript(tmp_path, monkeypatch, stop())

    with pytest.raises(stop):
        run()

    assert _rows(engine, "SELECT id FROM context_chunks") == [(7,)]


def test_a_failed_transcript_index_is_logged(tmp_path, monkeypatch, caplog):
    engine, run = _index_transcript(tmp_path, monkeypatch, RuntimeError("no model"))

    run()

    assert _rows(engine, "SELECT id FROM context_chunks") == [(7,)]
    assert "Failed to index transcript 1: no model" in caplog.text


# --- Drafting a notes structure ---------------------------------------------------


def _draft_structure(monkeypatch, error: Exception, published: list) -> None:
    """Draft a structure with resolving the AI settings raising ``error``; job
    records go to ``published``."""
    monkeypatch.setattr(
        "backend.services.notes_structure_jobs.publish_job",
        lambda job_id, payload: published.append(payload),
    )
    monkeypatch.setattr(intelligence, "resolve_llm_config", _raising(error))
    task = intelligence.generate_notes_structure_task
    task._session = SimpleNamespace(get=lambda model, row_id: None)
    try:
        task.run("job-1", 1, "A weekly stand-up")
    finally:
        task._session = None


@STOPS
def test_a_stop_while_a_structure_is_drafted_publishes_nothing(monkeypatch, stop):
    """The browser stops waiting at its own deadline, as for a lost worker."""
    published: list = []

    with pytest.raises(stop):
        _draft_structure(monkeypatch, stop(), published)

    assert published == []


def test_a_failed_structure_draft_is_published_to_the_job(monkeypatch):
    published: list = []

    _draft_structure(monkeypatch, RuntimeError("settings unreadable"), published)

    assert published == [{"status": "error", "error": "settings unreadable"}]


# --- Document parsing -------------------------------------------------------------


def _build_provider_client(monkeypatch, error: Exception):
    """Resolve a document's AI backend, with building the provider's client
    raising ``error``."""
    import backend.processing.llm_services as llm_services

    config = SimpleNamespace(missing_configuration_message=lambda: None)
    monkeypatch.setattr(documents_task, "resolve_llm_config", lambda *a, **k: config)
    monkeypatch.setattr(llm_services, "get_llm_backend_with_secondary", _raising(error))
    owner = SimpleNamespace(user_id=1, settings={})
    session = SimpleNamespace(get=lambda model, row_id: owner)
    return documents_task._resolve_backend_for_document(
        session, SimpleNamespace(recording_id=10)
    )


@STOPS
def test_a_stop_while_the_provider_client_is_built_ends_the_parse(monkeypatch, stop):
    """Not a provider that could not be reached, so no structural parse follows."""
    with pytest.raises(stop):
        _build_provider_client(monkeypatch, stop())


def test_a_provider_client_that_cannot_be_built_leaves_the_parse_structural(
    monkeypatch,
):
    backend, reason = _build_provider_client(monkeypatch, RuntimeError("bad key"))

    assert backend is None
    assert reason == "the AI provider could not be reached. Check the server logs."


def _picture_page(number: int) -> PageSource:
    return PageSource(
        page_number=number,
        text="",
        images=[VisionImage(data=b"picture", media_type="image/png")],
    )


@STOPS
def test_a_stop_while_a_page_is_read_ends_the_batch(monkeypatch, stop):
    """Not a failed page to count and move on from. Any other failure is
    test_document_task.py's test_a_failing_page_is_reported_to_the_caller."""
    monkeypatch.setattr(documents_task, "transcribe_page", _raising(stop()))
    failed: list[int] = []

    with pytest.raises(stop):
        documents_task._transcribe_batch(
            object(), [_picture_page(1)], is_rendered=True, on_page_failed=failed.append
        )

    assert failed == []


def _wait_for(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.005)


@STOPS
def test_a_stop_drops_the_pages_still_queued(monkeypatch, stop):
    """A call already running may finish, but no queued page starts after a stop.

    The stop arrives as Celery's soft time limit does: a signal to the main
    thread while it waits on the calls. One call runs at a time, and the first
    returns only once the pages behind it are dropped, or after five seconds.
    """
    submitted: list[concurrent.futures.Future] = []
    started: list[int] = []

    class _Pool(concurrent.futures.ThreadPoolExecutor):
        def submit(self, fn, /, *args, **kwargs):
            future = super().submit(fn, *args, **kwargs)
            submitted.append(future)
            return future

    def transcribe(backend, page, *, is_rendered_page):
        started.append(page.page_number)
        if page.page_number == 1:
            _wait_for(lambda: len(submitted) == 3)
            signal.pthread_kill(threading.main_thread().ident, signal.SIGUSR1)
            _wait_for(lambda: all(future.cancelled() for future in submitted[1:]))
        return PageTranscription(text=f"Page {page.page_number}.")

    def deliver(signum, frame):
        raise stop()

    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", _Pool)
    monkeypatch.setattr(documents_task, "VISION_FAN_OUT", 1)
    monkeypatch.setattr(documents_task, "transcribe_page", transcribe)
    previous = signal.signal(signal.SIGUSR1, deliver)
    try:
        with pytest.raises(stop):
            documents_task._transcribe_batch(
                object(), [_picture_page(n) for n in (1, 2, 3)], is_rendered=True
            )
    finally:
        signal.signal(signal.SIGUSR1, previous)

    assert started == [1]


@pytest.fixture
def parse_agenda(monkeypatch, tmp_path):
    """A one-page Markdown file waiting to be parsed, on SQLite. ``run(error)``
    parses it through the task with the text model raising ``error``."""
    engine = create_engine(f"sqlite:///{tmp_path / 'documents.sqlite'}")
    with engine.begin() as connection:
        for schema in (DOCUMENTS_SCHEMA, DOCUMENT_PAGES_SCHEMA, CONTEXT_CHUNKS_SCHEMA):
            connection.execute(text(schema))
    path = tmp_path / "agenda.md"
    path.write_text("# Agenda\n\nShip the release on Friday.\n", encoding="utf-8")
    with Session(engine) as session:
        session.add(
            Document(
                id=1,
                recording_id=10,
                title="agenda.md",
                file_path=str(path),
                file_type="text/markdown",
                status=DocumentStatus.PENDING,
                parse_mode=DocumentParseMode.STRUCTURAL,
            )
        )
        session.commit()
    monkeypatch.setattr(documents_task, "confined_document_path", lambda stored: stored)

    def run(error: Exception) -> None:
        _embedding_raises(monkeypatch, error)
        task = documents_task.process_document_task
        task._session = Session(engine)
        try:
            task.run(1)
        finally:
            task._session.close()
            task._session = None

    yield SimpleNamespace(run=run, engine=engine)
    engine.dispose()


def _document(engine) -> tuple:
    (row,) = _rows(
        engine,
        "SELECT status, error_message, parse_stage, pages_parsed FROM documents",
    )
    return tuple(row)


@STOPS
def test_a_stopped_parse_is_left_as_a_lost_worker_leaves_it(parse_agenda, stop):
    """PROCESSING, not ERROR, so it reads as stalled and can be parsed again."""
    with pytest.raises(stop):
        parse_agenda.run(stop())

    engine = parse_agenda.engine
    assert _document(engine) == ("PROCESSING", None, "Indexing for search", 1)
    assert len(_rows(engine, "SELECT id FROM document_pages")) == 1


def test_a_failed_parse_marks_the_document(parse_agenda, caplog):
    with caplog.at_level(logging.ERROR):
        parse_agenda.run(RuntimeError("the text model will not load"))

    assert _document(parse_agenda.engine) == (
        "ERROR",
        "the text model will not load",
        None,
        1,
    )
    assert "Failed to process document 1" in caplog.text
