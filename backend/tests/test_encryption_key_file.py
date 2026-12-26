"""The encryption key file: made once for every process, and never replaced."""

import errno
import math
import multiprocessing
import os
import stat
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.core import encryption
from backend.utils import key_file

PROCESSES = 6
ROUNDS = 30

_start = None


def _no_hard_links(*_args, **_kwargs) -> None:
    raise OSError(errno.EPERM, "Operation not permitted")


@pytest.fixture
def data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.delenv("DATA_ENCRYPTION_KEY", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        encryption, "path_manager", SimpleNamespace(user_data_directory=tmp_path)
    )
    return tmp_path


def _keep_start(start) -> None:
    global _start
    _start = start


def _first_uses(directory: str, hard_links: bool) -> list[str]:
    """In a process of its own, be among the first to need each round's key."""
    os.environ.pop("DATA_ENCRYPTION_KEY", None)
    os.environ["HOME"] = directory
    if not hard_links:
        os.link = _no_hard_links
        # However long a busy machine stalls the process that has the claim.
        key_file.CLAIM_WAIT_SECONDS = math.inf
    seeds = []
    for number in range(ROUNDS):
        encryption.path_manager = SimpleNamespace(
            user_data_directory=Path(directory) / str(number)
        )
        _start.wait(timeout=60)
        seeds.append(encryption._get_encryption_seed())
    return seeds


@pytest.mark.parametrize("hard_links", [True, False], ids=["links", "no-links"])
def test_processes_that_need_the_first_key_together_get_the_same_one(
    tmp_path: Path, hard_links: bool
) -> None:
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(
        PROCESSES,
        mp_context=context,
        initializer=_keep_start,
        initargs=(context.Barrier(PROCESSES),),
    ) as pool:
        uses = [
            pool.submit(_first_uses, str(tmp_path), hard_links)
            for _ in range(PROCESSES)
        ]
        by_process = [use.result() for use in uses]

    for number, seeds in enumerate(zip(*by_process, strict=True)):
        directory = tmp_path / str(number)
        file = directory / ".data_encryption_key"
        assert set(seeds) == {file.read_text(encoding="utf-8")}
        assert len(seeds[0]) == 64
        assert stat.S_IMODE(file.stat().st_mode) == 0o600
        # No unfinished copy or claim stays behind.
        assert list(directory.iterdir()) == [file]


@pytest.mark.parametrize("content", [b"", b" \n", b"\xff\xfe"])
def test_a_key_file_without_a_key_is_refused_and_left_alone(
    data_dir: Path, caplog: pytest.LogCaptureFixture, content: bytes
) -> None:
    file = data_dir / ".data_encryption_key"
    file.write_text("the first key", encoding="utf-8")
    stored = encryption.encrypt_secret("calendar-token")
    file.write_bytes(content)

    # Not a ValueError, which callers answer by discarding the secret.
    for use in (encryption.encrypt_secret, encryption.decrypt_secret):
        with pytest.raises(encryption.EncryptionKeyUnavailableError) as refused:
            use(stored)
        assert str(refused.value).startswith(f"The encryption key file {file} is")
        # However the caller answers it, the log names the file.
        assert caplog.messages.pop() == str(refused.value)
    assert file.read_bytes() == content


def test_a_legacy_key_is_taken_over_but_never_replaces_a_key(data_dir: Path) -> None:
    legacy = data_dir / "home" / "Documents" / "Nojoin" / ".data_encryption_key"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("legacy key\n", encoding="utf-8")

    assert encryption._get_encryption_seed() == "legacy key"
    assert legacy.with_name(".data_encryption_key.migrated").exists()

    legacy.write_text("another key", encoding="utf-8")
    assert encryption._get_encryption_seed() == "legacy key"
    assert (data_dir / ".data_encryption_key").read_text() == "legacy key"


def test_a_link_that_fails_on_a_filesystem_with_hard_links_makes_no_key(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails_here_only(*_args, **_kwargs) -> None:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "link", fails_here_only)

    with pytest.raises(encryption.EncryptionKeyUnavailableError, match="Input/output"):
        encryption.encrypt_secret("calendar-token")
    assert list(data_dir.iterdir()) == []


def test_a_claim_left_by_a_stopped_process_is_named_and_waited_for_once(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "link", _no_hard_links)
    monkeypatch.setattr(key_file, "CLAIM_WAIT_SECONDS", 0)
    claim = data_dir / ".data_encryption_key.claim"
    claim.touch()

    with pytest.raises(encryption.EncryptionKeyUnavailableError, match=str(claim)):
        encryption.encrypt_secret("calendar-token")

    monkeypatch.setattr(key_file, "CLAIM_WAIT_SECONDS", math.inf)
    monkeypatch.setattr(key_file.time, "sleep", lambda _: pytest.fail("waited again"))
    with pytest.raises(encryption.EncryptionKeyUnavailableError, match=str(claim)):
        encryption.encrypt_secret("calendar-token")
    assert not (data_dir / ".data_encryption_key").exists()
