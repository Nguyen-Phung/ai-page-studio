import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "page.sqlite3"
        with self.connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS sources(id INTEGER PRIMARY KEY, name TEXT, url TEXT UNIQUE,
              category TEXT, enabled INTEGER DEFAULT 1, verified INTEGER DEFAULT 0, error TEXT);
            CREATE TABLE IF NOT EXISTS documents(id INTEGER PRIMARY KEY, source_id INTEGER,
              url TEXT, title TEXT, body TEXT, digest TEXT, fetched TEXT,
              UNIQUE(url,digest));
            CREATE TABLE IF NOT EXISTS posts(id INTEGER PRIMARY KEY, document_id INTEGER,
              title TEXT, body TEXT, slides TEXT, evidence TEXT, topic TEXT,
              kind TEXT, scheduled TEXT, status TEXT DEFAULT 'pending', revision INTEGER DEFAULT 1,
              approved_revision INTEGER, asset TEXT, asset_revision INTEGER, created TEXT,
              remote_id TEXT, error TEXT, UNIQUE(scheduled));
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, post_id INTEGER,
              action TEXT, details TEXT, created TEXT);
            CREATE TABLE IF NOT EXISTS api_usage(id INTEGER PRIMARY KEY, created TEXT);
            CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS metrics(week TEXT PRIMARY KEY, reach INTEGER,
              interactions INTEGER, review_minutes INTEGER, notes TEXT);
            CREATE TABLE IF NOT EXISTS post_metrics(post_id INTEGER, metric TEXT, value REAL,
              fetched TEXT, PRIMARY KEY(post_id, metric));
            CREATE TABLE IF NOT EXISTS writing_requests(id TEXT PRIMARY KEY, document_id INTEGER,
              digest TEXT NOT NULL, kind TEXT NOT NULL, scheduled TEXT NOT NULL,
              prompt TEXT NOT NULL, created TEXT NOT NULL, post_id INTEGER);
            """)
            # Columns added after the first release. CREATE TABLE IF NOT EXISTS leaves an existing table
            # untouched, so each one is added here; a nullable column keeps older rows readable.
            for table, columns in (("posts", (("visuals", "TEXT"), ("model", "TEXT"), ("hashtags", "TEXT"),
                               ("insight_id", "TEXT"), ("caption", "TEXT"))),
                                   ("api_usage", (("model", "TEXT"), ("kind", "TEXT"),
                                                  ("prompt_tokens", "INTEGER"), ("output_tokens", "INTEGER"),
                                                  ("cost", "REAL")))):
                existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns:
                    if column not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def rows(self, sql: str, args=()) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(sql, args)]

    def execute(self, sql: str, args=()):
        with self.connect() as db:
            return db.execute(sql, args).lastrowid

    def setting(self, key: str, default=None):
        rows = self.rows("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def set(self, key: str, value):
        self.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))

    def event(self, post_id: int, action: str, details: str = ""):
        self.execute("INSERT INTO events(post_id,action,details,created) VALUES (?,?,?,?)",
                     (post_id, action, details, now()))

    def post(self, post_id: int) -> dict:
        return self.rows("SELECT * FROM posts WHERE id=?", (post_id,))[0]

    def document(self, doc_id: int) -> dict:
        return self.rows("SELECT d.*,s.verified FROM documents d JOIN sources s ON s.id=d.source_id WHERE d.id=?", (doc_id,))[0]

    def asset_path(self, relative: str) -> Path:
        path = (self.root / relative).resolve()
        if not path.is_relative_to((self.root / "media").resolve()):
            raise ValueError("media_required")
        return path
