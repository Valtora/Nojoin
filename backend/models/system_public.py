"""Model-download response contract, mirrored in frontend/src/types/index.ts."""

from typing import Literal

from pydantic import BaseModel

ModelPreparationState = Literal[
    "absent", "downloading", "ready", "failed", "retry_wait"
]


class ModelStatusInfo(BaseModel):
    downloaded: bool
    path: str | None
    checked_paths: list[str]
    source: Literal["bundled", "cache", "external"] | None = None
    partial: bool | None = None
    verification_state: Literal["missing", "partial", "verified", "invalid"] | None = (
        None
    )
    revision: str | None = None
    manifest_sha256: str | None = None
    verification_error: str | None = None
    state: ModelPreparationState | None = None
    size_bytes: int | None = None
    unused_reason: str | None = None


class UnusedModelInfo(BaseModel):
    """A speech model on disk that nothing on this installation loads."""

    id: str
    label: str
    # retired: its engine was removed. precision: no device loads these weights.
    # engine: transcription uses another engine. size: it uses another size.
    reason: Literal["retired", "precision", "engine", "size"]
    # What deleting it frees: a file something else still links to is left out.
    size_bytes: int
    # What choosing it again would download. None when that is not known, or
    # when nothing can choose it.
    download_bytes: int | None = None
    # The entry of the model status that reports the same files, if one does.
    status_key: str | None = None
