"""Per-fix-run database data/fixes/fix_<id>.db: one row per planned action."""
import json
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS action (
    id INTEGER PRIMARY KEY,
    seq INTEGER NOT NULL,
    step_id INTEGER NOT NULL,
    action_type TEXT NOT NULL,
    object_name TEXT,
    source_id TEXT,
    target_id TEXT,
    src_parent_id TEXT,
    target_parent_id TEXT,   -- a target Id, or '@<source parent id>' when the parent is created by this fix
    label TEXT,
    analysis_status TEXT,
    payload TEXT,            -- JSON
    before TEXT,             -- JSON: values before an update, for rollback
    status TEXT NOT NULL,    -- PLANNED | DONE | ERROR | SKIPPED | ROLLED_BACK | ROLLBACK_ERROR | MANUAL
    result_id TEXT,
    result_kind TEXT,        -- record | link | document | update
    error TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS ix_action_step_type ON action(step_id, action_type, status);
CREATE INDEX IF NOT EXISTS ix_action_status ON action(status);
"""

FIELDS = ["seq", "step_id", "action_type", "object_name", "source_id", "target_id", "src_parent_id",
          "target_parent_id", "label", "analysis_status", "payload", "before", "status", "note"]


class FixDB:
    def __init__(self, path: str) -> None:
        self.path = path
        with self.connect() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def replace_all(self, actions: list[dict]) -> None:
        with self.connect() as c:
            c.execute("DELETE FROM action")
            c.executemany(
                f"INSERT INTO action ({','.join(FIELDS)}) VALUES ({','.join('?' * len(FIELDS))})",
                (
                    tuple(
                        json.dumps(a.get(f)) if f in ("payload", "before") and a.get(f) is not None else a.get(f)
                        for f in FIELDS
                    )
                    for a in actions
                ),
            )

    def fetch(self, where: str = "1=1", params: tuple = (), order: str = "seq", limit: int | None = None,
              offset: int = 0) -> list[dict]:
        sql = f"SELECT * FROM action WHERE {where} ORDER BY {order}"
        if limit is not None:
            sql += f" LIMIT {int(limit)} OFFSET {int(offset)}"
        with self.connect() as c:
            out = []
            for r in c.execute(sql, params):
                d = dict(r)
                d["payload"] = json.loads(d["payload"]) if d["payload"] else {}
                d["before"] = json.loads(d["before"]) if d["before"] else {}
                out.append(d)
            return out

    def count(self, where: str = "1=1", params: tuple = ()) -> int:
        with self.connect() as c:
            return c.execute(f"SELECT COUNT(*) FROM action WHERE {where}", params).fetchone()[0]

    def set_results(self, results: list[tuple]) -> None:
        """results: (id, status, result_id, result_kind, error, note)"""
        with self.connect() as c:
            c.executemany(
                "UPDATE action SET status = ?, result_id = COALESCE(?, result_id), "
                "result_kind = COALESCE(?, result_kind), error = ?, note = COALESCE(?, note) WHERE id = ?",
                [(s, rid, kind, err, note, aid) for aid, s, rid, kind, err, note in results],
            )

    def summary(self) -> list[dict]:
        with self.connect() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT step_id, action_type, status, COUNT(*) AS n FROM action "
                    "GROUP BY step_id, action_type, status ORDER BY step_id, action_type"
                )
            ]

    def reset_errors(self) -> int:
        with self.connect() as c:
            return c.execute("UPDATE action SET status = 'PLANNED', error = NULL WHERE status = 'ERROR'").rowcount
