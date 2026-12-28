import logging

logger = logging.getLogger(__name__)

# The browser matches this exact text (`isCaptureClosedError` in
# frontend/src/lib/api/capture.ts) to stand a tab down once its capture has been
# stopped, so change the two together.
UPLOAD_CLOSED_DETAIL = "Recording is no longer accepting capture uploads"
ACTIVE_RECORDING_CONFLICT_MESSAGE = (
    "Handle the existing active recording before starting a new one."
)
CAPTURE_STILL_UPLOADING_DETAIL = (
    "This recording is still in progress and received audio in the last two minutes."
)
CAPTURE_IN_PROGRESS_CONFLICT_MESSAGE = (
    "Another recording is still in progress. Stop it before starting a new one. "
    "If the tab recording it was closed, Nojoin offers to resume or discard it "
    "within two minutes."
)
CAPTURE_SUPERSEDED_CODE = "capture_superseded"
CAPTURE_SUPERSEDED_MESSAGE = (
    "This recording continued elsewhere: another tab or device resumed it."
)
# Both answer a Stop that changed nothing, so neither may promise more than that
# the audio is still there.
CAPTURE_NOT_SAVED_DETAIL = (
    "Nojoin could not save this recording, for example because the server's disk "
    "is full. Its audio is still on the server: stop it again later, or resume it."
)
NO_READABLE_AUDIO_DETAIL = (
    "None of this recording's audio can be read, so there is nothing to process. "
    "Its files stay on the server until you discard the recording."
)
STATUS_UPDATES_CLOSED_DETAIL = "Recording is no longer accepting capture status updates"
UNSUPPORTED_SEGMENT_MEDIA_DETAIL = "Unsupported audio segment format. Use audio/flac, audio/wav, audio/webm, audio/ogg, or audio/mp4 with a matching filename suffix."
SEGMENT_CONTENT_TYPE_SUFFIXES = {
    # Current browser capture sends FLAC. The other types are kept for a tab
    # still running a build from before the FLAC capture path.
    "audio/flac": ".flac",
    "audio/wav": ".wav",
    "audio/webm": ".webm",
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
}
LOSSY_AUDIO_SUFFIXES = frozenset(
    {".mp3", ".m4a", ".aac", ".webm", ".ogg", ".mp4", ".wma", ".opus"}
)
