import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pytest
import settings as S


@pytest.fixture
def tmpdesk(tmp_path, monkeypatch):
    """Isolated db + log so tests never touch the live paper account."""
    monkeypatch.setattr(S, "DB_PATH", str(tmp_path / "db.sqlite"))
    monkeypatch.setattr(S, "LOG_PATH", str(tmp_path / "night.log"))
    monkeypatch.chdir(tmp_path)
    return tmp_path
