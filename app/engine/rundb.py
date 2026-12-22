"""Per-run detail database data/runs/run_<id>.db (design section 10)."""
import sqlite3
from contextlib import contextmanager

from .match import MATCHED, MatchRow

SCHEMA = """
CREATE TABLE IF NOT EXISTS record_match (
    step_id INTEGER NOT NULL,
    source_id TEXT,
    target_id TEXT,
    src_parent_id TEXT,
    tgt_parent_id TEXT,
    status TEXT NOT NULL,
    strategy_used TEXT,
    match_key TEXT,
    label TEXT,
    actual_parent_id TEXT
);
CREATE INDEX IF NOT EXISTS ix_rm_step_status ON record_match(step_id, status);
CREATE INDEX IF NOT EXISTS ix_rm_step_parent ON record_match(step_id, src_parent_id);
CREATE INDEX IF NOT EXISTS ix_rm_step_source ON record_match(step_id, source_id);
"""
COLUMNS = ["step_id", "source_id", "target_id", "src_parent_id", "tgt_parent_id", "status",
           "strategy_used", "match_key", "label", "actual_parent_id"]


class RunDB:
    def __init__(self, path: str) -> None:
        self.path = path
        with self.connect() as c:
            c.executescript(SCHEMA)
            have = {r[1] for r in c.execute("PRAGMA table_info(record_match)")}
            if "actual_parent_id" not in have:  # run databases created before Phase 2
                c.execute("ALTER TABLE record_match ADD COLUMN actual_parent_id TEXT")

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def replace_step(self, step_id: int, rows: list[MatchRow]) -> None:
        with self.connect() as c:
            c.execute("DELETE FROM record_match WHERE step_id = ?", (step_id,))
            c.executemany(
                f"INSERT INTO record_match ({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})",
                (
                    (step_id, r.source_id, r.target_id, r.src_parent_id, r.tgt_parent_id,
                     r.status, r.strategy_used, r.match_key, r.label, r.actual_parent_id)
                    for r in rows
                ),
            )

    def matched_pairs(self, step_id: int) -> dict[str, str]:
        with self.connect() as c:
            return dict(
                c.execute(
                    "SELECT source_id, target_id FROM record_match WHERE step_id = ? AND status = ?",
                    (step_id, MATCHED),
                ).fetchall()
            )

    def source_ids(self, step_id: int) -> set[str]:
        with self.connect() as c:
            return {
                r[0]
                for r in c.execute(
                    "SELECT source_id FROM record_match WHERE step_id = ? AND source_id IS NOT NULL", (step_id,)
                )
            }

    def rows(self, step_id: int, statuses: list[str]) -> list[dict]:
        with self.connect() as c:
            c.row_factory = sqlite3.Row
            return [
                dict(r)
                for r in c.execute(
                    f"SELECT * FROM record_match WHERE step_id = ? AND status IN ({','.join('?' * len(statuses))}) "
                    "ORDER BY label, source_id",
                    [step_id, *statuses],
                )
            ]
