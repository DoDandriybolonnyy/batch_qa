import hashlib
import math
import random
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from .config import AppConfig
from .ledger import PayoutLedger


@dataclass
class Issue:
    severity: str  # BLOCKER | WARNING
    code: str
    project_id: int
    task_id: int | None
    annotation_id: int | None
    user_id: int | None
    message: str
    ls_url: str = ""


@dataclass
class BillableRecord:
    project_id: int
    task_id: int
    annotation_id: int
    user_id: int
    modality: str  # VID | IMG
    billable_units: int
    base_uah: float
    created_at: str
    lead_time_cap_sec: float
    kf_count: int
    dense_ratio: float
    status: str  # APPROVED | HOLD_ANOMALY | BLOCKED | SKIPPED_ALREADY_PAID
    reasons: list[str] = field(default_factory=list)


def _parse_dt(val: Any) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.replace(tzinfo=None)
    s = str(val).strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        try:
            return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return None


def _to_iso_date(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    return str(val)[:10]


def _extract_uid(ann: dict) -> int | None:
    uid = ann.get("completed_by")
    if isinstance(uid, dict):
        uid = uid.get("id")
    if uid is not None:
        return int(uid)
    cu = ann.get("created_username") or ""
    if "," in cu:
        try:
            return int(cu.split(",")[1].strip())
        except ValueError:
            return None
    return None


def _extract_labels(val: dict) -> list[str]:
    out = []
    for key in ("labels", "rectanglelabels", "polygonlabels", "keypointlabels", "choices"):
        v = val.get(key)
        if isinstance(v, list):
            out.extend(str(x) for x in v if x is not None)
    return out


def _task_url(ls_base_url: str, project_id: int, task_id: int | None) -> str:
    if not ls_base_url or task_id is None:
        return ""
    return f"{ls_base_url.rstrip('/')}/projects/{project_id}/data?task={task_id}"


def _check_geom(
    x: Any,
    y: Any,
    w: Any,
    h: Any,
    warn_tol: float,
    blk_tol: float,
    min_dim: float,
) -> tuple[list[str], list[str], list[str]]:
    """Повертає (blocker_errs, warn_edge_errs, micro_errs)."""
    blk, edge, micro = [], [], []
    try:
        xf, yf, wf, hf = float(x), float(y), float(w), float(h)
    except (TypeError, ValueError):
        return (["non-numeric geometry"], [], [])
    if any(math.isnan(v) or math.isinf(v) for v in (xf, yf, wf, hf)):
        return (["NaN/Inf geometry"], [], [])

    if wf <= 0 or hf <= 0:
        blk.append(f"degenerate box w={wf:.2f}, h={hf:.2f}")
    elif wf < min_dim or hf < min_dim:
        micro.append(f"micro box w={wf:.2f}%, h={hf:.2f}%")

    if (xf + wf) <= 0.0 or (yf + hf) <= 0.0 or xf >= 100.0 or yf >= 100.0:
        blk.append(f"off-canvas box ({xf:.1f},{yf:.1f},{wf:.1f},{hf:.1f})")
    elif (
        xf < -blk_tol
        or yf < -blk_tol
        or (xf + wf) > (100.0 + blk_tol)
        or (yf + hf) > (100.0 + blk_tol)
    ):
        blk.append(f"severe out-of-bounds ({xf:.1f},{yf:.1f},{wf:.1f},{hf:.1f})")
    elif (
        xf < -warn_tol
        or yf < -warn_tol
        or (xf + wf) > (100.0 + warn_tol)
        or (yf + hf) > (100.0 + warn_tol)
    ):
        edge.append(f"edge drift ({xf:.1f},{yf:.1f},{wf:.1f},{hf:.1f})")

    return blk, edge, micro


def _format_dup_message(anns_in_window: list[tuple[dict, int | None, str]], cap_sec: float) -> str:
    enriched = []
    for a, uid, _ in anns_in_window:
        dt = _parse_dt(a.get("created_at"))
        lt = float(a.get("lead_time") or 0.0)
        start_dt = (dt - timedelta(seconds=min(lt, cap_sec))) if dt else None
        kf = sum(
            len(((r.get("value") or {}).get("sequence") or []))
            for r in (a.get("result") or [])
            if isinstance(r, dict)
        )
        enriched.append((dt or datetime.min, start_dt, int(a["id"]), uid, lt, kf))

    enriched.sort(key=lambda item: (item[0], item[2]))
    overlap = False
    for i in range(1, len(enriched)):
        prev_end = enriched[i - 1][0]
        curr_start = enriched[i][1]
        if prev_end != datetime.min and curr_start is not None and curr_start < prev_end:
            overlap = True
            break

    tag = " [CONCURRENT_OVERLAP]" if overlap else ""
    parts = []
    for dt, _, aid, uid, lt, kf in enriched:
        ts = dt.strftime("%Y-%m-%d %H:%M:%S") if dt != datetime.min else "?"
        parts.append(f"ann={aid} U#{uid} @ {ts} (lt={lt:.0f}s, kf={kf})")
    return f"Duplicate active annotations{tag}: " + " | ".join(parts)


def run_batch_qa(
    data_dir: Path,
    project_ids: list[int],
    cfg: AppConfig,
    ledger: PayoutLedger,
    ls_base_url: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
    allow_partial: bool = False,
    approve_anomaly_tasks: set[int] | None = None,
    seed: int = 42,
) -> dict[str, Any]:
    approve_anomaly_tasks = approve_anomaly_tasks or set()
    tasks_raw = pl.read_parquet(data_dir / "tasks.parquet").to_dicts()
    users_raw = pl.read_parquet(data_dir / "users.parquet").to_dicts()
    projects_raw = pl.read_parquet(data_dir / "projects.parquet").to_dicts()
    meta_raw = pl.read_parquet(data_dir / "metadata.parquet").to_dicts()

    snapshot_ts = meta_raw[0].get("last_updated", "") if meta_raw else ""
    users_map = {int(u["id"]): u for u in users_raw}
    projects_map = {int(p["id"]): p for p in projects_raw}
    proj_set = set(project_ids)
    exclude_uids = set(cfg.qa.exclude_user_ids)

    missing_pids = [pid for pid in project_ids if pid not in projects_map]
    if missing_pids:
        raise ValueError(f"Project ID(s) not found in projects.parquet: {missing_pids}")

    paid_by_ann, paid_by_task = ledger.get_paid_lookup(project_ids)
    fname_re = re.compile(cfg.qa.filename_regex) if cfg.qa.filename_regex else None

    issues: list[Issue] = []
    records: list[BillableRecord] = []
    rework_counts = defaultdict(int)
    active_counts = defaultdict(int)
    annotated_tasks_per_proj = defaultdict(set)
    proj_tasks = [t for t in tasks_raw if int(t.get("project") or -1) in proj_set]

    # Прохід 1: медіана кейфреймів батчу (без службових акаунтів)
    batch_vid_kfs: list[int] = []
    for t in proj_tasks:
        if not (t.get("data") or {}).get("video"):
            continue
        for a in (t.get("annotations") or []):
            if a.get("was_cancelled"):
                continue
            uid = _extract_uid(a)
            if uid in exclude_uids:
                continue
            c_date = _to_iso_date(a.get("created_at"))
            if date_from and c_date < date_from:
                continue
            if date_to and c_date > date_to:
                continue
            kf = sum(
                len(((r.get("value") or {}).get("sequence") or []))
                for r in (a.get("result") or [])
                if isinstance(r, dict)
            )
            if kf > 0:
                batch_vid_kfs.append(kf)

    batch_med_kf = statistics.median(batch_vid_kfs) if batch_vid_kfs else 0.0
    if batch_med_kf >= cfg.qa.min_median_for_multiplier:
        dynamic_limit = max(800, int(batch_med_kf * cfg.qa.kf_median_multiplier_hold))
        effective_kf_limit = min(cfg.qa.max_kf_per_clip_hold, dynamic_limit)
    else:
        effective_kf_limit = cfg.qa.max_kf_per_clip_hold

    allowed_set = set(cfg.qa.allowed_labels)

    # Прохід 2: повна перевірка кожної задачі та анотації
    for t in proj_tasks:
        pid = int(t["project"])
        tid = int(t["id"])
        data_obj = t.get("data") or {}
        media_path = str(data_obj.get("video") or data_obj.get("image") or "")
        is_vid = bool(data_obj.get("video"))
        modality = "VID" if is_vid else "IMG"
        url = _task_url(ls_base_url, pid, tid)

        if fname_re and media_path:
            fname = Path(media_path).name
            if not fname_re.search(fname):
                issues.append(Issue(
                    severity="WARNING", code="WRN-07", project_id=pid, task_id=tid,
                    annotation_id=None, user_id=None,
                    message=f"Filename '{fname}' violates naming regex '{cfg.qa.filename_regex}'",
                    ls_url=url,
                ))

        anns_in_window = []
        for a in (t.get("annotations") or []):
            c_date = _to_iso_date(a.get("created_at"))
            if date_from and c_date < date_from:
                continue
            if date_to and c_date > date_to:
                continue
            uid = _extract_uid(a)
            if a.get("was_cancelled"):
                if uid is not None and uid not in exclude_uids:
                    rework_counts[uid] += 1
                continue
            if uid in exclude_uids:
                issues.append(Issue(
                    severity="WARNING", code="WRN-09", project_id=pid, task_id=tid,
                    annotation_id=int(a["id"]), user_id=uid,
                    message=f"Excluded/service account U#{uid} has active ann {a['id']} (omitted from payouts)",
                    ls_url=url,
                ))
                continue
            anns_in_window.append((a, uid, c_date))

        if not anns_in_window:
            continue

        annotated_tasks_per_proj[pid].add(tid)

        # BLK-02: дублікати активних анотацій із хронологією та перевіркою перетину
        is_dup_task = len(anns_in_window) > 1
        if is_dup_task:
            first_ann = min(anns_in_window, key=lambda x: (_parse_dt(x[0].get("created_at")) or datetime.min, int(x[0]["id"])))
            issues.append(Issue(
                severity="BLOCKER", code="BLK-02", project_id=pid, task_id=tid,
                annotation_id=int(first_ann[0]["id"]), user_id=first_ann[1],
                message=_format_dup_message(anns_in_window, cfg.qa.lead_time_cap_sec),
                ls_url=url,
            ))

        for a, uid, c_date in anns_in_window:
            aid = int(a["id"])
            if uid is not None:
                active_counts[uid] += 1

            if aid in paid_by_ann:
                prev_run = paid_by_ann[aid]
                records.append(BillableRecord(
                    project_id=pid, task_id=tid, annotation_id=aid, user_id=uid or -1,
                    modality=modality, billable_units=0, base_uah=0.0, created_at=c_date,
                    lead_time_cap_sec=0.0, kf_count=0, dense_ratio=0.0,
                    status="SKIPPED_ALREADY_PAID", reasons=[f"paid:{prev_run}"],
                ))
                continue

            task_blockers: list[str] = []
            task_holds: list[str] = []

            if (pid, tid) in paid_by_task:
                prev_aid, prev_run = paid_by_task[(pid, tid)]
                task_blockers.append("BLK-06")
                issues.append(Issue(
                    severity="BLOCKER", code="BLK-06", project_id=pid, task_id=tid,
                    annotation_id=aid, user_id=uid,
                    message=f"New ann {aid} on task already paid via ann {prev_aid} in run '{prev_run}'",
                    ls_url=url,
                ))

            if is_dup_task:
                task_blockers.append("BLK-02")

            res_list = a.get("result") or []
            if not res_list:
                issues.append(Issue(
                    severity="WARNING", code="WRN-04", project_id=pid, task_id=tid,
                    annotation_id=aid, user_id=uid,
                    message="Empty annotation result (verify true negative vs skipped task)",
                    ls_url=url,
                ))

            total_kf = 0
            tracks_count = 0
            uniq_frames: set[int] = set()
            total_steps = 0
            dense_steps = 0
            geom_blk_count = 0
            geom_edge_count = 0
            geom_micro_count = 0
            orphan_tracks = 0

            for r in res_list:
                if not isinstance(r, dict):
                    continue
                val = r.get("value") or {}
                if not isinstance(val, dict):
                    continue

                for lbl in _extract_labels(val):
                    if any(lbl.startswith(pref) for pref in cfg.qa.forbidden_label_prefixes):
                        task_blockers.append("BLK-01")
                        issues.append(Issue(
                            severity="BLOCKER", code="BLK-01", project_id=pid, task_id=tid,
                            annotation_id=aid, user_id=uid,
                            message=f"Technical/forbidden label leftover: '{lbl}'",
                            ls_url=url,
                        ))
                    elif allowed_set and lbl not in allowed_set:
                        task_blockers.append("BLK-03")
                        issues.append(Issue(
                            severity="BLOCKER", code="BLK-03", project_id=pid, task_id=tid,
                            annotation_id=aid, user_id=uid,
                            message=f"Disallowed label '{lbl}' not in taxonomy whitelist",
                            ls_url=url,
                        ))

                seq = val.get("sequence")
                if isinstance(seq, list):
                    tracks_count += 1
                    total_kf += len(seq)
                    if 0 < len(seq) < cfg.qa.min_track_frames:
                        orphan_tracks += 1
                    frames = []
                    for pt in seq:
                        if not isinstance(pt, dict):
                            continue
                        fr = pt.get("frame")
                        if fr is not None:
                            f_int = int(fr)
                            frames.append(f_int)
                            uniq_frames.add(f_int)
                        b_e, ed_e, m_e = _check_geom(
                            pt.get("x"), pt.get("y"), pt.get("width"), pt.get("height"),
                            cfg.qa.geom_warn_tolerance, cfg.qa.geom_blocker_tolerance, cfg.qa.min_box_dim_pct,
                        )
                        geom_blk_count += len(b_e)
                        geom_edge_count += len(ed_e)
                        geom_micro_count += len(m_e)
                    if len(frames) >= 2:
                        frames.sort()
                        for i in range(1, len(frames)):
                            total_steps += 1
                            step = frames[i] - frames[i - 1]
                            if 1 <= step <= cfg.qa.sam_dense_max_stride:
                                dense_steps += 1
                elif "x" in val and "width" in val:
                    b_e, ed_e, m_e = _check_geom(
                        val.get("x"), val.get("y"), val.get("width"), val.get("height"),
                        cfg.qa.geom_warn_tolerance, cfg.qa.geom_blocker_tolerance, cfg.qa.min_box_dim_pct,
                    )
                    geom_blk_count += len(b_e)
                    geom_edge_count += len(ed_e)
                    geom_micro_count += len(m_e)

            if geom_blk_count > 0:
                task_blockers.append("BLK-04")
                issues.append(Issue(
                    severity="BLOCKER", code="BLK-04", project_id=pid, task_id=tid,
                    annotation_id=aid, user_id=uid,
                    message=f"Critical invalid geometry (degenerate/off-canvas/>{cfg.qa.geom_blocker_tolerance:.0f}%) in {geom_blk_count} box(es)",
                    ls_url=url,
                ))
            if geom_edge_count > 0:
                issues.append(Issue(
                    severity="WARNING", code="WRN-08", project_id=pid, task_id=tid,
                    annotation_id=aid, user_id=uid,
                    message=f"Mild frame-edge drift ({cfg.qa.geom_warn_tolerance}..{cfg.qa.geom_blocker_tolerance}%) in {geom_edge_count} box(es) — clamp on export",
                    ls_url=url,
                ))
            if geom_micro_count > 0 or orphan_tracks > 0:
                issues.append(Issue(
                    severity="WARNING", code="WRN-05", project_id=pid, task_id=tid,
                    annotation_id=aid, user_id=uid,
                    message=f"Track/box hygiene: {orphan_tracks} single-frame track(s), {geom_micro_count} micro-box(es)",
                    ls_url=url,
                ))

            dense_ratio = (dense_steps / total_steps) if total_steps > 0 else 0.0
            lt_raw = float(a.get("lead_time") or 0.0)
            lt_cap = min(lt_raw, cfg.qa.lead_time_cap_sec)

            if is_vid and total_kf > 0 and 0 < lt_raw < cfg.qa.min_video_lead_time_sec:
                issues.append(Issue(
                    severity="WARNING", code="WRN-03", project_id=pid, task_id=tid,
                    annotation_id=aid, user_id=uid,
                    message=f"Suspiciously fast video annotation: lead_time={lt_raw:.1f}s ({total_kf} KF)",
                    ls_url=url,
                ))

            if is_vid and total_kf > effective_kf_limit:
                issues.append(Issue(
                    severity="WARNING", code="WRN-01", project_id=pid, task_id=tid,
                    annotation_id=aid, user_id=uid,
                    message=(
                        f"Keyframe anomaly: {total_kf} KF > limit {effective_kf_limit} "
                        f"(tracks={tracks_count}, uniq_frames={len(uniq_frames)}, "
                        f"sam_dense<={cfg.qa.sam_dense_max_stride}={dense_ratio:.0%}, batch_med={batch_med_kf:.0f})"
                    ),
                    ls_url=url,
                ))
                if tid not in approve_anomaly_tasks:
                    task_holds.append(f"WRN-01:{total_kf}KF")

            if is_vid:
                units = total_kf
                base_uah = round((units / 1000.0) * cfg.tariffs.vid_rate_per_1000_kf, 2)
            else:
                units = len(res_list) if cfg.tariffs.img_billing_unit == "object" else 1
                base_uah = round((units / 1000.0) * cfg.tariffs.img_rate_per_1000, 2)

            if task_blockers:
                status = "BLOCKED"
            elif task_holds:
                status = "HOLD_ANOMALY"
            else:
                status = "APPROVED"

            records.append(BillableRecord(
                project_id=pid, task_id=tid, annotation_id=aid, user_id=uid or -1,
                modality=modality, billable_units=units, base_uah=base_uah, created_at=c_date,
                lead_time_cap_sec=lt_cap, kf_count=total_kf, dense_ratio=dense_ratio,
                status=status, reasons=task_blockers or task_holds,
            ))

    # BLK-05: перевірка 100% повноти проєкту
    proj_completeness = {}
    for pid in project_ids:
        total_t = int(projects_map[pid].get("task_number") or 0)
        done_t = len(annotated_tasks_per_proj[pid])
        proj_completeness[pid] = {"total": total_t, "annotated": done_t}
        if (
            cfg.qa.require_100pct_completion
            and not allow_partial
            and not date_from
            and not date_to
            and total_t > 0
            and done_t < total_t
        ):
            issues.append(Issue(
                severity="BLOCKER", code="BLK-05", project_id=pid, task_id=None,
                annotation_id=None, user_id=None,
                message=f"Incomplete project P#{pid}: {done_t}/{total_t} tasks annotated ({total_t - done_t} missing)",
                ls_url="",
            ))

    # WRN-06: rework rate по студентах
    for uid, canc in rework_counts.items():
        tot = canc + active_counts[uid]
        rate = canc / tot if tot > 0 else 0.0
        if rate > cfg.tariffs.max_rework_rate_for_bonus:
            issues.append(Issue(
                severity="WARNING", code="WRN-06", project_id=project_ids[0], task_id=None,
                annotation_id=None, user_id=uid,
                message=f"High rework/cancellation rate for U#{uid}: {canc}/{tot} ({rate:.1%})",
                ls_url="",
            ))

    # Стратифікована черга QC
    flagged_keys = {(iss.project_id, iss.task_id) for iss in issues if iss.task_id is not None}
    rng = random.Random(seed)
    spot_check_queue = []
    seen_qc = set()

    for iss in issues:
        if iss.task_id is None:
            continue
        k = (iss.project_id, iss.task_id)
        if k not in seen_qc:
            seen_qc.add(k)
            spot_check_queue.append({
                "priority": "HIGH_FLAGGED",
                "project_id": iss.project_id,
                "task_id": iss.task_id,
                "user_id": iss.user_id,
                "reason": f"{iss.severity}:{iss.code} | {iss.message}",
                "ls_url": iss.ls_url,
                "qc_verdict": "",
                "qc_notes": "",
            })

    clean_by_user = defaultdict(list)
    for rec in records:
        if (rec.project_id, rec.task_id) not in flagged_keys and rec.status == "APPROVED":
            clean_by_user[rec.user_id].append(rec)

    for uid, recs in sorted(clean_by_user.items()):
        n_sample = min(
            len(recs),
            max(cfg.qa.spot_check_min_per_user, round(len(recs) * cfg.qa.spot_check_sample_rate)),
        )
        for rec in (rng.sample(recs, n_sample) if n_sample > 0 else []):
            spot_check_queue.append({
                "priority": "RANDOM_QC",
                "project_id": rec.project_id,
                "task_id": rec.task_id,
                "user_id": uid,
                "reason": f"Stratified {cfg.qa.spot_check_sample_rate:.0%} sample ({rec.modality}, {rec.billable_units} units)",
                "ls_url": _task_url(ls_base_url, rec.project_id, rec.task_id),
                "qc_verdict": "",
                "qc_notes": "",
            })

    # Агрегація виплат
    by_user_recs = defaultdict(list)
    for r in records:
        by_user_recs[r.user_id].append(r)

    user_blockers = defaultdict(int)
    for iss in issues:
        if iss.severity == "BLOCKER" and iss.user_id is not None:
            user_blockers[iss.user_id] += 1

    user_payouts = []
    for uid, recs in sorted(by_user_recs.items()):
        approved = [r for r in recs if r.status == "APPROVED"]
        held = [r for r in recs if r.status == "HOLD_ANOMALY"]
        blocked = [r for r in recs if r.status == "BLOCKED"]
        skipped = [r for r in recs if r.status == "SKIPPED_ALREADY_PAID"]

        approved_uah = round(sum(r.base_uah for r in approved), 2)
        held_uah = round(sum(r.base_uah for r in held), 2)
        blocked_uah = round(sum(r.base_uah for r in blocked), 2)
        canc = rework_counts[uid]
        tot_attempts = canc + len(recs)
        rework_rate = (canc / tot_attempts) if tot_attempts > 0 else 0.0
        bonus_eligible = (
            len(approved) > 0
            and len(blocked) == 0
            and len(held) == 0
            and user_blockers[uid] == 0
            and rework_rate <= cfg.tariffs.max_rework_rate_for_bonus
        )
        qc_bonus_uah = round(approved_uah * cfg.tariffs.qc_bonus_pct, 2) if bonus_eligible else 0.0

        user_payouts.append({
            "user_id": uid,
            "approved_tasks": len(approved),
            "held_tasks": len(held),
            "blocked_tasks": len(blocked),
            "skipped_paid_tasks": len(skipped),
            "billable_units": sum(r.billable_units for r in approved),
            "cap2h_hours": round(sum(r.lead_time_cap_sec for r in recs) / 3600.0, 2),
            "rework_rate_pct": round(rework_rate * 100.0, 1),
            "approved_base_uah": approved_uah,
            "held_base_uah": held_uah,
            "blocked_base_uah": blocked_uah,
            "potential_qc_bonus_uah": qc_bonus_uah,
            "total_ready_uah": round(approved_uah + qc_bonus_uah, 2),
            "bonus_eligible": bonus_eligible,
        })

    blockers = [i for i in issues if i.severity == "BLOCKER"]
    warnings = [i for i in issues if i.severity == "WARNING"]

    return {
        "gate_status": "PASS" if not blockers else "BLOCKED",
        "snapshot_updated_at": snapshot_ts,
        "project_ids": project_ids,
        "projects_map": projects_map,
        "users_map": users_map,
        "proj_completeness": proj_completeness,
        "batch_median_kf": batch_med_kf,
        "effective_kf_limit": effective_kf_limit,
        "issues": issues,
        "blockers_count": len(blockers),
        "warnings_count": len(warnings),
        "records": records,
        "user_payouts": user_payouts,
        "spot_check_queue": spot_check_queue,
        "config_sha256": hashlib.sha256(cfg.model_dump_json().encode()).hexdigest()[:16],
    }
