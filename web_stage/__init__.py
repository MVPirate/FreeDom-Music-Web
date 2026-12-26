"""Web-only database bindings; never imports api.py or bot.py."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGE = ROOT / ".stage"
# Prevent legacy backend imports from reading .env or starting with real tokens.
os.environ.update(PYTHON_DOTENV_DISABLED="1", ADMIN_ID="0", TELEGRAM_BOT_TOKEN="disabled-local",
                  YANDEX_TOKEN="disabled-local", VK_TOKEN="", VK_USER_ID="",
                  STREAM_SECRET_KEY="disabled-local", PUBLIC_BETA="1", BETA_INVITE_ONLY="1")
from backend import database, artist_catalog_store

def bind(name="local"):
    if name not in {"local","unit","browser","musicunit","preview","musicresolver","localmedia","mediaunit",
                    "waveunit","libraryunit","stage3browser","stage3perf","stage3unit",
                    "stage4browser","stage4perf","stage4endurance","stage4unit","stage4media",
                    "stage5baseline","stage5perf","stage5endurance","stage5browser","stage5media","stage5unit"}:
        raise ValueError("Unexpected database")
    if STAGE.resolve() != STAGE or not STAGE.is_dir():
        raise RuntimeError("Expected a private .stage directory")
    path = STAGE / (name + ".sqlite")
    for suffix in ("","-wal","-shm","-journal"):
        file = Path(str(path)+suffix)
        if file.resolve() != file or (file.exists() and file.stat().st_nlink != 1):
            raise RuntimeError("Unsafe database path")
    database.DB_PATH = str(path)
    database.CATALOG_DB_PATH = artist_catalog_store.CATALOG_DB_PATH = path
    return path

# No implicit bind or DB open on a deployed server. Until a validated explicit
# factory binds a database, the sentinel parent does not exist.
_unbound = ROOT / ".web-db-unbound" / "unbound.sqlite"
database.DB_PATH = str(_unbound)
database.CATALOG_DB_PATH = artist_catalog_store.CATALOG_DB_PATH = _unbound
if STAGE.is_dir() and STAGE.resolve()==STAGE:
    bind()
