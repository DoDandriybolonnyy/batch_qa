import csv
import json
from collections import Counter
from pathlib import Path
from typing import Any

RULE_DESCRIPTIONS: dict[str, str] = {
    "BLK-01": "Technical/forbidden label leftover (e.g., `auto_*`) — return to annotator to relabel.",
    "BLK-02": "Duplicate active annotations on the same task (`Anns > 1`) — cancel extra copy in LS.",
    "BLK-03": "Label outside allowed taxonomy (`allowed_labels`) — fix class name before export.",
    "BLK-04": "Critical invalid geometry (`w<=0`, `h<=0`, `NaN`, or off-canvas) — fix or remove box.",
    "BLK-05": "Incomplete project (`annotated < total_tasks`) — finish tasks or run with `--allow-partial`.",
    "BLK-06": "New annotation on an already-paid task — blocked by ledger to prevent double payout.",
    "WRN-01": "SAM 3 keyframe anomaly above limit — payout held until review (`--approve-anomalies`).",
    "WRN-03": "Suspiciously fast video annotation (`lead_time` below floor) — prioritize in spot-check QC.",
    "WRN-04": "Empty annotation result — verify true negative vs. skipped task in QC.",
    "WRN-05": "Track/box hygiene (single-frame track or micro-box) — inspect for stray clicks in QC.",
    "WRN-06": "High rework/cancellation rate — disables automatic QC bonus recommendation.",
    "WRN-07": "Filename violates naming regex — verify `scene_group` / intake naming compliance.",
    "WRN-08": "Mild box drift past frame edge (0.5–10%) — non-blocking; clamp coordinates on export.",
    "WRN-09": "Excluded/service account has active annotation — omitted from student payout sheet.",
}


def _fmt_user(uid: int | None, users_map: dict[int, dict], anonymize: bool) -> str:
    if uid is None or uid < 0:
        return "UNKNOWN"
    if anonymize:
        return f"U#{uid}"
    u = users_map.get(uid) or {}
    uname = u.get("username") or f"U#{uid}"
    email = u.get("email") or ""
    return f"{uname} ({email})" if email else uname


def _fmt_proj(pid: int, projects_map: dict[int, dict], anonymize: bool) -> str:
    if anonymize:
        return f"P#{pid}"
    title = (projects_map.get(pid) or {}).get("title") or ""
    return f"P#{pid} ({title})" if title else f"P#{pid}"


def write_reports(
    result: dict[str, Any],
    out_dir: Path,
    run_id: str,
    anonymize: bool = False,
    committed: bool = False,
) -> Path:
    run_dir = out_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    users_map = result["users_map"]
    projects_map = result["projects_map"]

    # 1. issues_detail.csv
    with open(run_dir / "issues_detail.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["severity", "code", "project", "task_id", "annotation_id", "annotator", "message", "ls_url"])
        for iss in result["issues"]:
            w.writerow([
                iss.severity,
                iss.code,
                _fmt_proj(iss.project_id, projects_map, anonymize),
                iss.task_id or "",
                iss.annotation_id or "",
                _fmt_user(iss.user_id, users_map, anonymize),
                iss.message,
                "" if anonymize else iss.ls_url,
            ])

    # 2. spot_check_queue.csv
    with open(run_dir / "spot_check_queue.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["priority", "project", "task_id", "annotator", "reason", "ls_url", "qc_verdict", "qc_notes"])
        for item in result["spot_check_queue"]:
            w.writerow([
                item["priority"],
                _fmt_proj(item["project_id"], projects_map, anonymize),
                item["task_id"],
                _fmt_user(item["user_id"], users_map, anonymize),
                item["reason"],
                "" if anonymize else item["ls_url"],
                item["qc_verdict"],
                item["qc_notes"],
            ])

    # 3. payout_sheet.csv
    with open(run_dir / "payout_sheet.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        cols = [
            "annotator", "approved_tasks", "held_tasks", "blocked_tasks", "skipped_paid_tasks",
            "billable_units", "cap2h_hours", "rework_rate_pct",
            "approved_base_uah", "held_base_uah", "blocked_base_uah",
            "potential_qc_bonus_uah", "total_ready_uah", "bonus_eligible",
        ]
        w.writerow(cols)
        for row in result["user_payouts"]:
            w.writerow([
                _fmt_user(row["user_id"], users_map, anonymize),
                row["approved_tasks"], row["held_tasks"], row["blocked_tasks"], row["skipped_paid_tasks"],
                row["billable_units"], row["cap2h_hours"], row["rework_rate_pct"],
                row["approved_base_uah"], row["held_base_uah"], row["blocked_base_uah"],
                row["potential_qc_bonus_uah"], row["total_ready_uah"], row["bonus_eligible"],
            ])

    # 4. qa_summary.md
    code_counts = Counter((i.severity, i.code) for i in result["issues"])
    tot_app = sum(r["approved_base_uah"] for r in result["user_payouts"])
    tot_hold = sum(r["held_base_uah"] for r in result["user_payouts"])
    tot_blk = sum(r["blocked_base_uah"] for r in result["user_payouts"])
    tot_bonus = sum(r["potential_qc_bonus_uah"] for r in result["user_payouts"])
    tot_ready = sum(r["total_ready_uah"] for r in result["user_payouts"])

    lines = [
        f"# Batch QA & Payout Gate Report — `{run_id}`",
        "",
        f"- **Gate Status:** `{result['gate_status']}` ({result['blockers_count']} blockers, {result['warnings_count']} warnings)",
        f"- **Ledger Committed:** `{committed}`",
        f"- **Snapshot Updated:** `{result['snapshot_updated_at']}`",
        f"- **Projects:** {', '.join(_fmt_proj(p, projects_map, anonymize) for p in result['project_ids'])}",
        f"- **Video KF Median / Effective Hold Limit:** `{result['batch_median_kf']:.0f}` / `{result['effective_kf_limit']}` KF",
        f"- **Spot-Check Queue Size:** `{len(result['spot_check_queue'])}` tasks",
        "",
        "## 1. Project Completeness",
        "",
        "| Project | Annotated | Total Tasks | Completion |",
        "| :--- | :---: | :---: | :---: |",
    ]
    for pid, st in result["proj_completeness"].items():
        pct = (st["annotated"] / st["total"] * 100.0) if st["total"] else 0.0
        lines.append(f"| {_fmt_proj(pid, projects_map, anonymize)} | {st['annotated']} | {st['total']} | {pct:.1f}% |")

    lines += ["", "## 2. Rule Findings Summary", ""]
    if code_counts:
        lines += [
            "| Severity | Rule Code | Count | Description & Action |",
            "| :---: | :---: | :---: | :--- |",
        ]
        for (sev, code), cnt in sorted(code_counts.items()):
            desc = RULE_DESCRIPTIONS.get(code, "See `issues_detail.csv` for details.")
            lines.append(f"| {sev} | `{code}` | {cnt} | {desc} |")
    else:
        lines.append("All QA checks passed with 0 issues.")

    lines += [
        "",
        "## 3. Payout Breakdown (UAH)",
        "",
        "| Annotator | Approved | Held | Blocked | Skipped | Cap2H | Base (UAH) | Hold (UAH) | QC Bonus | Total Ready |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in result["user_payouts"]:
        lines.append(
            f"| {_fmt_user(r['user_id'], users_map, anonymize)} | {r['approved_tasks']} | {r['held_tasks']} | "
            f"{r['blocked_tasks']} | {r['skipped_paid_tasks']} | {r['cap2h_hours']:.1f} | "
            f"{r['approved_base_uah']:.2f} | {r['held_base_uah']:.2f} | {r['potential_qc_bonus_uah']:.2f} | "
            f"**{r['total_ready_uah']:.2f}** |"
        )
    lines.append(
        f"| **TOTAL** | — | — | — | — | — | **{tot_app:.2f}** | **{tot_hold:.2f}** | "
        f"**{tot_bonus:.2f}** | **{tot_ready:.2f}** |"
    )
    if tot_blk > 0:
        lines.append(f"\n> **Blocked amount excluded from payout:** `{tot_blk:.2f} UAH` (resolve `BLOCKER` issues first).")

    (run_dir / "qa_summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 5. manifest.json
    manifest = {
        "run_id": run_id,
        "gate_status": result["gate_status"],
        "committed": committed,
        "snapshot_updated_at": result["snapshot_updated_at"],
        "project_ids": result["project_ids"],
        "config_sha256": result["config_sha256"],
        "blockers_count": result["blockers_count"],
        "warnings_count": result["warnings_count"],
        "totals_uah": {
            "approved_base": round(tot_app, 2),
            "held_base": round(tot_hold, 2),
            "blocked_base": round(tot_blk, 2),
            "potential_qc_bonus": round(tot_bonus, 2),
            "total_ready": round(tot_ready, 2),
        },
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return run_dir
