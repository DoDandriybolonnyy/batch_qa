from datetime import datetime, timezone
from pathlib import Path
import polars as pl

from batch_qa.config import AppConfig
from batch_qa.engine import run_batch_qa
from batch_qa.ledger import PayoutLedger


def _seq(n: int, stride: int = 2, y: float = 10.0, h: float = 15.0) -> list[dict]:
    return [
        {"frame": 1 + i * stride, "x": 10.0, "y": y, "width": 20.0, "height": h, "enabled": True}
        for i in range(n)
    ]


def _make_dataset(tmp_path: Path, tasks: list[dict], task_number: int) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    pl.DataFrame([
        {"id": 1, "username": "admin", "email": "admin@local", "first_name": "Admin", "last_name": ""},
        {"id": 6, "username": "stud6", "email": "s6@local", "first_name": "S", "last_name": "6"},
        {"id": 27, "username": "stud27", "email": "s27@local", "first_name": "S", "last_name": "27"},
    ]).write_parquet(data_dir / "users.parquet")
    pl.DataFrame([{"id": 200, "title": "UnitTest", "task_number": task_number}]).write_parquet(
        data_dir / "projects.parquet"
    )
    pl.DataFrame([{"last_updated": datetime.now(timezone.utc).isoformat()}]).write_parquet(
        data_dir / "metadata.parquet"
    )
    pl.DataFrame(tasks, infer_schema_length=None, strict=False).write_parquet(data_dir / "tasks.parquet")
    return data_dir


def test_geometry_split_and_service_account_exclusion(tmp_path: Path):
    tasks = [
        # Degenerate h=0.0 -> BLK-04
        {
            "id": 1, "project": 200, "data": {"video": "/v1.mp4"},
            "annotations": [{
                "id": 10, "created_at": datetime(2026, 12, 10, 12, 0), "was_cancelled": False,
                "lead_time": 300.0, "completed_by": 6,
                "result": [{"value": {"labels": ["car"], "sequence": _seq(3, h=0.0)}}],
            }],
        },
        # Mild edge drift y=-0.62 -> WRN-08 (NOT blocker)
        {
            "id": 2, "project": 200, "data": {"video": "/v2.mp4"},
            "annotations": [{
                "id": 11, "created_at": datetime(2026, 12, 10, 12, 10), "was_cancelled": False,
                "lead_time": 300.0, "completed_by": 6,
                "result": [{"value": {"labels": ["car"], "sequence": _seq(3, y=-0.62, h=15.0)}}],
            }],
        },
        # Service account U#1 -> WRN-09 and excluded from payouts
        {
            "id": 3, "project": 200, "data": {"video": "/v3.mp4"},
            "annotations": [{
                "id": 12, "created_at": datetime(2026, 12, 10, 12, 20), "was_cancelled": False,
                "lead_time": 5.0, "completed_by": 1,
                "result": [{"value": {"labels": ["car"], "sequence": _seq(2)}}],
            }],
        },
    ]
    data_dir = _make_dataset(tmp_path, tasks, task_number=3)
    ledger = PayoutLedger(tmp_path / "ledger.db")
    res = run_batch_qa(data_dir, [200], AppConfig(), ledger, allow_partial=True)

    codes = {(i.severity, i.code, i.task_id) for i in res["issues"]}
    assert ("BLOCKER", "BLK-04", 1) in codes
    assert ("WARNING", "WRN-08", 2) in codes
    assert ("BLOCKER", "BLK-04", 2) not in codes
    assert ("WARNING", "WRN-09", 3) in codes
    assert all(r["user_id"] != 1 for r in res["user_payouts"])


def test_concurrent_duplicate_and_sam_stride2_hold(tmp_path: Path):
    tasks = [
        # Concurrent overlap BLK-02
        {
            "id": 10, "project": 200, "data": {"video": "/v10.mp4"},
            "annotations": [
                {
                    "id": 100, "created_at": datetime(2026, 12, 9, 16, 15, 6), "was_cancelled": False,
                    "lead_time": 605.0, "completed_by": 27,
                    "result": [{"value": {"labels": ["drone"], "sequence": _seq(400, stride=2)}}],
                },
                {
                    "id": 101, "created_at": datetime(2026, 12, 9, 16, 18, 44), "was_cancelled": False,
                    "lead_time": 874.0, "completed_by": 6,
                    "result": [{"value": {"labels": ["drone"], "sequence": _seq(400, stride=2)}}],
                },
            ],
        },
        # SAM stride-2 explosion -> WRN-01 + HOLD_ANOMALY
        {
            "id": 11, "project": 200, "data": {"video": "/v11.mp4"},
            "annotations": [{
                "id": 102, "created_at": datetime(2026, 12, 9, 17, 0, 0), "was_cancelled": False,
                "lead_time": 900.0, "completed_by": 6,
                "result": [{"value": {"labels": ["drone"], "sequence": _seq(2000, stride=2)}}],
            }],
        },
    ]
    data_dir = _make_dataset(tmp_path, tasks, task_number=2)
    ledger = PayoutLedger(tmp_path / "ledger.db")
    res = run_batch_qa(data_dir, [200], AppConfig(), ledger)

    blk02 = [i for i in res["issues"] if i.code == "BLK-02"]
    wrn01 = [i for i in res["issues"] if i.code == "WRN-01"]
    assert len(blk02) == 1 and "[CONCURRENT_OVERLAP]" in blk02[0].message
    assert len(wrn01) == 1 and "sam_dense<=2=100%" in wrn01[0].message
    rec11 = [r for r in res["records"] if r.task_id == 11][0]
    assert rec11.status == "HOLD_ANOMALY"


def test_ledger_idempotency_and_blk06_guard(tmp_path: Path):
    tasks = [{
        "id": 50, "project": 200, "data": {"video": "/v50.mp4"},
        "annotations": [{
            "id": 500, "created_at": datetime(2026, 12, 9, 10, 0), "was_cancelled": False,
            "lead_time": 400.0, "completed_by": 6,
            "result": [{"value": {"labels": ["drone"], "sequence": _seq(500, stride=2)}}],
        }],
    }]
    data_dir = _make_dataset(tmp_path, tasks, task_number=1)
    ledger = PayoutLedger(tmp_path / "ledger.db")
    cfg = AppConfig()

    # 1st run: PASS & commit
    r1 = run_batch_qa(data_dir, [200], cfg, ledger)
    assert r1["gate_status"] == "PASS"
    rec = r1["records"][0]
    ledger.commit_run("run_1", [200], r1["snapshot_updated_at"], r1["config_sha256"], [{
        "annotation_id": rec.annotation_id, "project_id": rec.project_id, "task_id": rec.task_id,
        "user_id": rec.user_id, "modality": rec.modality, "billable_units": rec.billable_units,
        "base_uah": rec.base_uah, "created_at": rec.created_at,
    }])

    # 2nd run same annotation -> SKIPPED_ALREADY_PAID (0 UAH, PASS)
    r2 = run_batch_qa(data_dir, [200], cfg, ledger)
    assert r2["gate_status"] == "PASS"
    assert r2["records"][0].status == "SKIPPED_ALREADY_PAID"
    assert r2["user_payouts"][0]["approved_base_uah"] == 0.0

    # 3rd run new annotation ID on same already-paid task -> BLK-06 (BLOCKED)
    tasks[0]["annotations"][0]["id"] = 501
    _make_dataset(tmp_path, tasks, task_number=1)
    r3 = run_batch_qa(data_dir, [200], cfg, ledger)
    assert r3["gate_status"] == "BLOCKED"
    assert any(i.code == "BLK-06" for i in r3["issues"])
