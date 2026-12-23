import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

import yaml
from dotenv import load_dotenv

from .engine import run_batch_qa
from .ledger import PayoutLedger
from .profiles import (
    load_preset,
    print_live_ls_projects,
    print_profiles_and_presets,
    print_snapshot_projects,
    resolve_app_config,
    run_snapshot_sync,
)
from .reporter import write_reports


def _parse_int_csv(raw: str) -> set[int]:
    return {int(x.strip()) for x in raw.split(",") if x.strip()}


def main() -> int:
    default_data_dir = Path.home() / "projects/annotators_report/data"
    default_env_file = Path.home() / "projects/annotators_report/.env"

    parser = argparse.ArgumentParser(
        description="Production Batch QA & Payout Verification Gate for Label Studio"
    )
    # Вибір проєкту / сценарію
    parser.add_argument("--project-id", type=int, action="append", help="LS Project ID (repeatable)")
    parser.add_argument("--preset", type=str, default=None, help="Named project preset from configs/projects.yaml")
    parser.add_argument("--profile", type=str, default=None, help="Scenario profile name or YAML path")
    parser.add_argument("--set", dest="set_overrides", action="append", default=[], help="Override config param: section.key=value (repeatable)")

    # Синхронізація снапшоту
    parser.add_argument("--sync", action="store_true", help="Refresh Parquet snapshot (runs update_data.py in sync_dir) before audit")
    parser.add_argument("--sync-dir", type=Path, default=None, help="Working directory for --sync (default: parent of --data-dir)")
    parser.add_argument("--sync-cmd", type=str, default=None, help="Custom shell-split command for --sync (e.g. 'uv run python update_data.py')")

    # Шляхи до конфігів і даних
    parser.add_argument("--config", type=Path, default=Path("config.yaml"), help="Base config YAML")
    parser.add_argument("--profiles-dir", type=Path, default=Path("configs/profiles"), help="Directory with scenario profiles")
    parser.add_argument("--projects-file", type=Path, default=Path("configs/projects.yaml"), help="Project presets registry YAML")
    parser.add_argument("--data-dir", type=Path, default=None, help=f"Parquet snapshot dir (default: {default_data_dir})")
    parser.add_argument("--env-file", type=Path, default=None, help=f"Env file with LABEL_STUDIO_URL (default: {default_env_file})")
    parser.add_argument("--ledger", type=Path, default=Path("ledger.db"))
    parser.add_argument("--out-dir", type=Path, default=Path("reports"))

    # Фільтри та прапорці QA
    parser.add_argument("--date-from", type=str, default=None, help="Filter annotation.created_at >= YYYY-MM-DD")
    parser.add_argument("--date-to", type=str, default=None, help="Filter annotation.created_at <= YYYY-MM-DD")
    parser.add_argument("--allow-partial", action="store_true", help="Disable BLK-05 100%% completion gate")
    parser.add_argument("--approve-anomalies", type=str, default="", help="Comma-separated task_ids approved after manual review")
    parser.add_argument("--anonymize", action="store_true", help="Mask user emails and project titles in outputs")
    parser.add_argument("--commit-payout", action="store_true", help="Lock APPROVED items into SQLite ledger (refused if BLOCKED)")
    parser.add_argument("--notes", type=str, default="", help="Optional audit note for ledger run")

    # Команди перегляду без запуску аудиту
    parser.add_argument("--list-profiles", action="store_true", help="List available scenario profiles and project presets")
    parser.add_argument("--list-projects", action="store_true", help="List projects from local Parquet snapshot")
    parser.add_argument("--list-live-projects", action="store_true", help="List live projects directly from Label Studio API")
    parser.add_argument("--show-config", action="store_true", help="Print effective merged YAML config and exit")
    args = parser.parse_args()

    # 1. Завантаження пресету (якщо передано --preset)
    preset_data: dict = {}
    if args.preset:
        preset_data = load_preset(args.preset, args.projects_file)

    data_dir = args.data_dir or (Path(preset_data["data_dir"]).expanduser() if preset_data.get("data_dir") else default_data_dir)
    env_file = args.env_file or (Path(preset_data["env_file"]).expanduser() if preset_data.get("env_file") else default_env_file)
    sync_dir = args.sync_dir or (Path(preset_data["sync_dir"]).expanduser() if preset_data.get("sync_dir") else None)
    sync_cmd = args.sync_cmd or preset_data.get("sync_cmd")

    # 2. Режими перегляду (discovery)
    if args.list_profiles:
        print_profiles_and_presets(args.profiles_dir, args.projects_file)
        return 0
    if args.list_live_projects:
        print_live_ls_projects(env_file)
        return 0
    if args.list_projects:
        if args.sync:
            run_snapshot_sync(data_dir=data_dir, sync_dir=sync_dir, sync_cmd=sync_cmd)
        print_snapshot_projects(data_dir)
        return 0

    # 3. Збірка та валідація підсумкової конфігурації ДО синхронізації
    effective_profile = args.profile or preset_data.get("profile")
    cfg, merged_dict, applied_layers = resolve_app_config(
        base_config_path=args.config,
        profile_ref=effective_profile,
        profiles_dir=args.profiles_dir,
        preset_overrides=preset_data.get("overrides"),
        cli_set_items=args.set_overrides,
    )

    if args.show_config:
        print(f"# Applied layers: {' -> '.join(applied_layers)}")
        print(yaml.safe_dump(merged_dict, sort_keys=False, allow_unicode=True))
        return 0

    # 4. Визначення project_ids та синхронізація (якщо передано --sync)
    project_ids = args.project_id or [int(x) for x in preset_data.get("project_ids", [])]
    if not project_ids:
        parser.error("Вкажіть --project-id або --preset (або скористайтесь --list-projects / --list-profiles).")

    if args.sync:
        run_snapshot_sync(data_dir=data_dir, sync_dir=sync_dir, sync_cmd=sync_cmd)

    if env_file.exists():
        load_dotenv(env_file)
    ls_url = os.getenv("LABEL_STUDIO_URL", "")

    allow_partial = bool(args.allow_partial or preset_data.get("allow_partial", False))
    date_from = args.date_from or preset_data.get("date_from")
    date_to = args.date_to or preset_data.get("date_to")
    notes = args.notes or str(preset_data.get("notes") or "")

    preset_anom = {int(x) for x in (preset_data.get("approve_anomalies") or [])}
    approved_anom = preset_anom | _parse_int_csv(args.approve_anomalies)

    ledger = PayoutLedger(args.ledger)
    result = run_batch_qa(
        data_dir=data_dir,
        project_ids=project_ids,
        cfg=cfg,
        ledger=ledger,
        ls_base_url=ls_url,
        date_from=date_from,
        date_to=date_to,
        allow_partial=allow_partial,
        approve_anomaly_tasks=approved_anom,
    )

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    pids_tag = "_".join(f"P{p}" for p in sorted(project_ids))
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
                    project_ids=project_ids,
                    snapshot_updated_at=result["snapshot_updated_at"],
                    config_sha256=result["config_sha256"],
                    items=approved_items,
                    notes=notes,
                )
                committed = True
                print(f"[COMMITTED] Locked {n} approved annotations in {args.ledger} under run '{run_id}'.")

    run_dir = write_reports(result, args.out_dir, run_id, anonymize=args.anonymize, committed=committed)
    print(f"[CONFIG] {' -> '.join(applied_layers)}")
    print(f"[{result['gate_status']}] Report saved to: {run_dir}")
    print(
        f"  Snapshot: {result['snapshot_updated_at']} | "
        f"Blockers: {result['blockers_count']} | Warnings: {result['warnings_count']} | "
        f"QC Queue: {len(result['spot_check_queue'])}"
    )
    return 0 if result["gate_status"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
