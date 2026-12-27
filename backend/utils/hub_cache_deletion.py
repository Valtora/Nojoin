"""Deleting from the Hugging Face hub cache without touching another repo.

Only the worker calls these: huggingface_hub is imported inside, because the
API image does not install it.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import shutil
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from huggingface_hub import DeleteCacheStrategy

logger = logging.getLogger(__name__)


def _deletion_plan(repo_dir: str, names: tuple[str, ...]) -> DeleteCacheStrategy | None:
    """The removal of the repo's cached files that match ``names``, or None for none.

    The files are chosen from this repo alone. ``delete_revisions`` would be
    shorter, but it takes commit hashes, not a repo, and removes each hash from
    the first repo it comes across holding it, in no fixed order. When another
    repo holds the same commit (a mirror), only one of the two loses that
    snapshot, and it can be the mirror instead of this repo.

    Raises OSError or UnicodeError when any repo in the cache cannot be read,
    since scan_cache_dir reads them all.
    """
    from huggingface_hub import scan_cache_dir

    def inside_repo(path: os.PathLike[str]) -> bool:
        real = os.path.realpath(path)
        return os.path.commonpath([real, repo_dir]) == repo_dir

    cache_info = scan_cache_dir(cache_dir=os.path.dirname(repo_dir))
    # delete_files unlinks each snapshot entry and removes the first place
    # its symlink points (blob_path), wherever that is. A snapshot entry,
    # or a whole snapshot directory, linked to files outside the repo
    # (weights kept on another disk, another repo's blob) would take those
    # files with it. Both removals act on the entry in its real parent
    # directory without following the entry itself, so a file is handed
    # over only when both parents resolve inside the repo. That leaves out
    # every other repo's files too.
    files = [
        file
        for repo in cache_info.repos
        for revision in repo.revisions
        for file in revision.files
        if any(fnmatch.fnmatchcase(file.file_name, name) for name in names)
        and inside_repo(file.file_path.parent)
        and inside_repo(file.blob_path.parent)
    ]
    return cache_info.delete_files(*files) if files else None


def delete_hub_files(repo_dir: str, names: tuple[str, ...]) -> None:
    """Delete the files matching ``names`` from one repo and leave the rest of it.

    ``names`` are glob patterns for file names. A weight file that another file
    of the repo, or another repo, still links to is kept. Without
    huggingface_hub's plan there is no telling which those are, so nothing is
    deleted when the cache cannot be read.
    """
    try:
        strategy = _deletion_plan(repo_dir, names)
    except (OSError, UnicodeError) as e:
        raise RuntimeError(
            f"Part of the model cache could not be read, so nothing was deleted: {e}"
        ) from e
    if strategy is not None:
        strategy.execute()


def delete_hub_repo(repo_dir: str) -> None:
    """Delete one repo from its hub cache, with the weights only it links to.

    ``repo_dir`` is the repo's real path. huggingface_hub keeps a file
    downloaded through Xet once per cache, in ``<hub cache>/blobs/<xx>/<hash>``,
    and makes the repo's own ``blobs/<etag>`` a symlink to it, so a second repo
    with the same file links to the same copy. Removing the repo directory
    leaves that copy on disk, and a later download links it back without
    fetching anything. huggingface_hub's cache deletion unlinks the repo's
    files and frees each copy that no other repo still links to; the rest of
    the repo directory is then removed.

    A repo huggingface_hub cannot list is only removed as a directory: a
    download cut off before its first file started, which has no snapshots
    directory yet, or a repo left inconsistent, such as a snapshot link to a
    blob that is gone. Unfinished files are in the repo's own ``blobs/``. A
    finished file such a repo shared stays in the cache until ``hf cache
    prune`` collects it. So is any repo when another repo in the cache cannot
    be read, and ``hf cache prune`` fails on that repo too until it is fixed.
    """
    # An unrelated repo that cannot be read (root-owned files left by a sudo
    # run in a personal cache, or a ref torn into bytes that are not text)
    # would otherwise make every model undeletable. Nothing is deleted until
    # the plan is made, so catching here cannot hide a partial deletion. Files
    # the plan leaves out are links that rmtree below unlinks without following.
    try:
        strategy = _deletion_plan(repo_dir, ("*",))
    except (OSError, UnicodeError) as e:
        logger.warning(
            f"Could not read the hub cache to delete {repo_dir} ({e}). Removing it "
            "as a directory only: a file it shared with another repo stays on "
            "disk. `hf cache prune` fails on the same unreadable repo, so fix it "
            "(usually its permissions) first, then run `hf cache prune`."
        )
        strategy = None
    if strategy is not None:
        strategy.execute()
    # Refs, snapshot directories and unfinished downloads are left by
    # delete_files. huggingface_hub also logs a repo path it could not remove
    # and carries on; removing what is left here raises instead, so a failure
    # inside the repo reaches the UI. A shared copy it could not free (a lock
    # or a store directory it may not write) is logged only at debug level and
    # stays until `hf cache prune`: execute() discards the sweep's result, so
    # there is nothing here to report it from.
    shutil.rmtree(repo_dir)
