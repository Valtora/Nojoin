"""Limits and shared names for importing several files as a batch (#993).

A batch makes one recording per file through the ordinary chunked import, or
joins its files in order into one recording (``join_imported_files_task``).
The web app holds the same limits in ``frontend/src/lib/importBatch.ts``, and
``backend/tests/test_import_batch_limits.py`` fails when the two differ.
"""

from __future__ import annotations

from backend.utils.import_audio import KEEPING_AUDIO_FAILED_STEP, KEEPING_AUDIO_STEP

# At most this many files in one batch.
MAX_IMPORT_BATCH_FILES = 20

# At most this many bytes in one batch, all files together: 5 GB, about twenty
# uploads at the single-request import's 250 MB limit
# (UPLOAD_LIMIT_LEGACY_RECORDING), one for each file a batch may hold. A
# chunked import of one file has no size limit of its own, so no file is
# refused for its size alone: what one user may store in all is not limited
# either, and every part must leave DOCUMENT_DISK_HEADROOM_BYTES free. A batch
# cannot pass this in total. It bounds
# the disk a join holds at once: the parts as they arrive, each file put back
# together while it is read, and the joined audio.
MAX_IMPORT_BATCH_BYTES = 5 * 1024 * 1024 * 1024

# At most this many bytes in one part of an import or of a backup being
# restored: half as much again as the 10 MB the web app sends, and under the
# 16 MB the bundled nginx passes on for these routes.
MAX_UPLOAD_PART_BYTES = 15 * 1024 * 1024

# A file is sent in parts of the chunked import's size (10 MB in the web app),
# so this is far past any real file; it only bounds what one request declares.
MAX_IMPORT_FILE_PARTS = 100_000

# The step a QUEUED joined import shows until ``join_imported_files_task`` has
# joined its files and handed it to ``keep_imported_audio_task``.
JOINING_FILES_STEP = "Joining files..."
JOINING_FILES_FAILED_STEP = (
    "The server failed while joining these files, for example because its disk "
    "is full. Nojoin kept them: retry processing to try again."
)

# The steps of an import whose audio is still being prepared on the CPU lane.
# The GPU worker's startup sweep leaves them to the CPU worker's own.
IMPORT_PREPARATION_STEPS = frozenset({KEEPING_AUDIO_STEP, JOINING_FILES_STEP})

# The reason a failed import shows when the server was at fault, with the step a
# retry starts again and its task. Processing comes only after that: until then
# the upload may hold video, or be parts nobody has joined.
RETRIED_IMPORT_STEPS = {
    KEEPING_AUDIO_FAILED_STEP: (
        KEEPING_AUDIO_STEP,
        "backend.worker.tasks.keep_imported_audio_task",
    ),
    JOINING_FILES_FAILED_STEP: (
        JOINING_FILES_STEP,
        "backend.worker.tasks.join_imported_files_task",
    ),
}

# Why a file of a joined import was left out when its parts did not all arrive.
FILE_NOT_UPLOADED_DETAIL = "This file did not finish uploading, so it was left out."

# A batch, or any import, carries at most this many tags, each at most this
# long once trimmed.
MAX_IMPORT_TAGS = 20
MAX_IMPORT_TAG_LENGTH = 100


def part_file_name(sequence: int) -> str:
    """The name the chunked import's segment route stores a part under."""
    return f"{int(sequence)}.part"


def normalize_import_tags(names: list[str] | None) -> list[str]:
    """Trimmed, blank names dropped, each name once, in the order given.

    Raises ValueError for more than ``MAX_IMPORT_TAGS`` names or one longer
    than ``MAX_IMPORT_TAG_LENGTH``.
    """
    kept: list[str] = []
    for raw in names or []:
        name = raw.strip()
        if not name or name in kept:
            continue
        if len(name) > MAX_IMPORT_TAG_LENGTH:
            raise ValueError(
                f"A tag can be at most {MAX_IMPORT_TAG_LENGTH} characters long."
            )
        kept.append(name)
    if len(kept) > MAX_IMPORT_TAGS:
        raise ValueError(f"An import can carry at most {MAX_IMPORT_TAGS} tags.")
    return kept
