"""Background speakers and lines (#1204).

A user can move a whole speaker, or one line, to the background: a television,
a colleague talking off the call, a stray voice the diariser kept. Nothing is
deleted. The transcript leaves a background line out until the user turns on
"Show background", and every reader that summarises the meeting leaves it out
too: notes, Meeting Chat, Meeting Edge, exports, analytics, search and context
chunks, the MCP transcript tools, People counts and voiceprints. Restore brings
it back.

Two columns hold the choice. ``RecordingSpeaker.is_background`` is the
speaker's, and ``TranscriptUtterance.background_override`` the line's own: True
moves the line to the background whatever its speaker, False keeps it in the
transcript though its speaker is in the background, and NULL follows the
speaker. The two are read together here, when a line is read, so a merge or
unmerge carries a line between the states without writing either column: the
line follows the speaker it now belongs to.

Moving a speaker clears the False overrides on its lines, so a fresh demotion
moves every line, and a restore leaves none behind that no longer means
anything. A line the user moved to the background on its own stays there
through both.
"""

from dataclasses import dataclass

from sqlalchemy import not_, update
from sqlalchemy.sql.elements import ColumnElement

from backend.utils.transcript_change import change_sequence_bump

from .constants import *
from .queries import list_active_utterances

BACKGROUND_MARK_EVENT = "mark_background"
BACKGROUND_RESTORE_EVENT = "restore_background"


def line_is_background(override: bool | None, speaker: RecordingSpeaker | None) -> bool:
    """Whether a line with this override and speaker is in the background."""
    if override is not None:
        return bool(override)
    return bool(speaker is not None and speaker.is_background)


def background_fields(
    utterance: TranscriptUtterance, speaker: RecordingSpeaker | None
) -> dict[str, Any]:
    """The keys a serialised line or projection segment carries for #1204.

    ``background`` is what readers filter on; ``background_override`` is the
    line's own choice, which a backup carries and a restore rebuilds from.
    """
    return {
        "background": line_is_background(utterance.background_override, speaker),
        "background_override": utterance.background_override,
        "background_edit_source": utterance.background_edit_source,
    }


def background_line_clause() -> ColumnElement[bool]:
    """SQL for :func:`line_is_background` on a ``TranscriptUtterance`` row."""
    speaker_flag = (
        select(RecordingSpeaker.is_background)
        .where(RecordingSpeaker.id == TranscriptUtterance.recording_speaker_id)
        .correlate(TranscriptUtterance)
        .scalar_subquery()
    )
    return func.coalesce(
        TranscriptUtterance.background_override, speaker_flag, False
    ).is_(True)


def foreground_line_clause() -> ColumnElement[bool]:
    """A ``TranscriptUtterance`` row that is not in the background."""
    return not_(background_line_clause())


def _background_speaker_ids(session, recording_id: int) -> set[int]:
    return {
        int(speaker_id)
        for speaker_id in session.execute(
            select(RecordingSpeaker.id)
            .where(RecordingSpeaker.recording_id == recording_id)
            .where(RecordingSpeaker.is_background.is_(True))
        ).scalars()
    }


def split_background_utterances(
    session, recording_id: int
) -> tuple[list[TranscriptUtterance], list[TranscriptUtterance]]:
    """The recording's current lines: those in the transcript, then the rest."""
    background_ids = _background_speaker_ids(session, recording_id)
    foreground: list[TranscriptUtterance] = []
    background: list[TranscriptUtterance] = []
    for utterance in list_active_utterances(session, recording_id):
        override = utterance.background_override
        in_background = (
            bool(override)
            if override is not None
            else utterance.recording_speaker_id in background_ids
        )
        (background if in_background else foreground).append(utterance)
    return foreground, background


def list_foreground_utterances(session, recording_id: int) -> list[TranscriptUtterance]:
    """``list_active_utterances`` without the lines in the background."""
    return split_background_utterances(session, recording_id)[0]


@dataclass(frozen=True)
class BackgroundChange:
    """What a demotion or restore changed."""

    speakers: int
    lines: int


def _mark_notes_stale(transcript: Transcript | None) -> None:
    # Only a prompt to regenerate: several demotions cost one regeneration.
    if (
        transcript is not None
        and transcript.notes_status == "completed"
        and (transcript.notes or "").strip()
    ):
        transcript.notes_stale_background = True


def mark_notes_stale_for_background(session, recording_id: int) -> None:
    """Flag the notes when lines moved in or out of the background another way.

    A merge or unmerge carries lines between speakers, so between the states.
    """
    _mark_notes_stale(_load_transcript(session, recording_id, lock=True))


SETTLED_RECORDING_REQUIRED = (
    "Speakers and lines can be moved to the background once the recording has "
    "finished processing."
)


def recording_takes_background_choices(recording: Recording) -> bool:
    """Only a processed recording, whose speakers and lines are final.

    A capture or a processing run still replaces them, so a choice made now
    would land on whoever the new pass puts there, or be lost.
    """
    return recording.status == RecordingStatus.PROCESSED


def _require_settled_recording(session, recording_id: int) -> None:
    recording = session.get(Recording, recording_id)
    if recording is None:
        raise LookupError("Recording not found")
    if not recording_takes_background_choices(recording):
        raise PermissionError(SETTLED_RECORDING_REQUIRED)


@dataclass(frozen=True)
class BackgroundActor:
    """Who made a background choice: the surface and, where known, the user."""

    source: str = "api"
    user_id: int | None = None


API_ACTOR = BackgroundActor()


@dataclass(frozen=True)
class LineChoice:
    """One line's requested state, against the revision the caller saw."""

    public_id: str
    background: bool
    expected_revision: int | None = None


@dataclass
class _LineMove:
    utterance: TranscriptUtterance
    old_override: bool | None
    old_background: bool
    new_background: bool


def _publish_line_moves(
    session,
    transcript: Transcript | None,
    moves: list[_LineMove],
    actor: BackgroundActor,
) -> None:
    """Version each moved line, log it and update the projection, in one flush."""
    source = actor.source
    events: list[TranscriptUtteranceEvent] = []
    for move in moves:
        utterance = move.utterance
        utterance.background_edit_source = source
        utterance.revision += 1
        session.add(utterance)
        event = TranscriptUtteranceEvent(
            recording_id=utterance.recording_id,
            utterance_id=utterance.id,
            actor_user_id=actor.user_id,
            event_type=BACKGROUND_MARK_EVENT
            if move.new_background
            else BACKGROUND_RESTORE_EVENT,
            source=source,
            old_values={
                "background": move.old_background,
                "background_override": move.old_override,
                "revision": utterance.revision - 1,
            },
            new_values={
                "background": move.new_background,
                "background_override": utterance.background_override,
            },
            resulting_revision=utterance.revision,
        )
        session.add(event)
        events.append(event)
    session.flush()
    updates: dict[str, dict[str, Any]] = {}
    for move, event in zip(moves, events):
        move.utterance.last_utterance_event_id = event.id
        updates[move.utterance.public_id] = {
            "background": move.new_background,
            "background_override": move.utterance.background_override,
            "background_edit_source": source,
            "revision": move.utterance.revision,
            "updated_at": move.utterance.updated_at.isoformat(),
        }
    if transcript is None or not updates:
        return
    segments = [dict(segment) for segment in (transcript.segments or [])]
    for segment in segments:
        update = updates.get(str(segment.get("id")))
        if update is not None:
            segment.update(update)
    transcript.segments = segments
    flag_modified(transcript, "segments")
    session.add(transcript)


def set_speakers_background(
    session,
    *,
    recording_id: int,
    diarization_labels: Sequence[str],
    background: bool,
    actor: BackgroundActor = API_ACTOR,
) -> BackgroundChange:
    """Move speakers, and every line that follows them, in or out of the background.

    Raises LookupError for a label no current speaker of the recording has,
    and PermissionError while the recording is still being captured or
    processed, whose speakers and lines are not settled yet.
    """
    transcript = _load_transcript(session, recording_id, lock=True)
    _require_settled_recording(session, recording_id)
    speakers = _load_recording_speakers(session, recording_id)
    current = {
        speaker.diarization_label: speaker
        for speaker in speakers
        if speaker.merged_into_id is None
    }
    chosen: list[RecordingSpeaker] = []
    for label in dict.fromkeys(diarization_labels):
        speaker = current.get(label)
        if speaker is None:
            raise LookupError(f"Speaker '{label}' not found")
        chosen.append(speaker)

    was_background = {speaker.id: bool(speaker.is_background) for speaker in chosen}
    changed_speakers = 0
    for speaker in chosen:
        if bool(speaker.is_background) != background:
            speaker.is_background = background
            speaker.background_edit_source = actor.source
            session.add(speaker)
            changed_speakers += 1

    by_id = {speaker.id: speaker for speaker in chosen}
    moves: list[_LineMove] = []
    for utterance in list_active_utterances(session, recording_id):
        speaker = by_id.get(utterance.recording_speaker_id)
        if speaker is None:
            continue
        old_override = utterance.background_override
        old_background = (
            bool(old_override)
            if old_override is not None
            else was_background[speaker.id]
        )
        new_override = None if old_override is False else old_override
        new_background = line_is_background(new_override, speaker)
        if new_override == old_override and new_background == old_background:
            continue
        utterance.background_override = new_override
        moves.append(_LineMove(utterance, old_override, old_background, new_background))

    _publish_line_moves(session, transcript, moves, actor)
    if any(move.old_background != move.new_background for move in moves):
        _mark_notes_stale(transcript)
    if changed_speakers or moves:
        session.execute(change_sequence_bump(recording_id))
    return BackgroundChange(speakers=changed_speakers, lines=len(moves))


def set_utterance_background(
    session,
    *,
    recording_id: int,
    choice: LineChoice,
    actor: BackgroundActor = API_ACTOR,
) -> BackgroundChange:
    """Move one line in or out of the background, whatever its speaker.

    The line keeps its own choice only where it differs from its speaker's,
    so restoring a line whose speaker is in the foreground leaves it
    following the speaker again. Raises LookupError for an unknown line,
    RuntimeError when ``expected_revision`` is stale, and PermissionError
    as :func:`set_speakers_background` does.
    """
    background = choice.background
    transcript = _load_transcript(session, recording_id, lock=True)
    _require_settled_recording(session, recording_id)
    utterance = _get_utterance(session, recording_id, choice.public_id, lock=True)
    if (
        utterance is None
        or str(getattr(utterance.state, "value", utterance.state))
        not in ACTIVE_UTTERANCE_STATES
    ):
        raise LookupError("Utterance not found")
    if (
        choice.expected_revision is not None
        and utterance.revision != choice.expected_revision
    ):
        raise RuntimeError("Utterance revision conflict")

    speaker = (
        session.get(RecordingSpeaker, utterance.recording_speaker_id)
        if utterance.recording_speaker_id is not None
        else None
    )
    old_override = utterance.background_override
    old_background = line_is_background(old_override, speaker)
    speaker_background = line_is_background(None, speaker)
    new_override = None if background == speaker_background else background
    if new_override == old_override:
        return BackgroundChange(speakers=0, lines=0)
    utterance.background_override = new_override
    _publish_line_moves(
        session,
        transcript,
        [_LineMove(utterance, old_override, old_background, background)],
        actor,
    )
    if old_background != background:
        _mark_notes_stale(transcript)
    session.execute(change_sequence_bump(recording_id))
    return BackgroundChange(speakers=0, lines=1)


def clear_background_choices(session, recording_id: int) -> None:
    """Bring every speaker and line of a recording back into the foreground.

    The finaliser clears the choices a reprocess held before it gives them to
    the new run's rows (``background_carry``), so a choice that lands nowhere
    is dropped rather than left on whoever the new pass put on its row.
    """
    session.execute(
        update(RecordingSpeaker)
        .where(RecordingSpeaker.recording_id == recording_id)
        .where(RecordingSpeaker.is_background.is_(True))
        .values(is_background=False, background_edit_source=None)
    )
    session.execute(
        update(TranscriptUtterance)
        .where(TranscriptUtterance.recording_id == recording_id)
        .where(TranscriptUtterance.background_override.isnot(None))
        .values(background_override=None, background_edit_source=None)
    )
    transcript = _load_transcript(session, recording_id)
    if transcript is not None:
        transcript.notes_stale_background = False
        session.add(transcript)


__all__ = [
    "API_ACTOR",
    "BACKGROUND_MARK_EVENT",
    "BACKGROUND_RESTORE_EVENT",
    "BackgroundActor",
    "BackgroundChange",
    "LineChoice",
    "SETTLED_RECORDING_REQUIRED",
    "background_fields",
    "background_line_clause",
    "clear_background_choices",
    "foreground_line_clause",
    "line_is_background",
    "list_foreground_utterances",
    "mark_notes_stale_for_background",
    "recording_takes_background_choices",
    "set_speakers_background",
    "set_utterance_background",
    "split_background_utterances",
]
