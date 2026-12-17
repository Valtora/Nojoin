"""What splitting a person does to the two people's library voiceprints.

A split moves selected clips from one person (the original) to another (new,
or an existing person of that name), extracting one voiceprint per recording
from the clips moved and one from the clips that remain. Both sides go
through ``pool_recording_voiceprints``, so only recordings that meet the
evidence floor on their own are used, and a link the drift guard refused for
its person is left out (``is_drift_refused``). Which of the original's
speakers stand for them is the rule their People entry and the voiceprint
rebuild share (``counted_speaker()``). Neither side learns from a line in the
background (``line_teaches``).
"""

from typing import Any, List

from fastapi import HTTPException
from sqlalchemy import not_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from backend.models.speaker import RecordingSpeaker
from backend.processing.embedding import (
    LibraryVoiceprintUpdate,
    RecordingVoiceprint,
    VoiceprintStatus,
    embedding_version_of,
    forget_drift_verdict,
    is_drift_refused,
    pool_recording_voiceprints,
    record_drift_verdict,
    update_library_voiceprint,
)
from backend.processing.embedding_version import EMBEDDING_METHOD_VERSION
from backend.services.person_meetings import counted_speaker
from backend.utils.speaker_names.sources import link_teaches_library

# The weight the moved clips fold into an existing person's voiceprint with.
SPLIT_FOLD_ALPHA = 0.1


def span_selects(span: Any, line: dict) -> bool:
    """Whether a selected span takes a transcript line: it covers over half of it."""
    duration = line["end"] - line["start"]
    overlap = min(line["end"], span.end) - max(line["start"], span.start)
    return duration > 0 and max(0, overlap) / duration > 0.5


async def background_speaker_ids(db: AsyncSession, recording_id: int) -> set[int]:
    """The recording's speakers in the background."""
    rows = await db.execute(
        select(RecordingSpeaker.id).where(
            RecordingSpeaker.recording_id == recording_id,
            col(RecordingSpeaker.is_background).is_(True),
        )
    )
    return set(rows.scalars().all())


def line_teaches(line: dict, background_speakers: set[int]) -> bool:
    """Whether a transcript line's voice may teach a voiceprint (#1283).

    Not a line in the background (``line_is_background``, which the read gives
    as ``background``), nor any line of a background speaker, one restored on
    its own included: that speaker's voice teaches nothing, as
    ``counted_speaker()`` and ``update_speaker_embedding_task`` have it.
    """
    return (
        line.get("background") is not True
        and line.get("recording_speaker_id") not in background_speakers
    )


def spans_that_teach(
    selections: List[Any], lines: List[dict], background_speakers: set[int]
) -> List[tuple[float, float]]:
    """The selected spans the new person's voiceprint is extracted from.

    A span that takes a line whose voice teaches nothing is left out whole, as
    the worker leaves out a segment holding such a line. The split still moves
    that line with the rest.
    """
    silent = [line for line in lines if not line_teaches(line, background_speakers)]
    return [
        (span.start, span.end)
        for span in selections
        if not any(span_selects(span, line) for line in silent)
    ]


def apply_split_to_new_person(
    person: Any, voiceprints: List[RecordingVoiceprint], links: List[Any]
) -> LibraryVoiceprintUpdate:
    """Found or fold the person the clips moved to from the clips moved.

    A split is the user's own correction, so a lock does not block it, as it
    never did here; the drift guard still does, and its verdict is kept on
    ``links``, the recording speakers the clips moved to.
    """
    pool = pool_recording_voiceprints(voiceprints)
    if pool.voiceprint is None:
        return LibraryVoiceprintUpdate(
            VoiceprintStatus.SKIPPED_INSUFFICIENT_SPEECH, pool.best_speech_seconds
        )
    update = update_library_voiceprint(person, pool.voiceprint, alpha=SPLIT_FOLD_ALPHA)
    record_drift_verdict(links, person, update)
    if update.changed:
        person.is_voiceprint_locked = True
    return update


def apply_split_to_original_speaker(
    speaker: Any, voiceprint: RecordingVoiceprint | None
) -> None:
    """Give the original's recording speaker the voiceprint of what remains.

    Its old voiceprint was built from the moved clips too. Left in place, the
    voiceprint rebuild would average it back into the original person. A drift
    refusal of the old voiceprint goes with it: the moved clips may be what
    the guard refused, and what remains has not been judged.
    """
    forget_drift_verdict(speaker)
    if voiceprint is None:
        speaker.embedding = None
        speaker.embedding_version = None
        speaker.embedding_speech_seconds = None
        return
    speaker.embedding = voiceprint.embedding
    speaker.embedding_version = voiceprint.version
    speaker.embedding_speech_seconds = voiceprint.speech_seconds


async def speakers_uncounted_before_split(
    db: AsyncSession, person_id: int, split_recording_ids: List[int]
) -> set[int]:
    """The original's speakers in the split recordings that no longer count.

    Those ``counted_speaker()`` leaves out: merged into another, or with every
    line moved to someone else. Counted, one would stop the original's one
    speaker in a recording taking the remainder's voiceprint, and a refusal
    of its own would keep the remainder out of the original's. The split
    reads them before it writes the moved lines, which refreshes speaker
    statuses: a speaker the split empties then reads inactive too, and must
    still lose its old voiceprint (``apply_split_to_original_speaker``).
    """
    rows = await db.execute(
        select(RecordingSpeaker.id).where(
            RecordingSpeaker.global_speaker_id == person_id,
            RecordingSpeaker.recording_id.in_(split_recording_ids),
            not_(counted_speaker()),
        )
    )
    return set(rows.scalars().all())


async def original_links_elsewhere(
    db: AsyncSession, person_id: int, split_recording_ids: List[int]
) -> List[RecordingSpeaker]:
    """The original's links outside the split recordings that still count.

    The fallback for when what remains of them inside is too little to
    rebuild their voiceprint from. Only those the voiceprint rebuild reads
    (``counted_speaker()``): a speaker merged into another, or one whose lines
    all moved to other speakers, keeps a voiceprint of audio the user has
    since given to someone else.
    """
    rows = await db.execute(
        select(RecordingSpeaker).where(
            RecordingSpeaker.global_speaker_id == person_id,
            counted_speaker(),
            RecordingSpeaker.recording_id.notin_(split_recording_ids),
        )
    )
    return list(rows.scalars().all())


def other_recording_voiceprints(
    links: List[Any], *, include_unconfirmed: bool
) -> List[RecordingVoiceprint]:
    """The voiceprints of the original's links outside the split recordings.

    Only current-version voiceprints can be pooled with each other, and a link
    the drift guard refused for the person stays out, as in the rebuild. So
    does a link nobody confirmed (a voice match still shown "Dana?"), unless
    the owner lets unconfirmed matches teach voiceprints.
    """
    return [
        RecordingVoiceprint.of_speaker(link)
        for link in links
        if link.embedding
        and embedding_version_of(link) == EMBEDDING_METHOD_VERSION
        and not is_drift_refused(link)
        and (include_unconfirmed or link_teaches_library(link))
    ]


def apply_split_to_original(
    person: Any,
    remaining: List[RecordingVoiceprint],
    other_recordings: List[RecordingVoiceprint],
) -> LibraryVoiceprintUpdate:
    """Rebuild the original person's voiceprint from what is still theirs.

    The clips that remain in the split recordings come first. When none of
    those recordings holds enough of them, the voiceprint is rebuilt from the
    person's other recordings, pooled the way a recalibration pools its
    samples (``other_recording_voiceprints``). Only when nothing qualifies is
    it cleared, rather than kept: it was built partly from clips the user has
    just said belong to someone else, so it would go on matching that person.
    A cleared voiceprint keeps the current version, because a voiceprint of no
    version reads as legacy and the voiceprint rebuild would found a new one
    from the person's links, unlocked, behind the split's back. The lock stays
    as it was unless the voiceprint is cleared, which unlocks it so that the
    next recording linked with enough speech can found one.
    """
    pool = pool_recording_voiceprints(remaining)
    voiceprint = pool.voiceprint
    status = VoiceprintStatus.SAVED
    if voiceprint is None:
        voiceprint = pool_recording_voiceprints(other_recordings).voiceprint
        status = VoiceprintStatus.SAVED_FROM_OTHER_RECORDINGS
    if voiceprint is None:
        person.embedding = None
        person.embedding_version = EMBEDDING_METHOD_VERSION
        person.is_voiceprint_locked = False
        return LibraryVoiceprintUpdate(
            VoiceprintStatus.SKIPPED_INSUFFICIENT_SPEECH, pool.best_speech_seconds
        )
    person.embedding = voiceprint.embedding
    person.embedding_version = EMBEDDING_METHOD_VERSION
    return LibraryVoiceprintUpdate(status, voiceprint.speech_seconds)


def split_extraction_failed() -> HTTPException:
    """Refuse a split whose voiceprints could not be extracted.

    Nothing is committed until the end of a split, so refusing leaves both
    people as they were, rather than one without a voiceprint and the other
    keeping one that still holds the split-off voice.
    """
    return HTTPException(
        status_code=504,
        detail=(
            "Voiceprint extraction timed out or failed, so nothing was split. "
            "Please try again."
        ),
    )
