"""A process of its own for live transcription, beside the GPU worker's.

The GPU worker runs one task at a time, and each stage of a long recording's
final processing is one call that nothing can interrupt. So one meeting's final
processing used to stop the live transcript of every other for minutes. Where
the card has room for both, the worker now keeps a second process that does the
live work.

- ``fit``      which engines have been measured, what they need, what is free.
- ``board``    the few numbers both processes read and write.
- ``watcher``  the second process: a few megabytes until someone records.
- ``drain``    the same process once it does the live work.
- ``worker``   the GPU worker's side: starting it, handing over, taking back.

Tasks keep their one ``gpu`` queue. The live process reads the upload folders
itself, so a live task that reaches the worker meanwhile returns at once, and a
Compose file, an API or a worker of another version needs to know nothing of it.
"""

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# In the folder of the upload folders: when somebody last started a capture. Not
# the upload folder itself, because a file import makes one too.
CAPTURE_STARTED = ".capture-started"


def announce_capture(upload_folders: Path) -> None:
    """Have the live process get ready while the first chunk is being recorded.

    Without it, that process begins when it finds the chunk.
    """
    try:
        upload_folders.mkdir(parents=True, exist_ok=True)
        (upload_folders / CAPTURE_STARTED).touch()
    except OSError as exc:
        logger.warning("Could not note that a capture started: %s", exc)
