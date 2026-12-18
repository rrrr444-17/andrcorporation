import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot  # noqa: E402


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    """Каждый тест работает со своей пустой базой."""
    path = tmp_path / "finance.db"
    monkeypatch.setattr(bot, "DB_PATH", str(path))
    bot.init_db()
    return path
