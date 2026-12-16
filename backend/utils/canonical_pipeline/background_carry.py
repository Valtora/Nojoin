"""Background choices across a reprocess (#1207).

A reprocess makes new speakers and lines. Each background choice (#1204) goes
to the row of the new run that holds the old row's speech:

- a speaker's choice to the final speaker holding most of its old speech,
  placed as a chosen speaker's speech is (``place_speech``);
- a line's own choice to the new line overlapping it most.

Either goes across only when that old speech is also most of the new row's, so
a run that joins a television with the person it talked over leaves the person
in the transcript. A choice no row takes is dropped, as
``clear_background_choices`` drops every choice, and its speech comes back into
the transcript.

Speaker assignment changes the old rows: an ordinary reprocess deletes them
(``clear_previous_reprocess_state``), and a settled one keeps them for
assignment to reuse, relabel and merge. So both take the choices before
assignment runs and hold them on the session for the finaliser, within the
transaction that publishes (``prepare_reprocess_speakers``, #1265). A run that
held them clears every choice, so an old row's mark goes even when it held no
speech to carry. A run that held none reads the choices from the lines it
replaces.

Speaker assignment asks where the choices will land before the finaliser gives
them (``speakers_ending_in_background``), since a background speaker's voice
teaches no voiceprint (#1254).
"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from backend.models.pipeline import TranscriptUtterance
from backend.models.speaker import RecordingSpeaker
from backend.utils.speaker_names.anchors import Line, Span, lines_from_final_segments

from .background import background_fields, line_is_background
from .constants import _load_recording_speakers, _range_overlap_ms
from .manual_speaker_parts import place_speech, surviving_speaker
from .queries import list_active_utterances

_HELD_KEY = "background_choices_held"


@dataclass(frozen=True)
class CarriedSpeaker:
    """A background speaker's speech in the earlier run."""

    speech: tuple[Span, ...]
    edit_source: str | None


@dataclass(frozen=True)
class CarriedLine:
    """A line's own choice in the earlier run, and its span."""

    start_ms: int
    end_ms: int
    background: bool
    edit_source: str | None


@dataclass(frozen=True)
class BackgroundChoices:
    """The choices an earlier run held, ready for the new run's rows."""

    speakers: tuple[CarriedSpeaker, ...] = ()
    lines: tuple[CarriedLine, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.speakers or self.lines)


def background_choices(
    session, recording_id: int, lines: Sequence[TranscriptUtterance]
) -> BackgroundChoices:
    """The background speakers and line choices among a run's ``lines``."""
    speakers = [
        speaker
        for speaker in _load_recording_speakers(session, recording_id)
        if speaker.is_background and speaker.merged_into_id is None
    ]
    speech: dict[int, list[Span]] = defaultdict(list)
    for line in lines:
        if line.recording_speaker_id is not None and line.end_ms > line.start_ms:
            speech[line.recording_speaker_id].append((line.start_ms, line.end_ms))
    return BackgroundChoices(
        speakers=tuple(
            CarriedSpeaker(tuple(speech[speaker.id]), speaker.background_edit_source)
            for speaker in speakers
            if speaker.id is not None and speech.get(speaker.id)
        ),
        lines=tuple(
            CarriedLine(
                line.start_ms,
                line.end_ms,
                bool(line.background_override),
                line.background_edit_source,
            )
            for line in lines
            if line.background_override is not None and line.end_ms > line.start_ms
        ),
    )


def hold_background_choices(session, recording_id: int) -> None:
    """Keep the choices for the finaliser before speaker assignment changes
    their rows, or a reprocess deletes them."""
    choices = background_choices(
        session, recording_id, list_active_utterances(session, recording_id)
    )
    transaction = session.get_transaction()
    previous, held = session.info.get(_HELD_KEY, (None, {}))
    if previous is not transaction:
        held = {}
    held[recording_id] = choices
    session.info[_HELD_KEY] = (transaction, held)


def _held_choices(session) -> dict[int, BackgroundChoices]:
    """The choices held in this transaction, by recording.

    An entry from another transaction was rolled back with the rows it came
    from, which are back in the database.
    """
    transaction, held = session.info.get(_HELD_KEY, (None, {}))
    return held if transaction is session.get_transaction() else {}


def take_background_choices(
    session, recording_id: int, lines: Sequence[TranscriptUtterance]
) -> BackgroundChoices | None:
    """The choices this run carries: those held for it, or those on ``lines``.

    None means it has no choice to clear or carry. Choices held for it are
    carried even when there are none, so the rows it reuses lose their marks.
    """
    held = _held_choices(session).pop(recording_id, None)
    if held is not None:
        return held
    return background_choices(session, recording_id, lines) or None


def _held_ms(speech: Iterable[Span], final_lines: Sequence[Line], label: str) -> int:
    return sum(
        _range_overlap_ms(span[0], span[1], start, end)
        for span in speech
        for line_label, start, end in final_lines
        if line_label == label
    )


def _landed_speakers(
    choices: Sequence[CarriedSpeaker],
    final_segments: Sequence[dict[str, Any]],
    by_id: dict[int, RecordingSpeaker],
) -> dict[int, CarriedSpeaker]:
    """The choice each of the new run's speakers takes, by the speaker's id."""
    by_label = {
        speaker.diarization_label: speaker
        for speaker in by_id.values()
        if speaker.diarization_label
    }
    final_lines = lines_from_final_segments(final_segments)
    spoken: dict[str, int] = defaultdict(int)
    for label, start, end in final_lines:
        spoken[label] += end - start
    landed: dict[int, CarriedSpeaker] = {}
    for choice in choices:
        label = place_speech(choice.speech, final_lines).label
        holder = by_label.get(label or "")
        if label is None or holder is None:
            continue
        # The old speech must be most of the new speaker's too.
        if _held_ms(choice.speech, final_lines, label) * 2 <= spoken[label]:
            continue
        holder = surviving_speaker(holder, by_id)
        if holder.id is not None:
            landed[holder.id] = choice
    return landed


def _speakers_by_id(session, recording_id: int) -> dict[int, RecordingSpeaker]:
    session.flush()
    return {
        int(speaker.id): speaker
        for speaker in _load_recording_speakers(session, recording_id)
        if speaker.id
    }


def speakers_ending_in_background(
    session, recording_id: int, final_segments: Sequence[dict[str, Any]]
) -> set[int]:
    """The speakers the finaliser will leave in the background, by id.

    Asked once the run's merges are done, so ``final_segments`` and the
    speakers are the ones the finaliser gets. The choices stay for it to take.
    """
    by_id = _speakers_by_id(session, recording_id)
    choices = _held_choices(session).get(recording_id)
    if choices is None:
        choices = (
            background_choices(
                session, recording_id, list_active_utterances(session, recording_id)
            )
            or None
        )
    if choices is None:
        # The finaliser clears nothing when it has no choice to carry.
        return {key for key, speaker in by_id.items() if speaker.is_background}
    return set(_landed_speakers(choices.speakers, final_segments, by_id))


def _landed_lines(
    choices: Sequence[CarriedLine], lines: Sequence[TranscriptUtterance]
) -> dict[int, CarriedLine]:
    """Each new line's choice: the old line it overlaps most among those it takes."""
    landed: dict[int, tuple[int, CarriedLine]] = {}
    for choice in choices:
        target, most = None, 0
        for line in lines:
            overlap = _range_overlap_ms(
                choice.start_ms, choice.end_ms, line.start_ms, line.end_ms
            )
            if overlap > most:
                target, most = line, overlap
        # The old line must be most of the new one too.
        if target is None or target.id is None:
            continue
        if most * 2 <= target.end_ms - target.start_ms:
            continue
        if target.id not in landed or most > landed[target.id][0]:
            landed[target.id] = (most, choice)
    return {line_id: choice for line_id, (_, choice) in landed.items()}


def carry_background_choices(
    session,
    recording_id: int,
    choices: BackgroundChoices,
    final_segments: Sequence[dict[str, Any]],
    lines: Sequence[TranscriptUtterance],
) -> None:
    """Give the new run's speakers and ``lines`` the choices that land on them.

    ``final_segments`` are the final pass's, before preservation adds lines it
    keeps; ``lines`` are the lines the run published, in transcript order.
    """
    by_id = _speakers_by_id(session, recording_id)
    moved = _landed_speakers(choices.speakers, final_segments, by_id)
    for speaker_id, taken in moved.items():
        holder = by_id[speaker_id]
        holder.is_background = True
        holder.background_edit_source = taken.edit_source
        session.add(holder)
    landed = _landed_lines(choices.lines, lines)
    for line in lines:
        choice = landed.get(line.id or 0)
        if choice is None:
            continue
        speaker = by_id.get(line.recording_speaker_id or 0)
        # Only a choice that differs from the line's speaker is the line's own.
        if choice.background == line_is_background(None, speaker):
            continue
        line.background_override = choice.background
        line.background_edit_source = choice.edit_source
        session.add(line)


def refresh_background_fields(
    session,
    recording_id: int,
    projection_segments: Sequence[dict[str, Any]],
    lines: Sequence[TranscriptUtterance],
) -> None:
    """Bring projection segments built before the carry up to date with it."""
    by_id = {
        speaker.id: speaker
        for speaker in _load_recording_speakers(session, recording_id)
    }
    by_public_id = {line.public_id: line for line in lines}
    for segment in projection_segments:
        line = by_public_id.get(str(segment.get("id")))
        if line is not None:
            segment.update(
                background_fields(line, by_id.get(line.recording_speaker_id or 0))
            )


__all__ = [
    "BackgroundChoices",
    "CarriedLine",
    "CarriedSpeaker",
    "background_choices",
    "carry_background_choices",
    "hold_background_choices",
    "refresh_background_fields",
    "speakers_ending_in_background",
    "take_background_choices",
]
