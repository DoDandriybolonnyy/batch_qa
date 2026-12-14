import sqlite3
from datetime import datetime, timezone
from pathlib import Path


class PayoutLedger:
    """Ідемпотентний SQLite-реєстр для захисту від повторних виплат."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS payout_runs (
                    run_id TEXT PRIMARY KEY,
                    project_ids TEXT NOT NULL,
                    committed_at TEXT NOT NULL,
                    snapshot_updated_at TEXT,
                    config_sha256 TEXT NOT NULL,
                    total_approved_uah REAL NOT NULL,
                    notes TEXT
                );
                CREATE TABLE IF NOT EXISTS paid_items (
                    annotation_id INTEGER PRIMARY KEY,
                    project_id INTEGER NOT NULL,
                    task_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    run_id TEXT NOT NULL,
                    modality TEXT NOT NULL,
                    billable_units INTEGER NOT NULL,
                    base_uah REAL NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(project_id, task_id),
                    FOREIGN KEY(run_id) REFERENCES payout_runs(run_id)
                );
                """
            )

    def get_paid_lookup(
        self, project_ids: list[int]
    ) -> tuple[dict[int, str], dict[tuple[int, int], tuple[int, str]]]:
        """Повертає (paid_by_ann_id -> run_id, paid_by_proj_task -> (ann_id, run_id))."""
        if not project_ids:
            return {}, {}
        placeholders = ",".join("?" for _ in project_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT annotation_id, project_id, task_id, run_id "
                f"FROM paid_items WHERE project_id IN ({placeholders})",
                project_ids,
            ).fetchall()
        by_ann = {int(r["annotation_id"]): str(r["run_id"]) for r in rows}
        by_task = {
            (int(r["project_id"]), int(r["task_id"])): (int(r["annotation_id"]), str(r["run_id"]))
            for r in rows
        }
        return by_ann, by_task

    def commit_run(
        self,
        run_id: str,
        project_ids: list[int],
        snapshot_updated_at: str,
        config_sha256: str,
        items: list[dict],
        notes: str = "",
    ) -> int:
        now_iso = datetime.now(timezone.utc).isoformat()
        total_uah = round(sum(x["base_uah"] for x in items), 2)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO payout_runs
                (run_id, project_ids, committed_at, snapshot_updated_at, config_sha256, total_approved_uah, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    ",".join(map(str, sorted(project_ids))),
                    now_iso,
                    snapshot_updated_at,
                    config_sha256,
                    total_uah,
                    notes,
                ),
            )
            conn.executemany(
                """
                INSERT INTO paid_items
                (annotation_id, project_id, task_id, user_id, run_id, modality, billable_units, base_uah, created_at)
                VALUES
                (:annotation_id, :project_id, :task_id, :user_id, :run_id, :modality, :billable_units, :base_uah, :created_at)
                """,
                [{**item, "run_id": run_id} for item in items],
            )
        return len(items)
