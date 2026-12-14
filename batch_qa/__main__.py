import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from .config import load_config
from .engine import run_batch_qa
from .ledger import PayoutLedger
from .reporter import write_reports


def main() -> int:
    parser = argparse.ArgumentParser(description="Production Batch QA & Payout Verification Gate for Label Studio")
    parser.add_argument("--project-id", type=int, action="append", required=True, help="LS Project ID (repeatable)")
    parser.add_argument("--data-dir", type=Path, default=Path.home() / "projects/annotators_report/data")
    parser.add_argument("--env-file", type=Path, default=Path.home() / "projects/annotators_report/.env")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("--ledger", type=Path, default=Path("ledger.db"))
    parser.add_argument("--out-dir", type=Path, default=Path("reports"))
    parser.add_argument("--date-from", type=str, default=None, help="Filter annotation.created_at >= YYYY-MM-DD")
    parser.add_argument("--date-to", type=str, default=None, help="Filter annotation.created_at <= YYYY-MM-DD")
    parser.add_argument("--allow-partial", action="store_true", help="Disable BLK-05 100% completion gate")
    parser.add_argument("--approve-anomalies", type=str, default="", help="Comma-separated task_ids approved after manual review")
    parser.add_argument("--anonymize", action="store_true", help="Mask user emails and project titles in outputs")
    parser.add_argument("--commit-payout", action="store_true", help="Lock APPROVED items into SQLite ledger (refused if BLOCKED)")
    parser.add_argument("--notes", type=str, default="", help="Optional audit note for ledger run")
    args = parser.parse_args()

    if args.env_file.exists():
        load_dotenv(args.env_file)
    ls_url = os.getenv("LABEL_STUDIO_URL", "")

    cfg = load_config(args.config)
    ledger = PayoutLedger(args.ledger)
    approved_anom = {int(x.strip()) for x in args.approve_anomalies.split(",") if x.strip()}

    result = run_batch_qa(
        data_dir=args.data_dir,
        project_ids=args.project_id,
        cfg=cfg,
        ledger=ledger,
        ls_base_url=ls_url,
        date_from=args.date_from,
        date_to=args.date_to,
        allow_partial=args.allow_partial,
        approve_anomaly_tasks=approved_anom,
    )

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    pids_tag = "_".join(f"P{p}" for p in sorted(args.project_id))
    run_id = f"{pids_tag}_{ts}"

    committed = False
    if args.commit_payout:
        if result["gate_status"] != "PASS":
            print(f"[REFUSED] Cannot commit payout: {result['blockers_count']} BLOCKER(s) detected.", file=sys.stderr)
        else:
            approved_items = [
                {
                    "annotation_id": r.annotation_id,
                    "project_id": r.project_id,
                    "task_id": r.task_id,
                    "user_id": r.user_id,
                    "modality": r.modality,
                    "billable_units": r.billable_units,
                    "base_uah": r.base_uah,
                    "created_at": r.created_at,
                }
                for r in result["records"]
                if r.status == "APPROVED"
            ]
            if not approved_items:
                print("[INFO] No new APPROVED items to commit (all skipped or held).")
            else:
                n = ledger.commit_run(
                    run_id=run_id,
                    project_ids=args.project_id,
                    snapshot_updated_at=result["snapshot_updated_at"],
                    config_sha256=result["config_sha256"],
                    items=approved_items,
                    notes=args.notes,
                )
                committed = True
                print(f"[COMMITTED] Locked {n} approved annotations in {args.ledger} under run '{run_id}'.")

    run_dir = write_reports(result, args.out_dir, run_id, anonymize=args.anonymize, committed=committed)
    print(f"[{result['gate_status']}] Report saved to: {run_dir}")
    print(f"  Blockers: {result['blockers_count']} | Warnings: {result['warnings_count']} | QC Queue: {len(result['spot_check_queue'])}")
    return 0 if result["gate_status"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
