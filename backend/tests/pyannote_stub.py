"""``backend.processing.diarize`` where pyannote.audio is not installed, as in CI."""

import importlib
import sys
from types import ModuleType

import pytest


def import_diarize(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The real module, over a stub of pyannote.audio where that is missing.

    CI installs pyannote.core without pyannote.audio, which the module imports
    at the top.
    """
    try:
        import pyannote.audio  # noqa: F401
    except ImportError:
        pyannote_audio = ModuleType("pyannote.audio")
        pyannote_audio.Pipeline = object
        monkeypatch.setitem(sys.modules, "pyannote.audio", pyannote_audio)
        # monkeypatch puts back what it finds here, so the stubbed import must
        # not outlive the test: another would get it, or fail without it.
        monkeypatch.setitem(sys.modules, "backend.processing.diarize", None)
        del sys.modules["backend.processing.diarize"]
    return importlib.import_module("backend.processing.diarize")
