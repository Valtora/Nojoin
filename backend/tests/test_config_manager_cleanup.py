import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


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
