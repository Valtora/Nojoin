import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_get_available_processing_devices_removed() -> None:
    # Ensure config_manager is imported
    import backend.utils.config_manager as config_manager

    # Assert that the function is no longer defined in config_manager
    assert not hasattr(config_manager, "get_available_processing_devices")


def test_import_config_manager_without_torch() -> None:
    # Run in a separate subprocess to simulate an environment where PyTorch is not installed
    # and prevent polluting the module registry for other tests in the same process.
    code = """
import sys
sys.modules['torch'] = None
try:
    import backend.utils.config_manager
    print("SUCCESS")
except Exception as e:
    import traceback
    traceback.print_exc()
    sys.exit(1)
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )
    assert result.returncode == 0
    assert "SUCCESS" in result.stdout


def test_a_stored_canonical_writes_switch_is_dropped(tmp_path: Path) -> None:
    """The retired switch (#1213) in an install's config.json is never read."""
    from backend.utils.config_manager import ConfigManager

    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {"enable_canonical_transcript_writes": False, "whisper_model_size": "small"}
        ),
        encoding="utf-8",
    )
    manager = ConfigManager(config_path=str(path))

    assert "enable_canonical_transcript_writes" not in manager.get_all()
    assert manager.get("whisper_model_size") == "small"
    manager.save_config(manager.get_all())
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "enable_canonical_transcript_writes" not in saved
