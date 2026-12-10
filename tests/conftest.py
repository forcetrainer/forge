"""Suite-wide isolation: no test may read the real ~/.codex or ~/.config/forge."""
from pathlib import Path

import pytest

CODEX_FIXTURE = Path(__file__).parent / "fixtures" / "codex"


@pytest.fixture(autouse=True)
def _isolate_codex_and_forge_config(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(CODEX_FIXTURE))
    xdg = tmp_path / "xdg-config"
    xdg.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
