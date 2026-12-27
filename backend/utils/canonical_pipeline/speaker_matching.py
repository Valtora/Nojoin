"""Resolving a speaker value onto an existing recording speaker.

Kept apart from speaker.py, which is size-capped. core.py is the only consumer,
so the dependency runs one way and the matching rules live apart from the
identity-mutation code.
"""

from dataclasses import dataclass, field

from .constants import *  # noqa: F403
from .speaker import (  # noqa: F401
    _apply_source_run_provenance,
    _ensure_recording_speaker_alias,
    _resolve_active_recording_speaker,
)


@dataclass
class SpeakerAliases:
    """The active aliases of a recording's speakers, read once for a run of lines.

    Read again once the speakers change: one made for a line brings its own.
    ``only`` reads the aliases spelled so and no others, for a single line.
    """

    only: str | None = None
    _speaker_ids: frozenset[int | None] = frozenset()
    _by_value: dict[str, list[RecordingSpeakerAlias]] = field(default_factory=dict)

    def named(
        self, session, speakers: list[RecordingSpeaker], value: str
    ) -> list[RecordingSpeakerAlias]:
        """Every active alias spelled ``value``, the newest first."""
        speaker_ids = frozenset(speaker.id for speaker in speakers)
        if speaker_ids != self._speaker_ids:
            statement = (
                select(RecordingSpeakerAlias)
                .where(RecordingSpeakerAlias.recording_speaker_id.in_(speaker_ids))
                .where(RecordingSpeakerAlias.active.is_(True))
                .order_by(RecordingSpeakerAlias.id.desc())
            )
            if self.only is not None:
                statement = statement.where(
                    RecordingSpeakerAlias.alias_value == self.only
                )
            self._by_value = {}
            for row in session.execute(statement).scalars():
                self._by_value.setdefault(row.alias_value, []).append(row)
            self._speaker_ids = speaker_ids
        return self._by_value.get(value, [])


def _aliases_at(
    aliases: list[RecordingSpeakerAlias], at_ms: int
) -> list[RecordingSpeakerAlias]:
    """The aliases that hold at a moment, the one that began last first."""
    return sorted(
        (
            alias
            for alias in aliases
            if (alias.valid_from_ms is None or alias.valid_from_ms <= at_ms)
            and (alias.valid_to_ms is None or alias.valid_to_ms > at_ms)
        ),
        key=lambda alias: -1 if alias.valid_from_ms is None else alias.valid_from_ms,
        reverse=True,
    )


def _find_matching_recording_speaker(
    session,
    *,
    recording_id: int,
    recording_speakers: list[RecordingSpeaker],
    value: str,
    source_run_id: int | None,
    segment_start_ms: int | None = None,
    aliases: SpeakerAliases | None = None,
) -> RecordingSpeaker | None:
    """The speaker ``value`` names on a line: by alias, then label, then name.

    A caller resolving many lines passes one ``aliases`` for all of them.
    """
    named = (aliases or SpeakerAliases(only=value)).named(
        session, recording_speakers, value
    )
    speakers_by_id = {speaker.id: speaker for speaker in recording_speakers}
    if segment_start_ms is not None:
        for alias_row in _aliases_at(named, segment_start_ms):
            alias_speaker = speakers_by_id.get(alias_row.recording_speaker_id)
            if alias_speaker is None:
                alias_speaker = session.get(
                    RecordingSpeaker, alias_row.recording_speaker_id
                )
            if alias_speaker is None or alias_speaker.recording_id != recording_id:
                continue
            resolved = _resolve_active_recording_speaker(session, alias_speaker)
            _apply_source_run_provenance(session, resolved, source_run_id)
            return resolved

    for recording_speaker in recording_speakers:
        if recording_speaker.diarization_label == value:
            resolved = _resolve_active_recording_speaker(session, recording_speaker)
            _apply_source_run_provenance(session, resolved, source_run_id)
            return resolved

    for recording_speaker in recording_speakers:
        if matches_speaker_name(recording_speaker.local_name, value):
            resolved = _resolve_active_recording_speaker(session, recording_speaker)
            _apply_source_run_provenance(session, resolved, source_run_id)
            return resolved
        if matches_speaker_name(recording_speaker.name, value):
            resolved = _resolve_active_recording_speaker(session, recording_speaker)
            _apply_source_run_provenance(session, resolved, source_run_id)
            return resolved
        global_speaker = getattr(recording_speaker, "global_speaker", None)
        if global_speaker and matches_speaker_name(global_speaker.name, value):
            resolved = _resolve_active_recording_speaker(session, recording_speaker)
            _apply_source_run_provenance(session, resolved, source_run_id)
            return resolved

    for alias_row in named:
        alias_speaker = speakers_by_id.get(alias_row.recording_speaker_id)
        if alias_speaker is None:
            alias_speaker = session.get(
                RecordingSpeaker, alias_row.recording_speaker_id
            )
        if alias_speaker is None or alias_speaker.recording_id != recording_id:
            continue
        resolved = _resolve_active_recording_speaker(session, alias_speaker)
        _apply_source_run_provenance(session, resolved, source_run_id)
        return resolved

    return None
