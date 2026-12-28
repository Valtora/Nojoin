"""Live transcription in a process of its own beside the GPU worker (4.4.0).

One meeting's final processing used to stop every other meeting's live
transcript, because the GPU worker runs one call at a time. These tests cover
who does the live work, what happens when either process ends, and the memory
each keeps for the other. ``live_gpu_probe`` is the real second process with a
made-up card and no models.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from celery.canvas import Signature
from celery.concurrency.prefork import TaskPool as PreforkPool
from celery.concurrency.solo import TaskPool as SoloPool
from celery.exceptions import Ignore

import backend.celery_app as celery_app_module
from backend.live_gpu import (
    CAPTURE_STARTED,
    announce_capture,
    drain,
    fit,
    watcher,
    worker,
)
from backend.live_gpu.board import LIVE_PROCESS, OPEN, WORKER, Board
from backend.processing import live_drain_lock, live_transcribe
from backend.processing.live_state import read_live_state, write_live_state
from backend.utils.transcription_endpoint import ENABLED_KEY
from backend.worker.tasks import live_handover

PARAKEET = {
    "transcription_backend": "parakeet",
    "parakeet_model": "parakeet-tdt-0.6b-v3",
}
ENGINE = fit.engine_of(PARAKEET)
WHISPER = {"transcription_backend": "whisper", "whisper_model_size": "turbo"}
BOTH_MIB = fit.LIVE_MIB[ENGINE] + fit.FINAL_MIB[ENGINE]
RAM_MIB = fit.LIVE_RAM_MIB[ENGINE] + fit.final_ram_mib(ENGINE)
CAPTURE = 7


def _until[T](true: Callable[[], T], seconds: float = 20.0) -> T:
    end = time.monotonic() + seconds
    while not (result := true()):
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.01)
    return result


# -- two processes or one ------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "final_mib", "free_mib", "ram_mib", "two"),
    [
        (PARAKEET, fit.FINAL_MIB[ENGINE], BOTH_MIB, RAM_MIB, True),
        (PARAKEET, fit.FINAL_MIB[ENGINE], BOTH_MIB - 1, RAM_MIB, False),
        (PARAKEET, fit.FINAL_MIB[ENGINE], BOTH_MIB, RAM_MIB - 1, False),
        (PARAKEET, fit.FINAL_MIB[ENGINE], BOTH_MIB, None, False),
        (PARAKEET, fit.FINAL_MIB[ENGINE], None, RAM_MIB, False),
        (PARAKEET, None, 99_999, RAM_MIB, False),
        (WHISPER, fit.FINAL_MIB[fit.engine_of(WHISPER)], 6144, 99_999, False),
        (WHISPER, fit.FINAL_MIB[fit.engine_of(WHISPER)], 7726 - 1200, 99_999, True),
        ({**PARAKEET, "processing_device": "cpu"}, 1, 99_999, RAM_MIB, False),
        ({**PARAKEET, "parakeet_model": "another"}, 1, 99_999, RAM_MIB, False),
    ],
    ids=[
        "room",
        "card full",
        "host full",
        "host unread",
        "card unread",
        "final engine unmeasured",
        "Whisper on an empty 6 GB card",
        "Whisper on an 8 GB card with a desktop",
        "processing on the CPU",
        "live engine unmeasured",
    ],
)
def test_two_processes_only_where_both_were_measured_to_fit(
    config, final_mib, free_mib, ram_mib, two
) -> None:
    verdict = fit.fits(
        config, final_mib, free_mib, fit.final_ram_mib(ENGINE), lambda: ram_mib
    )
    assert verdict.two is two


def test_free_memory_is_the_containers_when_its_limit_is_nearer(tmp_path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 64000000 kB\nMemAvailable: 32768000 kB\n")
    assert fit.read_free_ram_mib(meminfo, tmp_path) == 32000

    (tmp_path / "memory.max").write_text(f"{8 * 2**30}\n")
    (tmp_path / "memory.current").write_text(f"{5 * 2**30}\n")
    (tmp_path / "memory.stat").write_text(f"anon 1\ninactive_file {2**30}\n")
    assert fit.read_free_ram_mib(meminfo, tmp_path) == 4096


@pytest.mark.parametrize(
    ("engine", "minutes", "measured"),
    [
        (ENGINE, 90, 5813),
        (ENGINE, 150, 9397),
        (ENGINE, 30, 2813),
        (("whisper", "turbo"), 1, 4084),
        (None, 1, 2070 + 3789),
    ],
    ids=[
        "90 minutes",
        "150 minutes",
        "half an hour",
        "loading Whisper",
        "loading the word aligner",
    ],
)
def test_a_pass_is_given_the_host_memory_it_took(engine, minutes, measured) -> None:
    assert measured + 500 < fit.final_ram_mib(engine, minutes * 60) < measured + 700


def test_a_process_still_takes_only_what_it_does_not_hold(tmp_path) -> None:
    assert fit.left_to_take(10**6, os.getpid()) < 10**6
    assert fit.left_to_take(1, os.getpid()) == 0
    assert fit.left_to_take(5000, 2**22 + 1) == 5000  # no such process


@pytest.mark.parametrize(
    ("free_now", "running", "two"),
    [
        (BOTH_MIB, None, True),
        # Halfway through a pass that has its memory already.
        (fit.LIVE_MIB[ENGINE], (fit.FINAL_MIB[ENGINE], BOTH_MIB), True),
        (fit.LIVE_MIB[ENGINE] - 1, (fit.FINAL_MIB[ENGINE], BOTH_MIB), False),
        # The pass took what the live process would need.
        (fit.LIVE_MIB[ENGINE], (fit.FINAL_MIB[ENGINE], BOTH_MIB - 1), False),
        (fit.LIVE_MIB[ENGINE], (None, BOTH_MIB), False),
    ],
)
def test_a_meeting_that_starts_during_a_pass_leaves_the_pass_its_memory(
    monkeypatch, free_now, running, two
) -> None:
    monkeypatch.setattr(watcher.config_manager, "get_all", lambda: dict(PARAKEET))
    monkeypatch.setattr(watcher, "read_free_gpu_mib", lambda: free_now)
    monkeypatch.setattr(watcher, "model_on_disk", lambda _config: True)
    monkeypatch.setattr(
        watcher, "fits", lambda *a: fit.fits(*a, read_ram=lambda: RAM_MIB)
    )
    board = Board()
    if running is not None:
        board.begin_pass(*running, fit.final_ram_mib(ENGINE))

    assert watcher.decide(board).two is two
    assert board.loaded is two


@pytest.mark.parametrize(
    ("endpoint", "short_mib", "two"),
    [(False, 0, False), (True, 0, True), (True, 1, False)],
    ids=["an engine here", "an endpoint", "too little for its word aligner"],
)
def test_the_room_kept_is_that_of_the_way_final_passes_transcribe(
    monkeypatch, endpoint, short_mib, two
) -> None:
    config = {**PARAKEET, ENABLED_KEY: endpoint}
    monkeypatch.setattr(watcher.config_manager, "get_all", lambda: config)
    # Without an engine a pass takes less of the card, and more of the host.
    monkeypatch.setitem(fit.FINAL_RAM_MIB_AT_LEAST, None, 7000)
    card = fit.LIVE_MIB[ENGINE] + fit.FINAL_WITHOUT_ENGINE_MIB
    ram = fit.LIVE_RAM_MIB[ENGINE] + 7000 - short_mib
    monkeypatch.setattr(watcher, "read_free_gpu_mib", lambda: card)
    monkeypatch.setattr(watcher, "left_to_take", lambda mib, _pid: mib)
    monkeypatch.setattr(watcher, "model_on_disk", lambda _config: True)
    monkeypatch.setattr(watcher, "fits", lambda *a: fit.fits(*a, read_ram=lambda: ram))
    assert watcher.decide(Board()).two is two


def test_the_first_decision_does_not_stand_when_something_it_rests_on_changes(
    monkeypatch,
) -> None:
    monkeypatch.setattr(watcher.config_manager, "get_all", lambda: dict(PARAKEET))
    monkeypatch.setattr(watcher, "read_free_gpu_mib", lambda: BOTH_MIB)
    monkeypatch.setattr(
        watcher, "fits", lambda *a: fit.fits(*a, read_ram=lambda: RAM_MIB)
    )
    # The worker alone downloads a model, so without one there is one process.
    monkeypatch.setattr(watcher, "model_on_disk", lambda _config: False)
    board = Board()
    assert not watcher.decide(board).two

    # A pass on an engine nobody measured begins while this one makes up its mind.
    def look(_config: dict) -> bool:
        board.begin_pass(None, BOTH_MIB, 0)
        return True

    monkeypatch.setattr(watcher, "model_on_disk", look)
    assert not watcher.decide(board).two
    assert not board.loaded


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"switch": "off"}, "NOJOIN_LIVE_GPU_PROCESS is off"),
        ({"card": fit.Card(6144, 6144)}, "6144 MiB are too few"),
        ({"gpu": False}, ""),
        ({"pool": PreforkPool}, "does not run with --pool=solo"),
        ({"pool": PreforkPool, "queues": ["cpu"]}, ""),
        ({"queues": ["cpu", "io"]}, ""),
    ],
    ids=["forced", "small card", "no GPU", "prefork", "CPU lane", "another lane"],
)
def test_the_second_process_starts_only_where_it_could_ever_run(
    monkeypatch, caplog, change, says
) -> None:
    from backend.processing import onnx_providers

    monkeypatch.setenv(fit.SWITCH_ENV, change.get("switch", ""))
    monkeypatch.setattr(
        onnx_providers, "gpu_is_present", lambda: change.get("gpu", True)
    )
    monkeypatch.setattr(
        fit, "read_card", lambda: change.get("card", fit.Card(8192, 7700))
    )
    started: list[Path] = []

    def start(folder: Path) -> Any:
        started.append(folder)
        return SimpleNamespace(board=Board())

    monkeypatch.setattr(worker, "LiveProcess", start)
    monkeypatch.setattr(worker, "_process", None)

    def sender(pool: type, queues: list[str]) -> Any:
        consumer = SimpleNamespace(pool=pool.__new__(pool))
        amqp = SimpleNamespace(
            queues=SimpleNamespace(consume_from=dict.fromkeys(queues))
        )
        consumer.app = SimpleNamespace(amqp=amqp)
        return consumer

    with caplog.at_level("INFO", logger=worker.__name__):
        worker.start_live_process(
            sender(change.get("pool", SoloPool), change.get("queues", ["gpu", "cpu"]))
        )
    assert started == []
    assert says in caplog.text
    assert len(caplog.records) == bool(says)

    monkeypatch.undo()
    monkeypatch.setattr(onnx_providers, "gpu_is_present", lambda: True)
    monkeypatch.setattr(fit, "read_card", lambda: fit.Card(8192, 7700))
    monkeypatch.setattr(worker, "LiveProcess", start)
    monkeypatch.setattr(worker, "_process", None)
    worker.start_live_process(sender(SoloPool, ["gpu", "cpu", "io"]))
    assert len(started) == 1


def test_a_host_short_of_memory_says_once_what_two_would_need(
    monkeypatch, caplog
) -> None:
    short = f"{RAM_MIB - 1} MiB of the host's memory is free and two need {RAM_MIB}"
    verdict = fit.fits(
        PARAKEET,
        fit.FINAL_MIB[ENGINE],
        BOTH_MIB,
        fit.final_ram_mib(ENGINE),
        lambda: RAM_MIB - 1,
    )
    monkeypatch.setattr(watcher, "decide", lambda _board: verdict)
    monkeypatch.setattr(watcher.config_manager, "reload", lambda: None)
    monkeypatch.setattr(watcher.config_manager, "get", lambda _key: True)
    board, calls = Board(), 0

    def call(*_args: Any) -> bool:
        nonlocal calls
        calls += 1
        board.swap(WORKER, OPEN)  # as after each meeting
        if calls > 3:
            raise watcher.WorkerGone
        return True

    monkeypatch.setattr(watcher, "wait_for_call", call)
    with caplog.at_level("INFO", logger=watcher.__name__):
        with pytest.raises(watcher.WorkerGone):
            watcher.watch(board, 0, Path("/nowhere"))
    assert board.owner == OPEN
    assert [short in message for message in caplog.messages] == [True]


def test_live_work_is_open_again_a_minute_after_the_worker_did_the_last(
    monkeypatch, tmp_path
) -> None:
    board = Board()
    board.give_to_worker()
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(watcher.time, "monotonic", lambda: clock.now)
    owners: list[int] = []

    def wait(*_args: Any) -> bool:
        owners.append(board.owner)
        if len(owners) == 2:  # one more meeting, whose tasks go to the worker
            announce_capture(tmp_path)
        if len(owners) == 3:
            (tmp_path / "7").mkdir()
            (tmp_path / "7" / "1.wav").write_bytes(b"audio")
        if len(owners) == 6:
            raise watcher.WorkerGone
        clock.now += watcher.QUIET_S - 1
        return False

    monkeypatch.setattr(watcher, "wait_for_call", wait)
    with pytest.raises(watcher.WorkerGone):
        watcher.watch(board, 0, tmp_path)
    assert owners == [WORKER] * 5 + [OPEN]


def test_a_folder_that_goes_as_it_is_read_ends_nothing(tmp_path) -> None:
    for number in range(9):
        path = tmp_path / str(number)
        path.symlink_to(path) if number in (1, 4, 7) else path.mkdir()
    found = {int(folder.name) for folder in watcher.upload_folders(tmp_path, {})}
    assert found == {0, 2, 3, 5, 6, 8}
    assert watcher.chunks_in(tmp_path / "9", {"1.wav"}) == {"1.wav"}


def _change(root: Path, name: str, how: str) -> None:
    path = root / name
    if how == "unreadable":
        root.rename(root.parent / "aside")
        return root.touch()
    path.parent.mkdir(parents=True, exist_ok=True)
    if how == "removed":
        return path.unlink()
    part = path.with_suffix(".part")
    part.write_bytes(b"audio")
    if how == "named late":  # it waited for the database
        os.utime(part, (time.time() - 60, time.time() - 60))
    part.rename(path)
    if how == "last meeting's":  # and a process that started since set its mode
        os.utime(path, (time.time() - 60, time.time() - 60))
        path.chmod(0o600)


@pytest.fixture
def watched(monkeypatch, tmp_path) -> Callable[..., bool]:
    """Whether a process that starts watching these files takes the live work.

    ``clock`` is how far its clock is ahead of the files', first when it starts
    and then from when something changes.
    """

    root, aside = tmp_path / "uploads", tmp_path / "aside"

    def run(before: dict[str, str], clock: tuple[int, int], then: dict) -> bool:
        for name, how in before.items():
            _change(root, name, how)
        looks = 0
        real = time.time_ns

        def wait(*_args: Any) -> bool:
            nonlocal looks
            looks += 1
            if looks == 2:
                for name, how in then.items():
                    _change(root, name, how)
            if looks == 3 and aside.exists():
                root.unlink()
                aside.rename(root)
            if looks == 4:
                raise watcher.WorkerGone
            return False

        fake = SimpleNamespace(
            monotonic=time.monotonic, time_ns=lambda: real() + clock[looks > 1] * 10**9
        )
        monkeypatch.setattr(watcher, "time", fake)
        monkeypatch.setattr(watcher, "wait_for_call", wait)
        board = Board()
        with contextlib.suppress(watcher.WorkerGone):
            watcher.watch(board, 0, root)
        return board.owner == LIVE_PROCESS

    monkeypatch.setattr(watcher, "decide", lambda _board: fit.Verdict(True, ""))
    monkeypatch.setattr(watcher.config_manager, "reload", lambda: None)
    monkeypatch.setattr(watcher.config_manager, "get", lambda _key: True)
    return run


HOUR = 3600
START = {CAPTURE_STARTED: "written"}
FEW = {"7/3.wav": "written", "7/4.wav": "written"}
LAST_MEETING = {CAPTURE_STARTED: "last meeting's", "7/3.wav": "last meeting's"}


@pytest.mark.parametrize(
    ("before", "clock", "then", "news"),
    [
        (START, (5, 5), {}, True),
        (START, (HOUR, HOUR), {}, False),
        (LAST_MEETING, (0, 0), {}, False),
        (LAST_MEETING, (0, 0), START, True),
        (LAST_MEETING, (0, 0), {"7/4.wav": "written"}, True),
        (START, (HOUR, HOUR), {CAPTURE_STARTED: "removed"}, False),
        (START, (-HOUR, -HOUR), {}, False),
        (START, (-HOUR, -HOUR), {CAPTURE_STARTED: "written"}, True),
        (FEW, (5, 5), {}, True),
        (FEW, (-HOUR, -HOUR), {}, False),
        (FEW, (-HOUR, -HOUR), {"7/5.wav": "written"}, True),
        (FEW, (HOUR, 0), {"7/5.wav": "written"}, True),
        ({}, (0, 0), {"7/5.wav": "named late"}, True),
        (LAST_MEETING, (0, 0), {"7/4.wav": "named late"}, True),
        ({}, (0, 0), {"7/0.wav": "written"}, False),
        (FEW, (-HOUR, -HOUR), {"7/3.wav": "removed"}, False),
        (START, (HOUR, 5), {"": "unreadable"}, False),
        (FEW, (HOUR, 5), {"": "unreadable"}, False),
    ],
    ids=[
        "started while this process was starting",
        "started long ago",
        "the last meeting's files, with their modes set again",
        "another start after the last meeting",
        "the last meeting resumed",
        "cleaned up",
        "clock set back since a start",
        "clock set back and another start",
        "chunk while this process was starting",
        "clock set back since a chunk",
        "clock set back and the meeting resumed",
        "clock set back as a chunk arrived",
        "first chunk of a meeting, which waited for the database",
        "next chunk of a meeting, which waited for the database",
        "imported WAV file",
        "clock set back and a paused meeting stopped",
        "a start, and the folders cannot be read for a look",
        "a chunk, and the folders cannot be read for a look",
    ],
)
def test_what_is_news_to_a_process_that_starts_watching(
    watched, before, clock, then, news
) -> None:
    assert watched(before, clock, then) is news


# -- the second process itself -------------------------------------------------


class Probe:
    """The worker's side, over the real second process with no models."""

    def __init__(self, folder: Path) -> None:
        self.orders = folder / "orders"
        self.uploads = folder / "uploads"
        self.orders.mkdir()
        (self.uploads / str(CAPTURE)).mkdir(parents=True)
        (self.uploads / str(CAPTURE) / "0.wav").write_bytes(b"audio")
        self.queued: list[dict[int, int]] = []
        self.sequence = 1
        self.process: worker.LiveProcess

    def chunk(self) -> None:
        path = self.uploads / str(CAPTURE) / f"{self.sequence}.wav"
        path.with_suffix(".tmp").write_bytes(b"audio")
        path.with_suffix(".tmp").rename(path)
        self.sequence += 1

    def order(self, name: str) -> None:
        (self.orders / name).touch()

    def serving(self) -> int:
        try:
            return int((self.orders / "serving").read_text() or 0)
        except FileNotFoundError:
            return 0


@pytest.fixture
def probe(tmp_path, monkeypatch) -> Iterator[Probe]:
    probe = Probe(tmp_path)
    monkeypatch.setenv("NOJOIN_PROBE_DIR", str(probe.orders))
    monkeypatch.setattr(worker.LiveProcess, "module", "backend.tests.live_gpu_probe")
    monkeypatch.setattr(worker, "LOOK_FOR_STUCK_EVERY_S", 0.05)
    monkeypatch.setattr(
        drain, "queue_waiting_live_work", lambda: probe.queued.append({})
    )
    probe.process = worker.LiveProcess(probe.uploads)
    monkeypatch.setattr(worker, "_process", probe.process)
    yield probe
    probe.process.stop()


def test_live_work_goes_to_the_live_process_and_its_tasks_return_at_once(
    probe, monkeypatch
) -> None:
    drained: list[int] = []
    monkeypatch.setattr(
        live_drain_lock, "drain_live_recording", lambda _task, *a: drained.append(a[1])
    )
    task = live_transcribe.transcribe_segment_live_task

    # A chunk alone wakes it: the worker may be deep in a call and never say so.
    probe.chunk()
    _until(probe.serving)
    task.run(CAPTURE, 0)
    assert drained == []

    # The meetings are over, and a late task finds nothing left to do.
    probe.order("done")
    _until(lambda: not probe.process.board.loaded)
    lane = probe.uploads / str(CAPTURE) / "live"
    lane.mkdir()
    write_live_state(lane, {**read_live_state(lane), "next_expected": probe.sequence})
    task.run(CAPTURE, 0)
    assert drained == [0]
    assert probe.process.board.owner == OPEN

    # With no room for two, the task is told so rather than left to nobody.
    probe.order("one")
    probe.chunk()
    task.run(CAPTURE, 1)
    assert drained == [0, 1]
    assert probe.process.board.owner == WORKER


def test_it_gets_ready_when_a_capture_starts_and_not_when_a_file_is_sent(
    probe,
) -> None:
    def left_alone() -> None:
        looks: set[int] = set()
        _until(lambda: looks.add(probe.process.board._get("beat")) or len(looks) > 3)
        assert probe.process.board.owner == OPEN

    left_alone()  # so it is watching
    # As an import does it: the folder first, and its parts once they are sent.
    (probe.uploads / "44").mkdir()
    left_alone()
    (probe.uploads / "44" / "0.part").write_bytes(b"audio")
    left_alone()

    announce_capture(probe.uploads)
    _until(probe.serving)


def test_it_keeps_its_libraries_while_the_worker_does(probe, monkeypatch) -> None:
    def imported() -> list[str]:
        try:
            lines = (probe.orders / "imported").read_text().splitlines()
        except FileNotFoundError:
            return []
        return [line.split()[1] for line in lines]

    everything = list(watcher.FIRST_STEPS_IMPORT)
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    worker._keep_live_process_warm()  # a task that needed none of them
    looks: set[int] = set()
    _until(lambda: looks.add(probe.process.board._get("beat")) or len(looks) > 3)
    assert imported() == []

    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace())
    worker._keep_live_process_warm()
    _until(lambda: imported() == everything)

    # It starts again after a meeting, to give the card back, and is ready again.
    probe.chunk()
    _until(probe.serving)
    for path in (probe.uploads / str(CAPTURE)).iterdir():
        path.unlink()  # it stops only when a chunk is long past
    probe.order("done")
    _until(lambda: imported() == everything * 2)


@pytest.mark.parametrize("order", ["crash", "full"])
def test_the_worker_takes_over_when_the_live_process_ends(probe, order, caplog) -> None:
    for failure in range(1, worker.MAX_FAILURES + 1):
        probe.chunk()
        _until(probe.serving)
        probe.order(order)
        # What it left waiting is queued again: its tasks have come and gone.
        _until(lambda: len(probe.queued) == failure)
        assert not worker.live_process_takes(CAPTURE)
        assert not probe.process.board.loaded
        (probe.orders / "serving").unlink()
        # The next final pass finds room and opens the question again.
        probe.process.board.swap(WORKER, OPEN)

    # It keeps failing, so it stays off, and live tasks are the worker's.
    probe.chunk()
    assert not worker.live_process_takes(CAPTURE)
    assert probe.process.child.poll() is not None
    assert ("ran out of GPU memory" in caplog.text) is (order == "full")


def test_a_stuck_live_process_is_ended_without_a_live_task(probe, monkeypatch) -> None:
    probe.chunk()
    stuck = _until(probe.serving)
    os.kill(stuck, signal.SIGSTOP)
    monkeypatch.setattr(worker, "STUCK_S", 0.5)
    # Final processing is in a call that holds Python's lock past the limit. The
    # worker could do no live work meanwhile, and does it afterwards.
    ctypes.PyDLL(None).usleep(900_000)
    _until(lambda: probe.queued)
    assert not _alive(stuck)
    assert probe.process.board.owner == WORKER


def test_a_live_process_that_does_not_leave_the_card_is_ended(
    probe, monkeypatch
) -> None:
    probe.chunk()
    stuck = _until(probe.serving)
    os.kill(stuck, signal.SIGSTOP)
    monkeypatch.setattr(worker, "LEAVES_WITHIN_S", 0.1)
    probe.process.leave_the_card_to_the_pass()
    # The pass goes on with the card to itself.
    assert not _alive(stuck)
    assert probe.process.board.owner == WORKER


@pytest.mark.parametrize(
    ("recording", "free_mib", "stays"),
    [
        ((ENGINE, 5400), fit.FINAL_MIB[ENGINE], True),
        ((ENGINE, 5400), fit.FINAL_MIB[ENGINE] - 1, False),
        ((("whisper", "large"), 5400), 99_999, False),
        ((ENGINE, 6 * 3600), fit.FINAL_MIB[ENGINE], False),
        ((None, 60), fit.FINAL_WITHOUT_ENGINE_MIB, True),
    ],
    ids=[
        "room",
        "card full",
        "unmeasured engine",
        "too long for the host's memory",
        "a short one through an endpoint",
    ],
)
def test_a_final_pass_gets_its_memory_before_it_starts(
    probe, monkeypatch, recording, free_mib, stays
) -> None:
    probe.chunk()
    _until(probe.serving)
    monkeypatch.setattr(fit, "read_free_gpu_mib", lambda: free_mib)
    monkeypatch.setattr(fit, "read_free_ram_mib", lambda: RAM_MIB)

    probe.process.begin_pass(PARAKEET, *recording)

    kept = fit.final_need_mib(recording[0]), fit.final_ram_mib(*recording)
    assert probe.process.board.running_pass()[::2] == kept
    # Not before its models have left the card.
    assert probe.process.board.loaded is stays
    assert probe.process.owns_live_work() is stays


def test_a_pass_with_room_for_two_hands_live_work_over(probe, monkeypatch) -> None:
    probe.process.board.give_to_worker()
    monkeypatch.setattr(fit, "read_free_gpu_mib", lambda: BOTH_MIB)
    monkeypatch.setattr(fit.fits, "__defaults__", (lambda: RAM_MIB,))
    probe.process.begin_pass(PARAKEET, ENGINE, None)
    probe.chunk()
    _until(probe.serving)


@pytest.mark.parametrize("stage", ["separation", "transcription"])
def test_a_pass_that_fills_the_card_goes_on_alone_and_live_text_returns_after_it(
    probe, monkeypatch, stage
) -> None:
    from backend.processing import transcribe
    from backend.processing.engines.errors import TranscriptionError
    from backend.worker.tasks.final_asr import transcribe_with_gpu_oom_retry

    probe.chunk()
    _until(probe.serving)
    monkeypatch.setattr(fit, "read_free_gpu_mib", lambda: 99_999)
    monkeypatch.setattr(fit, "read_free_ram_mib", lambda: RAM_MIB)
    probe.process.begin_pass(PARAKEET, ENGINE, None)
    assert probe.serving()
    refusals = 0
    ran_beside_it: list[bool] = []

    def attempt() -> str:
        nonlocal refusals
        ran_beside_it.append(probe.process.board.loaded)
        if probe.process.board.loaded:
            refusals += 1
            if stage == "transcription":
                raise TranscriptionError("full", engine="x", gpu_out_of_memory=True)
            return "one speaker, for want of memory"
        return "the usual result"

    monkeypatch.setattr(live_handover, "gpu_refusals", lambda: refusals)
    monkeypatch.setattr(transcribe, "transcribe_audio", lambda *_a, **_k: attempt())
    released: list[bool] = []

    def release() -> None:
        released.append(probe.process.board.loaded)

    if stage == "separation":
        result = live_handover.alone_if_the_card_is_full(attempt, release)
    else:
        result = transcribe_with_gpu_oom_retry(
            "a.wav", {}, free_gpu=lambda: live_handover.free_the_card(release)
        )

    assert result == "the usual result"
    assert ran_beside_it == [True, False]
    assert released == [False]
    # What it left is queued, and nothing brings it back during this pass.
    assert len(probe.queued) == 1
    assert not worker.live_process_takes(CAPTURE)
    assert probe.process.board.running_pass() == (None, None, 0)

    live_handover.end_final_pass()
    probe.chunk()
    _until(probe.serving)


@pytest.mark.parametrize(
    ("before", "after", "runs"),
    [
        (None, None, 1),
        (False, False, 1),
        # A meeting started during the stage.
        (False, True, 2),
        # The live process ran out as well, and has left.
        (True, False, 2),
    ],
)
def test_separation_runs_again_only_when_a_live_process_shared_the_card(
    monkeypatch, before, after, runs
) -> None:
    board = SimpleNamespace(loaded=before)
    shares = SimpleNamespace(board=board, leave_the_card_to_the_pass=lambda: None)
    refusals = iter(range(9))
    monkeypatch.setattr(live_handover, "gpu_refusals", lambda: next(refusals))
    monkeypatch.setattr(worker, "_process", None if before is None else shares)
    ran: list[int] = []

    def stage() -> None:
        ran.append(1)
        board.loaded = after

    live_handover.alone_if_the_card_is_full(stage, lambda: None)
    assert len(ran) == runs


_WORKER = """
import sys, time
from pathlib import Path
from backend.live_gpu import worker
worker.LiveProcess.module = "backend.tests.live_gpu_probe"
process = worker.LiveProcess(Path(sys.argv[1]))
print(process.child.pid, flush=True)
time.sleep(60)
"""


def _alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):  # gone, or going as it is read
        return False


def test_the_live_process_never_outlives_the_worker(tmp_path) -> None:
    owner = subprocess.Popen(
        [sys.executable, "-c", _WORKER, str(tmp_path)],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "NOJOIN_PROBE_DIR": str(tmp_path)},
    )
    assert owner.stdout is not None
    pid = int(owner.stdout.readline())
    assert _alive(pid)
    owner.send_signal(signal.SIGKILL)
    owner.wait()
    owner.stdout.close()
    _until(lambda: not _alive(pid))


def test_a_stopping_worker_stops_it_and_does_not_start_another(probe) -> None:
    probe.chunk()
    _until(probe.serving)
    worker._ask_live_process_to_stop()
    _until(lambda: probe.process.child.poll() is not None)
    # The worker's own last pass still finds live work to be its own.
    assert not worker.live_process_takes(CAPTURE)
    assert probe.queued == []


# -- what the live process does ------------------------------------------------


@pytest.fixture
def lane(tmp_path, monkeypatch) -> Iterator[Any]:
    """Two upload folders with a chunk each, and a drain that notes its calls."""
    from backend.worker.tasks import live_between_stages

    for name in ("1", "2", "not-a-recording"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "0.wav").touch()
    calls: list[int] = []
    outcomes: dict[int, Any] = {}

    def now(recording_id: int, _sequence: int) -> bool:
        calls.append(recording_id)
        outcome = outcomes.pop(recording_id, True)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome() if callable(outcome) else outcome

    monkeypatch.setattr(live_drain_lock, "drain_live_recording_now", now)
    monkeypatch.setattr(live_between_stages, "newest_waiting_chunk", lambda _f: 0)
    yield SimpleNamespace(root=tmp_path, calls=calls, outcomes=outcomes, board=Board())


@pytest.mark.parametrize("config", [PARAKEET, WHISPER], ids=["parakeet", "whisper"])
def test_a_step_waits_for_the_speech_model_that_is_already_loading(
    monkeypatch, config
) -> None:
    from backend.processing import transcribe
    from backend.processing.engines import onnx_asr_engine, whisper_engine
    from backend.tests.test_onnx_providers import ModelStub

    begun, finish = Event(), Event()
    loads: list[str] = []

    def load_model(name: str, *_args: Any, **_kwargs: Any) -> Any:
        loads.append(name)
        begun.set()
        assert finish.wait(20)
        return ModelStub()

    monkeypatch.setitem(sys.modules, "onnx_asr", SimpleNamespace(load_model=load_model))
    monkeypatch.setattr(onnx_asr_engine, "gpu_is_present", lambda: False)
    monkeypatch.setattr(whisper_engine, "_load_model", load_model)
    monkeypatch.setattr(whisper_engine, "_model_cache", {})
    monkeypatch.setattr(transcribe, "_ENGINE_REGISTRY", {})

    def step_model() -> Any:
        if config is WHISPER:
            return whisper_engine._cached_model("turbo", "cpu")
        return transcribe.transcription_engine("parakeet")._get_model(config)

    drain.load_speech_model(config)
    assert begun.wait(20)
    with ThreadPoolExecutor(1) as pool:
        step = pool.submit(step_model)
        assert not step.done()
        finish.set()
        assert isinstance(step.result(20), ModelStub)
    assert len(loads) == 1


def test_each_changed_folder_is_drained_once(lane) -> None:
    def chunk_lands() -> bool:
        os.utime(lane.root / "1", ns=(1, time.time_ns() + 10**9))
        return True

    lane.outcomes.update({1: chunk_lands, 2: False})
    live = drain.LiveDrain(lane.board, lane.root)
    live.run()
    assert sorted(lane.calls) == [1, 2]
    # One got a chunk during its step and the other was held by another drain.
    live.run()
    assert sorted(lane.calls) == [1, 1, 2, 2]
    assert live.run() is False


def test_only_a_full_card_ends_the_live_work_of_every_meeting(lane) -> None:
    live = drain.LiveDrain(lane.board, lane.root)
    lane.outcomes[1] = ValueError("a bad chunk")
    live.run()
    assert sorted(lane.calls) == [1, 2]

    lane.outcomes[1] = RuntimeError("CUDA out of memory")
    os.utime(lane.root / "1", ns=(1, time.time_ns() + 10**9))
    with pytest.raises(RuntimeError):
        live.run()


@pytest.fixture
def serve(lane, monkeypatch) -> Iterator[Any]:
    """``drain.serve`` with no models. ``serve.then`` is called at each wait."""
    from backend.processing.engines import errors
    from backend.utils import logging_config

    monkeypatch.setattr(errors, "another_process_takes_over", False)
    monkeypatch.setattr(drain.signal, "signal", lambda *_: None)
    monkeypatch.setattr(logging_config, "setup_logging", lambda: None)
    ready: list[str] = []
    monkeypatch.setattr(drain, "import_library", ready.append)
    monkeypatch.setattr(drain, "load_speech_model", lambda _c: ready.append("model"))
    config = {**PARAKEET, "enable_live_transcription": True}
    monkeypatch.setattr(watcher.config_manager, "reload", lambda: None)
    monkeypatch.setattr(watcher.config_manager, "get_all", lambda: dict(config))
    lane.board.swap(OPEN, LIVE_PROCESS)
    looks = 0

    def wait(*_args: Any) -> bool:
        nonlocal looks
        looks += 1
        if looks == 3:
            raise watcher.WorkerGone
        serve.then()
        return False

    monkeypatch.setattr(drain, "wait_for_call", wait)
    serve = SimpleNamespace(
        run=lambda: drain.serve(lane.board, 0, lane.root),
        then=lambda: None,
        board=lane.board,
        ready=ready,
        config=config,
    )
    yield serve
    # A step that a full card ends is left for the worker to do.
    assert errors.another_process_takes_over


@pytest.mark.parametrize(
    ("meeting", "quiet_s", "ends"),
    [
        ("ended", drain.ENDED_S - 1, False),
        ("ended", drain.ENDED_S + 1, True),
        ("paused", drain.SILENT_S - 1, False),
        ("paused", drain.SILENT_S + 1, True),
        ("never sent audio", drain.ENDED_S - 1, False),
        ("never sent audio", drain.ENDED_S + 1, True),
    ],
)
def test_the_card_is_given_back_after_the_meetings_and_not_at_every_pause(
    serve, monkeypatch, meeting, quiet_s, ends
) -> None:
    from backend.utils import worker_idle_recycle
    from backend.worker.tasks import live_between_stages

    if meeting == "never sent audio":
        monkeypatch.setattr(
            live_between_stages, "newest_waiting_chunk", lambda _f: None
        )
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(drain.time, "monotonic", lambda: clock.now)
    serve.then = lambda: setattr(clock, "now", 1000.0 + quiet_s)
    monkeypatch.setattr(
        worker_idle_recycle, "capture_in_progress", lambda: meeting != "ended"
    )
    if ends:
        serve.run()
        assert serve.board.owner == OPEN
    else:
        with pytest.raises(watcher.WorkerGone):
            serve.run()
        assert serve.board.owner == LIVE_PROCESS
    # All of it before the first wait, and the speech model beside the slow ones.
    assert serve.ready[0] == "model"
    assert set(serve.ready) == {"model", *watcher.FIRST_STEPS_IMPORT}
    assert serve.board.warm


@pytest.mark.parametrize(
    ("change", "owner"),
    [
        ({"parakeet_model": "another"}, OPEN),
        ({"enable_live_transcription": False}, OPEN),
        (None, WORKER),
    ],
    ids=["another model", "live text off", "the worker wants the card"],
)
def test_it_stops_when_the_live_work_is_no_longer_its_own(
    lane, serve, change, owner
) -> None:
    def then() -> None:
        serve.config.update(change or {})
        if change is None:
            lane.board.give_to_worker()

    serve.then = then
    serve.run()
    assert lane.board.owner == owner


@pytest.mark.parametrize("refused", ["a step", "the speaker labels"])
def test_a_full_card_ends_it_for_the_worker_to_take_over(
    lane, serve, monkeypatch, refused
) -> None:
    if refused == "a step":
        lane.outcomes[1] = RuntimeError("CUDA out of memory")
    else:
        # They catch their own failures, so only torch's count says so.
        monkeypatch.setattr(drain, "gpu_refusals", lambda: 1)
    with pytest.raises(SystemExit) as ended:
        serve.run()
    assert ended.value.code == drain.OUT_OF_MEMORY
    # The worker reads what is left before it lets another begin.
    assert lane.board.owner == LIVE_PROCESS


# -- a meeting's own final pass --------------------------------------------------


@pytest.fixture
def capture_folder(tmp_path, monkeypatch) -> Path:
    from backend.utils import recording_storage

    monkeypatch.setattr(
        recording_storage, "recording_upload_temp_dir", lambda *_a, **_k: tmp_path
    )
    return tmp_path


def test_final_processing_waits_for_its_meetings_last_live_step(capture_folder) -> None:
    order: list[str] = []
    started, end = Event(), Event()

    def live_step() -> None:
        with live_drain_lock.recording_live_drain_lock(capture_folder):
            started.set()
            assert end.wait(10)
            order.append("live step")

    def final_pass() -> None:
        live_handover.wait_for_last_live_step(None, CAPTURE)
        order.append("final pass")

    # An import has no upload lock, so there is nothing to wait for.
    final_pass()
    with ThreadPoolExecutor(2) as threads:
        step = threads.submit(live_step)
        assert started.wait(10)
        final = threads.submit(final_pass)
        time.sleep(0.2)
        end.set()
        step.result(10)
        final.result(10)
    assert order == ["final pass", "live step", "final pass"]


def test_a_final_pass_never_starts_beside_a_live_step_that_does_not_end(
    capture_folder, monkeypatch
) -> None:
    from backend.worker.tasks import process_recording_task

    sent: list[Signature] = []
    monkeypatch.setattr(Signature, "apply_async", lambda self, **_k: sent.append(self))
    monkeypatch.setattr(live_handover, "LIVE_STEP_WAIT_S", 0.0)
    process_recording_task.push_request(
        id="the-same-task",
        args=(CAPTURE,),
        kwargs={"engine_override": {"transcription_backend": "whisper"}},
        retries=2,
        delivery_info={"exchange": "", "routing_key": "gpu"},
    )
    try:
        with live_drain_lock.recording_live_drain_lock(capture_folder):
            with pytest.raises(Ignore):
                process_recording_task.run(CAPTURE)
    finally:
        process_recording_task.pop_request()
    # As it was: a cancel finds it by its id, and it has as many retries left.
    (again,) = sent
    assert again.args == (CAPTURE,)
    assert again.kwargs == {"engine_override": {"transcription_backend": "whisper"}}
    assert again.options["task_id"] == "the-same-task"
    assert again.options["retries"] == 2
    assert again.options["queue"] == "gpu"
    assert again.options["countdown"] > 0


# -- the worker's models -------------------------------------------------------


def test_the_worker_keeps_no_models_for_live_work_that_is_not_its_own(
    monkeypatch,
) -> None:
    released: list[bool] = []
    monkeypatch.setattr(celery_app_module, "_has_active_live_capture", lambda: True)
    monkeypatch.setattr(
        celery_app_module,
        "release_worker_model_caches",
        lambda: released.append(celery_app_module._should_release_model_caches()),
    )
    live_task = live_transcribe.transcribe_segment_live_task
    other = SimpleNamespace(name="backend.worker.tasks.extract_embedding_task")

    for owns in (False, True):
        monkeypatch.setattr(
            celery_app_module, "live_process_owns_live_work", lambda owns=owns: owns
        )
        celery_app_module.release_model_caches_after_task(task=other)
        celery_app_module.release_model_caches_after_task(task=live_task)
    # Kept warm twice, then let go after the other task. The live task it
    # turned away loaded nothing, and one arrives every two seconds.
    assert released == [False, False, True]
