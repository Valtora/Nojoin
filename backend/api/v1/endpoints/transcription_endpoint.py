"""Test connection for the transcription endpoint (#1086, #1150).

Runs in the API on a worker thread, as the AI providers' Test connection does
(``setup.validate_llm``), rather than as a Celery task: the final pass's GPU lane
can be busy with an hour-long meeting, and an administrator waiting on the
settings page should not queue behind it. The call is bounded and small: one
request of a second of silence to the saved provider, a 30 s read timeout, and
at most one more request when an OpenAI-compatible service refuses
``timestamp_granularities`` (``endpoint_engine.probe_endpoint``). No
recording's audio is sent.
"""

import asyncio
import logging

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from backend.api.deps import get_current_admin_user
from backend.models.user import User
from backend.utils.config_manager import config_manager

router = APIRouter()
logger = logging.getLogger(__name__)


class TranscriptionEndpointCheckRead(BaseModel):
    ok: bool
    message: str
    # True: the answer had word timings. False: the endpoint refused to give
    # them. None: it did not say either way.
    word_timestamps: bool | None = None


@router.post("/test", response_model=TranscriptionEndpointCheckRead)
async def check_transcription_endpoint(
    current_user: User = Depends(get_current_admin_user),
) -> TranscriptionEndpointCheckRead:
    """Send a second of silence to the saved provider and say what came back.

    Tests the saved provider's settings with its key from .env, whether or not
    the endpoint is turned on, so an administrator can test it first. A
    missing key is reported by its variable's name.
    """
    del current_user
    from backend.processing.engines.endpoint_engine import probe_endpoint

    config_manager.reload()
    result = await asyncio.to_thread(probe_endpoint, config_manager.get_all())
    logger.info("Transcription endpoint test finished: ok=%s.", result["ok"])
    return TranscriptionEndpointCheckRead(**result)
