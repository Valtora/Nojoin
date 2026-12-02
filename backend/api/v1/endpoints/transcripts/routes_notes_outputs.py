"""Additional notes sets, with independent generation claims and edit revisions."""

from fastapi import Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.api.deps import get_current_user, get_db
from backend.api.params import RowId
from backend.core.task_dispatch import dispatch_task_best_effort
from backend.models.notes_output import NotesOutput
from backend.models.notes_output_public import NotesOutputRead, notes_output_state
from backend.models.notes_public import CancelNotesRequest, GenerateNotesResponse
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.services.recording_access import (
    Access,
    RecordingGrant,
    require_recording,
    resolve_grant,
)
from backend.utils.generation_claim import (
    NOTES_RUN,
    claim_generation,
    generation_active,
)
from backend.utils.generation_run import lock_row, retire_row, row_run_predicate
from backend.utils.llm_config import resolve_llm_config_async
from backend.utils.notes_revision import NOTES_CONFLICT_CODE, notes_revision
from backend.utils.notes_templates import (
    ResolvedNotesTemplate,
    resolve_notes_template_async,
)

from .helpers import NotesUpdate, _get_owned_recording
from .router import router

ALREADY_GENERATING_MESSAGE = "Meeting notes are already generating."


class NotesGenerationRequest(BaseModel):
    notes_template_id: RowId | None = None
    create_output: bool = False
    output_id: RowId | None = None

    @property
    def is_output(self) -> bool:
        return self.create_output or self.output_id is not None


class NotesOutputPath(BaseModel):
    recording_id: str
    output_id: RowId


async def _locked_output(
    db: AsyncSession, recording_id: int, output_id: int
) -> NotesOutput:
    output = await db.run_sync(
        lambda session: lock_row(session, NotesOutput, recording_id, output_id)
    )
    if output is None:
        raise HTTPException(status_code=404, detail="Notes set not found")
    return output


def _refuse_active_output(output: NotesOutput) -> None:
    if generation_active(output.notes_status, output.updated_at):
        raise HTTPException(status_code=409, detail=ALREADY_GENERATING_MESSAGE)


async def _new_output(
    db: AsyncSession,
    transcript: Transcript,
    user: User,
    template_id: int | None,
) -> NotesOutput:
    if template_id is None:
        raise HTTPException(
            status_code=400, detail="Choose a notes template for the new set."
        )
    template: ResolvedNotesTemplate = await resolve_notes_template_async(
        db, user.settings or {}, user_id=user.id, explicit_template_id=template_id
    )
    if template.template_id != template_id:
        raise HTTPException(status_code=404, detail="Notes template not found")
    result = await db.execute(
        select(NotesOutput.notes_template_id).where(
            NotesOutput.recording_id == transcript.recording_id
        )
    )
    used = set(result.scalars())
    if transcript.notes:
        used.add(transcript.notes_template_id)
    if template.template_id in used:
        raise HTTPException(
            status_code=409,
            detail="This meeting already has a set from that template; "
            "regenerate that set instead.",
        )
    return NotesOutput(
        recording_id=transcript.recording_id,
        name=template.name,
        notes_template_id=template.template_id,
        notes_template_sections=template.sections,
    )


async def generate_output(
    db: AsyncSession,
    transcript: Transcript,
    user: User,
    request: NotesGenerationRequest,
) -> GenerateNotesResponse:
    """Claim only the selected set; the caller holds the transcript's lock."""
    output_id = request.output_id
    if output_id is not None and (
        request.create_output or request.notes_template_id is not None
    ):
        raise HTTPException(
            status_code=400,
            detail="An existing set reruns its own structure; "
            "choose a structure only for a new set.",
        )
    output = (
        await _locked_output(db, transcript.recording_id, output_id)
        if output_id is not None
        else await _new_output(db, transcript, user, request.notes_template_id)
    )
    _refuse_active_output(output)
    config = await resolve_llm_config_async(db, user.settings or {}, user_id=user.id)
    missing = config.missing_configuration_message()
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"{missing}. Configure an AI provider and model in Settings.",
        )
    claim_generation(output, NOTES_RUN)
    db.add(output)
    await db.flush()
    state = notes_output_state(output)
    recording_id, requester_id = transcript.recording_id, user.id
    await db.commit()
    task = await dispatch_task_best_effort(
        "backend.worker.tasks.generate_notes_output_task",
        args=[recording_id, state.id, requester_id, str(state.notes_run_id)],
        context=f"notes set {state.id}",
    )
    if task is None:
        state = await _failed_dispatch(db, state)
        return _generation_response(state)
    from backend.models.task import register_task_ownership

    await register_task_ownership(db, task.id, requester_id)
    return _generation_response(state)


def _generation_response(state: NotesOutputRead) -> GenerateNotesResponse:
    return GenerateNotesResponse(
        notes_status=state.notes_status,
        notes_run_id=state.notes_run_id,
        notes_progress=state.notes_progress,
        notes=state.notes,
        notes_revision=state.notes_revision,
        error_message=state.error_message,
        output=state,
    )


async def _failed_dispatch(
    db: AsyncSession, claimed: NotesOutputRead
) -> NotesOutputRead:
    """Fail only the dispatched UUID; Cancel or a newer claim keeps its state."""
    output = await db.run_sync(
        lambda session: lock_row(
            session,
            NotesOutput,
            claimed.recording_id,
            claimed.id,
            predicate=row_run_predicate(
                NotesOutput,
                claimed.recording_id,
                claimed.notes_run_id,
                NOTES_RUN,
                row_id=claimed.id,
            ),
        )
    )
    if output is not None:
        retire_row(output, NOTES_RUN)
        output.notes_status = "error"
        output.set_notes_error_message("Notes could not be started. Try again.")
        db.add(output)
    else:
        output = await _locked_output(db, claimed.recording_id, claimed.id)
    state = notes_output_state(output)
    await db.commit()
    return state


@router.get("/{recording_id}/notes/outputs", response_model=list[NotesOutputRead])
async def list_notes_outputs(
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
) -> list[NotesOutputRead]:
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    result = await db.execute(
        select(NotesOutput)
        .where(NotesOutput.recording_id == grant.recording.id)
        .order_by(NotesOutput.id)
    )
    return [notes_output_state(output) for output in result.scalars()]


@router.put("/{recording_id}/notes/outputs/{output_id}", response_model=NotesOutputRead)
async def update_notes_output(
    update: NotesUpdate,
    path: NotesOutputPath = Depends(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
) -> NotesOutputRead:
    grant = await resolve_grant(
        grant, db, path.recording_id, current_user, owned=_get_owned_recording
    )
    output = await _locked_output(db, grant.recording.id, path.output_id)
    _refuse_active_output(output)
    if output.notes_status == "generating":
        retire_row(output, NOTES_RUN)
    if update.base_revision is not None and update.base_revision != notes_revision(
        output.notes
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": NOTES_CONFLICT_CODE,
                "message": "The notes changed since you started editing.",
                "notes": output.notes,
                "notes_revision": notes_revision(output.notes),
            },
        )
    output.notes = update.notes
    db.add(output)
    await db.commit()
    await db.refresh(output)
    return notes_output_state(output)


@router.delete("/{recording_id}/notes/outputs/{output_id}", status_code=204)
async def delete_notes_output(
    recording_id: str,
    output_id: RowId,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
) -> None:
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    output = await _locked_output(db, grant.recording.id, output_id)
    _refuse_active_output(output)
    await db.delete(output)
    await db.commit()


@router.post(
    "/{recording_id}/notes/outputs/{output_id}/cancel", response_model=NotesOutputRead
)
async def cancel_notes_output(
    request: CancelNotesRequest,
    path: NotesOutputPath = Depends(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
) -> NotesOutputRead:
    grant = await resolve_grant(
        grant, db, path.recording_id, current_user, owned=_get_owned_recording
    )
    predicate = row_run_predicate(
        NotesOutput,
        grant.recording.id,
        request.notes_run_id,
        NOTES_RUN,
        row_id=path.output_id,
    )
    output = await db.run_sync(
        lambda session: lock_row(
            session,
            NotesOutput,
            grant.recording.id,
            path.output_id,
            predicate=predicate,
        )
    )
    if output is not None:
        retire_row(output, NOTES_RUN)
        db.add(output)
    else:
        output = await _locked_output(db, grant.recording.id, path.output_id)
        if generation_active(output.notes_status, output.updated_at):
            raise HTTPException(
                status_code=409,
                detail=notes_output_state(output).model_dump(mode="json"),
            )
    response = notes_output_state(output)
    await db.commit()
    return response
