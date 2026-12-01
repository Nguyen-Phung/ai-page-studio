import json
import shutil
import sqlite3
import tempfile
import zlib
from contextlib import closing
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED

from .archives import bounded_members
from .generation import WorkflowError
from .storage import Store, now

MAX_BACKUP_BYTES = 2_000_000_000
MAX_BACKUP_UNPACKED = 2_000_000_000
MAX_BACKUP_ENTRIES = 20_000
MAX_MANIFEST_BYTES = 16_384


def backup(store: Store) -> bytes:
    buffer = BytesIO()
    with tempfile.TemporaryDirectory(dir=store.root) as folder:
        snapshot = Path(folder) / "page.sqlite3"
        with store.connect() as source, closing(sqlite3.connect(snapshot)) as target:
            source.backup(target)
        with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
            archive.write(snapshot, "page.sqlite3")
            for asset in (store.root / "media").rglob("*"):
                if asset.is_file():
                    archive.write(asset, asset.relative_to(store.root).as_posix())
            archive.writestr("backup.json", json.dumps({"version": 1, "created": now(), "credentials": False}))
    return buffer.getvalue()


def restore(data: bytes, destination: Path) -> Store:
    if destination.exists() or destination.is_symlink():
        raise WorkflowError("restore_exists")
    if len(data) > MAX_BACKUP_BYTES:
        raise WorkflowError("backup_invalid")

    try:
        with ZipFile(BytesIO(data)) as archive:
            members = bounded_members(archive, max_entries=MAX_BACKUP_ENTRIES, max_unpacked=MAX_BACKUP_UNPACKED)
            manifest = members.get("backup.json")
            if ("page.sqlite3" not in members or not manifest or manifest.file_size > MAX_MANIFEST_BYTES
                    or any(name not in {"page.sqlite3", "backup.json"} and not name.startswith("media/")
                           for name in members)):
                raise WorkflowError("backup_invalid")
            with archive.open(manifest) as source:
                metadata = json.loads(source.read(manifest.file_size + 1))
            if not isinstance(metadata, dict) or type(metadata.get("version")) is not int or metadata["version"] != 1:
                raise WorkflowError("backup_invalid")

            destination.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".aipage-restore-") as folder:
                staging = Path(folder) / "data"
                for name, entry in members.items():
                    path = staging / name
                    if entry.is_dir():
                        path.mkdir(parents=True, exist_ok=True)
                        continue
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(entry) as source, path.open("xb") as target:
                        shutil.copyfileobj(source, target)

                database = staging / "page.sqlite3"
                with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                    db.execute("PRAGMA trusted_schema=OFF")
                    tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if not {"settings", "posts"} <= tables or db.execute("PRAGMA integrity_check(1)").fetchone()[0] != "ok":
                        raise WorkflowError("backup_invalid")

                restored = Store(staging)
                restored.set("paused", True)
                restored.set("meta_schedule_enabled", False)
                # A backup may predate a successful remote publication. Reconcile before any resend.
                restored.execute("""UPDATE posts SET status='uncertain',error='manual_reconcile'
                                    WHERE status IN ('approved','sending','scheduled')""")
                if destination.exists() or destination.is_symlink():
                    raise WorkflowError("restore_exists")
                staging.rename(destination)
    except FileExistsError:
        if destination.exists() or destination.is_symlink():
            raise WorkflowError("restore_exists") from None
        raise WorkflowError("backup_invalid") from None
    except (BadZipFile, OSError, RuntimeError, ValueError, sqlite3.Error, zlib.error):
        raise WorkflowError("backup_invalid") from None
    return Store(destination)
