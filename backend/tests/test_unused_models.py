"""The speech models nothing on the installation loads: listed, sized and deleted.

Each cache is a real tree of sparse files laid out as huggingface_hub and
Whisper leave them, and each check runs against a real config.json and database.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session

from backend import preload_models
from backend.core.single_flight import claim, single_flight
from backend.models.recording import (
    STALLED_CAPTURE_AFTER,
    ClientStatus,
    Recording,
    RecordingStatus,
)
from backend.models.user import User
from backend.services import unused_models
from backend.services.model_preparation import (
    PREPARATION_REQUEST_CLAIM,
    PREPARATION_RUN_CLAIM,
    PREPARATION_RUN_TTL_S,
)
from backend.tests.hf_cache_layout import (
    COMMIT,
    onnx_asr_files,
    share_blob,
    write_hf_repo,
    write_pyannote_embedding,
)
from backend.tests.model_preparation_helpers import settings_client
from backend.tests.sqlite_schemas import RECORDINGS_SCHEMA, USERS_SCHEMA
from backend.utils import model_receipts
from backend.utils.config_manager import ConfigManager
from backend.utils.download_progress import (
    clear_download_progress,
    set_download_progress,
)
from backend.utils.onnx_asr_cache import ONNX_ASR_MODELS
from backend.utils.time import utc_now
from backend.worker.tasks import system

importlib.import_module("backend.models.registry")

MB = 1_000_000
PARAKEET = ONNX_ASR_MODELS["parakeet"]
PARAKEET_REPO = PARAKEET.repo_id
CANARY_REPO = "istupakov/canary-1b-v2-onnx"
ENCODER = "encoder-model.onnx"
INT8_ENCODER = "encoder-model.int8.onnx"
INT8_DECODER = "decoder_joint-model.int8.onnx"


@pytest.fixture
def config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, download_progress_in_memory
) -> ConfigManager:
    """A real config.json that chooses Parakeet, as most installs do now."""
    monkeypatch.setattr(ConfigManager, "_ensure_dirs_exist", lambda self, cfg: None)
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"transcription_backend": "parakeet"}))
    manager = ConfigManager(config_path=str(path))
    monkeypatch.setattr(unused_models, "config_manager", manager)
    return manager


def _choose(config: ConfigManager, **settings: str) -> None:
    Path(config.config_path).write_text(json.dumps(settings))
    config.reload()


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    with engine.begin() as connection:
        connection.execute(text(USERS_SCHEMA))
        connection.execute(text(RECORDINGS_SCHEMA))
    monkeypatch.setattr(unused_models, "get_sync_session", lambda: Session(engine))
    yield engine
    engine.dispose()


@pytest.fixture
def cache(model_cache_env: Path) -> Path:
    """What an install from before 4.1.0 that now uses Parakeet has on disk."""
    hub = model_cache_env / ".cache/huggingface/hub"
    canary = write_hf_repo(hub, CANARY_REPO, {ENCODER: b"canary", "vocab.txt": b"c"})
    _grow(canary, ENCODER, 4757 * MB)
    parakeet = write_hf_repo(
        hub,
        PARAKEET_REPO,
        {**onnx_asr_files("parakeet", None), **onnx_asr_files("parakeet", "int8")},
    )
    _grow(parakeet, "encoder-model.onnx.data", 2400 * MB)
    _grow(parakeet, INT8_ENCODER, 640 * MB)
    write_pyannote_embedding(hub)
    _grow(write_hf_repo(hub, "someone/else", {"model.bin": b"x"}), "model.bin", 9 * MB)
    _whisper_file(model_cache_env, "large-v3-turbo.pt", 1618 * MB)
    _whisper_file(model_cache_env, "my-own.pt", 5 * MB)
    return hub


def _grow(repo: Path, name: str, size: int) -> None:
    os.truncate(repo / "snapshots" / COMMIT / name, size)


def _whisper_file(home: Path, name: str, size: int) -> Path:
    path = home / ".cache/whisper" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    os.truncate(path, size)
    return path


def _listed(owner: User | None = None) -> dict[str, tuple[str, int]]:
    """Each listed id, with its reason and its size in the page's megabytes."""
    models = unused_models.list_unused_models(owner)
    return {m.id: (m.reason, round(m.size_bytes / MB)) for m in models}


def _tree(cache: Path) -> set[str]:
    """Every file under the cache home, apart from huggingface_hub's own locks."""
    home = cache.parent.parent
    return {
        str(path.relative_to(home))
        for path in home.rglob("*")
        if not path.is_dir() and ".locks" not in path.parts
    }


def test_the_unused_models_are_listed_with_their_size(config, cache):
    assert _listed() == {
        "canary": ("retired", 4757),
        "parakeet-int8": ("precision", 640),
        "whisper-turbo": ("engine", 1618),
    }


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        # The Whisper engine: its size stays, and unused Parakeet is one entry.
        (
            {"transcription_backend": "whisper", "whisper_model_size": "turbo"},
            {"canary": "retired", "parakeet": "engine"},
        ),
        (
            {"transcription_backend": "whisper", "whisper_model_size": "large"},
            {"canary": "retired", "parakeet": "engine", "whisper-turbo": "size"},
        ),
        # A model set by hand could name any repo onnx-asr knows.
        (
            {"transcription_backend": "parakeet", "parakeet_model": "nemo-other"},
            {"whisper-turbo": "engine"},
        ),
        (
            {"transcription_backend": "whisper", "whisper_model_size": "my-own"},
            {"canary": "retired", "parakeet": "engine"},
        ),
        (
            {"transcription_backend": "unknown"},
            {"canary": "retired", "parakeet-int8": "precision"},
        ),
    ],
)
def test_only_what_no_choice_loads_is_listed(config, cache, settings, expected):
    _choose(config, **settings)

    assert {key: reason for key, (reason, _) in _listed().items()} == expected


def test_a_choice_still_on_the_owners_account_counts(config, database, cache):
    """The next start moves it into config.json, and it applies from then on."""
    owner = User(username="alice", hashed_password="x", role="owner")
    owner.settings = {"transcription_backend": "whisper"}

    assert set(_listed(owner)) == {"canary", "parakeet-int8"}

    # The worker reads the account itself.
    with Session(database) as session:
        session.add(owner)
        session.commit()
    with pytest.raises(ValueError, match="uses this model now"):
        unused_models.delete_unused_model("whisper-turbo")


@pytest.mark.parametrize("contents", ['{"transcription_backend": "parakeet",}', "[]"])
def test_nothing_is_unused_when_the_settings_cannot_be_read(
    config, database, cache, contents
):
    """The config manager then answers with its defaults, which choose Whisper."""
    before = _tree(cache)
    Path(config.config_path).write_text(contents)

    assert _listed() == {}
    for model_id in ("parakeet", "canary"):
        with pytest.raises(RuntimeError, match="cannot read its settings file"):
            unused_models.delete_unused_model(model_id)
    assert _tree(cache) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read anything")
def test_the_file_counts_while_the_defaults_from_a_failed_read_are_kept(config, cache):
    """A later reload sees the same size and time, and does not read it again."""
    path = Path(config.config_path)
    path.chmod(0o000)
    config.reload(force=True)
    path.chmod(0o600)

    assert "parakeet" not in _listed()


def test_a_model_that_may_be_downloading_is_not_listed(config, cache):
    set_download_progress(0, "Model preparation queued...", stage="queued")

    assert set(_listed()) == {"canary", "parakeet-int8"}


def test_a_download_that_outlasts_its_progress_record_still_counts(
    config, database, cache, monkeypatch
):
    """Whisper was chosen, then Parakeet again, with Whisper still arriving."""
    during = []

    def slow_download(_size):
        clear_download_progress()  # An hour without a word expires it.
        during.append(set(_listed()))
        with pytest.raises(ValueError, match="downloaded or checked"):
            unused_models.delete_unused_model("whisper-turbo")

    monkeypatch.setattr(preload_models, "_prepare_whisper_model", slow_download)
    monkeypatch.setattr(preload_models, "_prepare_pyannote_models", lambda _token: None)
    monkeypatch.setattr(
        preload_models, "request_stale_nemotron_preparation", lambda: None
    )
    preload_models.download_models(
        whisper_model_size="turbo", transcription_backend="whisper"
    )

    assert during == [{"canary", "parakeet-int8"}]
    assert "whisper-turbo" in _listed()


def test_the_model_being_downloaded_cannot_be_deleted_however_long_it_takes(
    cache, monkeypatch, fake_single_flight, fast_renewal
):
    """Two hours in, the claim is still renewed and no progress record is left."""
    arriving = cache.parent.parent / "whisper/large-v3-turbo.pt"

    def delete():
        return system.delete_model_task.run(model_name="whisper", variant="turbo")

    with single_flight(PREPARATION_RUN_CLAIM, ttl_seconds=PREPARATION_RUN_TTL_S):
        fake_single_flight.pass_time(7200)
        assert delete() == {
            "status": "forbidden",
            "message": unused_models.PREPARING_MESSAGE,
        }
        assert arriving.exists()

    assert delete()["status"] == "deleted"
    assert not arriving.exists()


@pytest.mark.parametrize("model", ["nemotron", "forced_aligner", "unused"])
def test_a_model_with_a_guard_of_its_own_need_not_wait_for_the_downloads(
    model, monkeypatch, fake_single_flight
):
    """No preparation writes it without that guard, and one can run for hours."""
    monkeypatch.setattr(
        "backend.preload_models.delete_model", lambda *_args, **_kwargs: True
    )

    with single_flight(PREPARATION_RUN_CLAIM, ttl_seconds=PREPARATION_RUN_TTL_S):
        assert system.delete_model_task.run(model_name=model)["status"] == "deleted"


def test_what_a_killed_worker_left_can_be_cleared_within_a_minute(
    config, cache, fake_single_flight
):
    """Its progress record says "downloading" for an hour, and does not count."""
    partial = write_hf_repo(cache, PARAKEET_REPO, onnx_asr_files("parakeet", None))
    (partial / "snapshots" / COMMIT / ENCODER).unlink()
    assert claim(PREPARATION_RUN_CLAIM, ttl_seconds=PREPARATION_RUN_TTL_S)
    set_download_progress(60, "Preparing Parakeet...", stage="parakeet")

    def delete():
        return system.delete_model_task.run(model_name="parakeet")["status"]

    assert delete() == "forbidden"
    fake_single_flight.advance(60)
    assert delete() == "deleted"
    assert not partial.exists()


def test_a_finished_preparation_lists_its_model_again_at_once(config, cache):
    """The page reads the list once when the end is written, claim still held."""
    with single_flight(PREPARATION_RUN_CLAIM, ttl_seconds=60):
        set_download_progress(100, "Model preparation complete.", status="complete")

        assert "whisper-turbo" in _listed()


def test_what_choosing_it_again_downloads(config, cache):
    """Parakeet's old int8 files are freed with it but no longer downloaded."""
    _choose(config, transcription_backend="whisper", whisper_model_size="large")

    models = unused_models.list_unused_models(None)

    assert [
        (m.id, round((m.download_bytes or 0) / MB), m.status_key) for m in models
    ] == [
        ("canary", 0, None),
        ("parakeet", 2400, "parakeet"),
        ("whisper-turbo", 1618, None),
    ]


def test_a_file_is_counted_once_and_only_when_deleting_frees_it(config, cache):
    """Another snapshot of the repo, another repo, a link and a hard link elsewhere."""
    canary = cache / "models--istupakov--canary-1b-v2-onnx" / "snapshots"
    (canary / "older").mkdir()
    (canary / "older" / ENCODER).symlink_to(os.readlink(canary / COMMIT / ENCODER))
    for repo_id in (PARAKEET_REPO, "someone/mirror"):
        repo = write_hf_repo(cache, repo_id, {INT8_ENCODER: b"int8" * MB})
        share_blob(cache, repo, INT8_ENCODER)
    whisper = cache.parent.parent / "whisper"
    os.link(whisper / "large-v3-turbo.pt", whisper / "kept.pt")
    decoder = cache / PARAKEET.repo_dirname / "snapshots" / COMMIT / INT8_DECODER
    decoder.unlink()
    decoder.symlink_to(whisper / "my-own.pt")

    assert _listed() == {"canary": ("retired", 4757)}


@pytest.mark.parametrize(
    ("model_id", "settings", "gone"),
    [
        ("canary", {}, "huggingface/hub/models--istupakov--canary-1b-v2-onnx/"),
        ("whisper-turbo", {}, "whisper/large-v3-turbo.pt"),
        (
            "parakeet",
            {"transcription_backend": "whisper"},
            "huggingface/hub/models--istupakov--parakeet-tdt-0.6b-v3-onnx/",
        ),
    ],
)
@pytest.mark.usefixtures("database")
def test_deleting_one_takes_its_files_and_nothing_else(
    config, cache, model_id, settings, gone
):
    _choose(config, **{"transcription_backend": "parakeet", **settings})
    before = _tree(cache)

    # Through the entry point the deletion task calls.
    assert preload_models.delete_model("unused", whisper_model_size=model_id) is True

    assert _tree(cache) == {path for path in before if not path.startswith(gone)}
    assert model_id not in _listed()
    assert unused_models.delete_unused_model(model_id) is False


def test_deleting_the_int8_files_leaves_a_working_parakeet(config, database, cache):
    """What another repo, or another file of this one, still needs survives."""
    repo = write_hf_repo(cache, PARAKEET_REPO, {INT8_ENCODER: b"int8" * MB})
    payload = share_blob(cache, repo, INT8_ENCODER)
    sibling = write_hf_repo(cache, "someone/mirror", {INT8_ENCODER: b"int8" * MB})
    share_blob(cache, sibling, INT8_ENCODER)
    decoder = repo / "snapshots" / COMMIT / INT8_DECODER
    (repo / "snapshots/older").mkdir()
    (repo / "snapshots/older/decoder.onnx").symlink_to(os.readlink(decoder))
    receipt = PARAKEET.onnx_asr_id
    model_receipts.record(receipt, model_receipts.describe(repo, ()))

    assert unused_models.delete_unused_model("parakeet-int8") is True

    snapshot = repo / "snapshots" / COMMIT
    assert sorted(path.name for path in snapshot.iterdir()) == sorted(
        onnx_asr_files("parakeet", None)
    )
    assert payload.stat().st_size == 4 * MB
    assert (repo / "snapshots/older/decoder.onnx").is_file()
    status = preload_models.check_model_status(whisper_model_size="turbo")
    assert status["parakeet"]["downloaded"] is True
    assert model_receipts.clear(receipt) is False


def _recording(
    status: RecordingStatus, client: ClientStatus | None = None, **fields
) -> Recording:
    return Recording(
        name="Example",
        audio_path="/x",
        status=status,
        client_status=client,
        user_id=1,
        **fields,
    )


@pytest.mark.parametrize(
    "state",
    [
        (RecordingStatus.QUEUED,),
        (RecordingStatus.PROCESSING,),
        (RecordingStatus.UPLOADING, ClientStatus.RECORDING),
    ],
    ids=["queued", "processing", "captured"],
)
def test_a_model_a_run_may_be_reading_is_kept(config, database, cache, state):
    """A reprocess can pick the engine the settings do not. Canary has no reader."""
    with Session(database) as session:
        session.add(_recording(*state))
        session.commit()

    with pytest.raises(ValueError, match="captured or processed"):
        unused_models.delete_unused_model("whisper-turbo")

    assert "whisper-turbo" in _listed()
    assert unused_models.delete_unused_model("canary") is True


def test_an_abandoned_upload_does_not_hold_a_model(config, database, cache):
    """It stays in UPLOADING for good, with nothing capturing it."""
    capture = (RecordingStatus.UPLOADING, ClientStatus.RECORDING)
    quiet_since = utc_now() - STALLED_CAPTURE_AFTER - timedelta(seconds=1)
    with Session(database) as session:
        session.add(_recording(RecordingStatus.UPLOADING, ClientStatus.UPLOADING))
        session.add(_recording(*capture, last_activity_at=quiet_since))
        session.add(_recording(*capture, is_deleted=True))
        session.add(_recording(RecordingStatus.PROCESSED))
        session.commit()

    assert unused_models.delete_unused_model("whisper-turbo") is True


def test_a_model_chosen_since_the_page_loaded_is_kept(config, database, cache):
    # Written by the API, whose config the worker has not read yet.
    Path(config.config_path).write_text('{"transcription_backend": "whisper"}')

    with pytest.raises(ValueError, match="uses this model now"):
        unused_models.delete_unused_model("whisper-turbo")

    assert (cache.parent.parent / "whisper/large-v3-turbo.pt").exists()


def test_nothing_is_deleted_while_models_are_prepared(config, database, cache):
    """Neither while one runs nor in the moment a request is queueing one."""
    before = _tree(cache)
    with single_flight(PREPARATION_REQUEST_CLAIM, ttl_seconds=60):
        with pytest.raises(ValueError, match="downloaded or checked"):
            unused_models.delete_unused_model("canary")
    set_download_progress(0, "Model preparation queued...", stage="queued")
    with pytest.raises(ValueError, match="downloaded or checked"):
        unused_models.delete_unused_model("canary")

    assert _tree(cache) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read and write anywhere")
@pytest.mark.parametrize(
    ("model_id", "folder", "mode", "reason"),
    [
        # As after an upgrade from a version whose containers ran as root.
        ("canary", "models--istupakov--canary-1b-v2-onnx/blobs", 0o555, "not write"),
        # Whether another repo needs the same weights cannot be told.
        ("parakeet-int8", "models--someone--else/snapshots", 0o000, "not be read"),
    ],
)
@pytest.mark.usefixtures("config", "database")
def test_a_cache_the_worker_cannot_use_loses_nothing(
    cache, model_id, folder, mode, reason
):
    before = _tree(cache)
    (cache / folder).chmod(mode)
    try:
        with pytest.raises(RuntimeError, match=reason):
            unused_models.delete_unused_model(model_id)
    finally:
        (cache / folder).chmod(0o755)

    assert _tree(cache) == before


def test_files_left_after_a_deletion_are_reported(config, database, cache, monkeypatch):
    """huggingface_hub logs a file it could not remove and carries on."""
    monkeypatch.setattr(unused_models, "delete_hub_files", lambda repo, names: None)

    with pytest.raises(RuntimeError, match="Not all of the model's files"):
        unused_models.delete_unused_model("parakeet-int8")


@pytest.mark.parametrize(
    ("model_id", "entry"),
    [
        ("canary", "huggingface/hub/models--istupakov--canary-1b-v2-onnx"),
        ("whisper-turbo", "whisper/large-v3-turbo.pt"),
    ],
)
@pytest.mark.usefixtures("config", "database")
def test_a_link_in_place_of_a_model_is_neither_listed_nor_followed(
    cache, tmp_path, model_id, entry
):
    path = cache.parent.parent / entry
    path.rename(tmp_path / "elsewhere")
    path.symlink_to(tmp_path / "elsewhere")

    assert model_id not in _listed()
    assert unused_models.delete_unused_model(model_id) is False
    assert (tmp_path / "elsewhere").exists()


def test_an_administrator_reads_the_list_over_http(config, cache):
    async def read():
        async with settings_client() as client:
            return await client.get("/system/models/unused")

    response = asyncio.run(read())

    assert response.status_code == 200
    canary, *_others = response.json()
    assert canary.pop("size_bytes") // MB == 4757
    assert canary == {
        "id": "canary",
        "label": "Canary",
        "reason": "retired",
        "download_bytes": None,
        "status_key": None,
    }
