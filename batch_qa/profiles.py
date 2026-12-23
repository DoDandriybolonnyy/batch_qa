"""Гнучке керування профілями, пресетами проєктів, CLI-оверрайдами, sync та discovery Label Studio."""
from __future__ import annotations

import copy
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

import polars as pl
import yaml
from dotenv import load_dotenv

from .config import AppConfig, load_config


def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Рекурсивно об'єднує словники, замінюючи списки й скаляри значеннями з patch."""
    out = copy.deepcopy(base)
    for key, val in (patch or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], val)
        else:
            out[key] = copy.deepcopy(val)
    return out


def load_yaml_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"YAML-файл не знайдено: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"Очікується YAML-словник у {path}, отримано {type(data).__name__}")
    return data


def resolve_profile_path(profile_ref: str, profiles_dir: Path) -> Path:
    direct = Path(profile_ref)
    if direct.is_file():
        return direct
    for ext in ("", ".yaml", ".yml"):
        candidate = profiles_dir / f"{profile_ref}{ext}"
        if candidate.is_file():
            return candidate
    available = sorted(p.stem for p in profiles_dir.glob("*.y*ml")) if profiles_dir.is_dir() else []
    raise FileNotFoundError(
        f"Профіль '{profile_ref}' не знайдено в {profiles_dir}. Доступні: {', '.join(available) or 'немає'}"
    )


def load_preset(preset_name: str, projects_file: Path) -> dict[str, Any]:
    raw = load_yaml_dict(projects_file)
    presets = raw.get("presets") or {}
    if preset_name not in presets:
        available = sorted(presets.keys())
        raise KeyError(
            f"Пресет '{preset_name}' не знайдено в {projects_file}. Доступні: {', '.join(available) or 'немає'}"
        )
    preset = presets[preset_name]
    if not isinstance(preset, dict):
        raise ValueError(f"Пресет '{preset_name}' має бути словником у {projects_file}")
    return copy.deepcopy(preset)


def _validate_patch_keys(base: dict[str, Any], patch: dict[str, Any], source_label: str, prefix: str = "") -> None:
    for k, v in (patch or {}).items():
        full_key = f"{prefix}.{k}" if prefix else k
        if k not in base:
            valid = ", ".join(sorted(base.keys()))
            raise ValueError(f"Невідомий ключ '{full_key}' у {source_label}. Допустимі ключі: {valid}")
        if isinstance(v, dict) and isinstance(base[k], dict):
            _validate_patch_keys(base[k], v, source_label, prefix=full_key)


def _parse_cli_value(raw_value: str, existing_value: Any) -> Any:
    """Парсить значення з --set з урахуванням типу цільового поля (включно з CSV-списками)."""
    stripped = raw_value.strip()
    if isinstance(existing_value, list):
        if stripped in ("", "[]", "none", "null"):
            return []
        if stripped.startswith("["):
            parsed = yaml.safe_load(stripped)
            if not isinstance(parsed, list):
                raise ValueError(f"Очікується список, отримано: {raw_value}")
            return parsed
        parts = [p.strip() for p in stripped.split(",") if p.strip()]
        if existing_value and all(isinstance(x, int) and not isinstance(x, bool) for x in existing_value):
            return [int(p) for p in parts]
        return parts

    parsed = yaml.safe_load(stripped)
    if isinstance(existing_value, bool) and not isinstance(parsed, bool):
        raise ValueError(f"Очікується boolean (true/false), отримано: {raw_value}")
    if isinstance(existing_value, int) and not isinstance(existing_value, bool):
        return int(parsed)
    if isinstance(existing_value, float):
        return float(parsed)
    if isinstance(existing_value, str) and parsed is None:
        return ""
    return parsed


def apply_set_overrides(cfg_dict: dict[str, Any], set_items: list[str]) -> dict[str, Any]:
    out = copy.deepcopy(cfg_dict)
    for item in set_items:
        if "=" not in item:
            raise ValueError(f"Неправильний формат --set '{item}'. Використовуйте section.key=value")
        path_str, raw_val = item.split("=", 1)
        keys = [k.strip() for k in path_str.split(".") if k.strip()]
        if len(keys) < 2:
            raise ValueError(f"Ключ у --set має містити секцію, наприклад qa.max_kf_per_clip_hold=2000 (отримано '{path_str}')")

        cursor: Any = out
        for idx, k in enumerate(keys[:-1]):
            if not isinstance(cursor, dict) or k not in cursor:
                valid = ", ".join(sorted(cursor.keys())) if isinstance(cursor, dict) else ""
                raise ValueError(f"Невідома секція '{'.'.join(keys[:idx + 1])}' у --set '{item}'. Допустимі: {valid}")
            cursor = cursor[k]

        leaf = keys[-1]
        if not isinstance(cursor, dict) or leaf not in cursor:
            valid = ", ".join(sorted(cursor.keys())) if isinstance(cursor, dict) else ""
            raise ValueError(f"Невідомий параметр '{path_str}' у --set. Допустимі ключі: {valid}")

        cursor[leaf] = _parse_cli_value(raw_val, cursor[leaf])
    return out


def resolve_app_config(
    base_config_path: Path,
    profile_ref: str | None = None,
    profiles_dir: Path = Path("configs/profiles"),
    preset_overrides: dict[str, Any] | None = None,
    cli_set_items: list[str] | None = None,
) -> tuple[AppConfig, dict[str, Any], list[str]]:
    """Збирає підсумковий AppConfig через шари: config.yaml -> profile -> preset.overrides -> --set."""
    base_dict = load_yaml_dict(base_config_path)
    merged = copy.deepcopy(base_dict)
    applied_layers = [str(base_config_path)]

    if profile_ref:
        prof_path = resolve_profile_path(profile_ref, profiles_dir)
        prof_dict = load_yaml_dict(prof_path)
        _validate_patch_keys(base_dict, prof_dict, str(prof_path))
        merged = deep_merge(merged, prof_dict)
        applied_layers.append(f"profile:{prof_path.stem}")

    if preset_overrides:
        _validate_patch_keys(base_dict, preset_overrides, "preset.overrides")
        merged = deep_merge(merged, preset_overrides)
        applied_layers.append("preset.overrides")

    if cli_set_items:
        merged = apply_set_overrides(merged, cli_set_items)
        applied_layers.append(f"cli:--set({len(cli_set_items)})")

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", encoding="utf-8", delete=False) as tf:
            yaml.safe_dump(merged, tf, sort_keys=False, allow_unicode=True)
            tmp_path = Path(tf.name)
        app_cfg = load_config(tmp_path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    return app_cfg, merged, applied_layers


def read_snapshot_timestamp(data_dir: Path) -> str:
    meta_pq = data_dir / "metadata.parquet"
    if not meta_pq.is_file():
        return "невідомо"
    try:
        meta_rows = pl.read_parquet(meta_pq).to_dicts()
    except Exception:
        return "невідомо"
    if not meta_rows:
        return "невідомо"
    first = meta_rows[0]
    for k in ("last_updated", "updated_at", "snapshot_updated_at", "timestamp", "synced_at", "value"):
        if first.get(k):
            return str(first[k])
    return str(first)


def run_snapshot_sync(
    data_dir: Path,
    sync_dir: Path | None = None,
    sync_cmd: str | None = None,
) -> tuple[str, str]:
    """Оновлює локальний Parquet-снапшот (за замовчуванням через update_data.py у data_dir.parent)."""
    target_dir = (sync_dir or data_dir.parent).expanduser().resolve()
    if not target_dir.is_dir():
        raise FileNotFoundError(f"Директорія синхронізації не знайдена: {target_dir}")

    if sync_cmd and sync_cmd.strip():
        cmd = shlex.split(sync_cmd.strip())
    else:
        script = target_dir / "update_data.py"
        if not script.is_file():
            raise FileNotFoundError(
                f"Не знайдено {script}. Вкажіть --sync-dir або кастомну команду через --sync-cmd."
            )
        if shutil.which("uv") and (target_dir / "pyproject.toml").is_file():
            cmd = ["uv", "run", "python", "update_data.py"]
        elif (target_dir / ".venv/bin/python").is_file():
            cmd = [str(target_dir / ".venv/bin/python"), "update_data.py"]
        else:
            cmd = [sys.executable, "update_data.py"]

    before_ts = read_snapshot_timestamp(data_dir)
    print(f"[SYNC] Запуск: {' '.join(cmd)} (cwd={target_dir})")

    # Прибираємо VIRTUAL_ENV поточного процесу, щоб uv у target_dir використовував своє .venv
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    pw_filter = "ignore:Pydantic serializer warnings:UserWarning"
    env["PYTHONWARNINGS"] = f"{env['PYTHONWARNINGS']},{pw_filter}" if env.get("PYTHONWARNINGS") else pw_filter
    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=target_dir, env=env, check=False)
    elapsed = time.monotonic() - t0

    if proc.returncode != 0:
        raise RuntimeError(
            f"Синхронізація снапшоту завершилася з кодом {proc.returncode}. "
            "Аудит зупинено, щоб не перевіряти застарілі дані."
        )

    after_ts = read_snapshot_timestamp(data_dir)
    print(f"[SYNC] Готово за {elapsed:.1f}s | Snapshot: {before_ts} -> {after_ts}")
    return before_ts, after_ts


def print_profiles_and_presets(profiles_dir: Path, projects_file: Path) -> None:
    print("=== Доступні профілі (--profile) ===")
    if profiles_dir.is_dir():
        for p in sorted(profiles_dir.glob("*.y*ml")):
            first_comment = ""
            for line in p.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s.startswith("#"):
                    first_comment = s.lstrip("#").strip()
                    break
            print(f"  {p.stem:<24} | {first_comment or p.name}")
    else:
        print(f"  (папка {profiles_dir} відсутня)")

    print("\n=== Доступні пресети проєктів (--preset) ===")
    if projects_file.is_file():
        presets = (load_yaml_dict(projects_file).get("presets") or {})
        for name, cfg in presets.items():
            pids = cfg.get("project_ids", [])
            prof = cfg.get("profile", "-")
            desc = cfg.get("description", "")
            print(f"  {name:<24} | projects={pids} | profile={prof} | {desc}")
    else:
        print(f"  (файл {projects_file} відсутній)")


def print_snapshot_projects(data_dir: Path) -> None:
    proj_pq = data_dir / "projects.parquet"
    tasks_pq = data_dir / "tasks.parquet"

    if not proj_pq.is_file():
        raise FileNotFoundError(f"Не знайдено {proj_pq}. Перевірте --data-dir або запустіть із --sync.")

    snap_info = read_snapshot_timestamp(data_dir)

    task_counts: dict[int, list[int]] = {}
    if tasks_pq.is_file():
        for t in pl.read_parquet(tasks_pq).to_dicts():
            pid = t.get("project_id") if t.get("project_id") is not None else t.get("project")
            if pid is None:
                continue
            pid_int = int(pid)
            rec = task_counts.setdefault(pid_int, [0, 0])
            rec[0] += 1
            anns = t.get("annotations")
            is_labeled = bool(t.get("is_labeled")) or (isinstance(anns, list) and len(anns) > 0) or (
                isinstance(anns, str) and anns.strip() not in ("", "[]", "null")
            )
            if is_labeled:
                rec[1] += 1

    projects = pl.read_parquet(proj_pq).to_dicts()
    print(f"=== Локальний снапшот: {data_dir} ===")
    print(f"Snapshot Updated: {snap_info}")
    print(f"{'ID':>4} | {'Tasks':>6} | {'Annotated':>9} | Title")
    print("-" * 72)
    for p in sorted(projects, key=lambda x: int(x.get("id") or x.get("project_id") or 0)):
        pid = int(p.get("id") or p.get("project_id") or 0)
        title = str(p.get("title") or p.get("name") or "")
        total, ann = task_counts.get(pid, [int(p.get("task_number") or 0), int(p.get("num_tasks_with_annotations") or 0)])
        print(f"{pid:>4} | {total:>6} | {ann:>9} | {title}")


def print_live_ls_projects(env_file: Path) -> None:
    if env_file.is_file():
        load_dotenv(env_file)
    base = (os.getenv("LABEL_STUDIO_URL") or os.getenv("LS_URL") or "").rstrip("/")
    token = (os.getenv("LABEL_STUDIO_API_KEY") or os.getenv("LS_API_KEY") or os.getenv("LS_TOKEN") or "").strip()
    if not base or not token:
        raise RuntimeError(f"У {env_file} відсутні LABEL_STUDIO_URL або LABEL_STUDIO_API_KEY.")

    req = urllib.request.Request(
        f"{base}/api/projects/?page_size=100",
        headers={"Authorization": f"Token {token}"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    results = data.get("results", data if isinstance(data, list) else [])
    print(f"=== Живі проєкти Label Studio ({base}) ===")
    print(f"{'ID':>4} | {'Tasks':>6} | {'Annotated':>9} | Title")
    print("-" * 72)
    for p in sorted(results, key=lambda x: int(x.get("id") or 0)):
        print(
            f"{int(p['id']):>4} | {int(p.get('task_number') or 0):>6} | "
            f"{int(p.get('num_tasks_with_annotations') or 0):>9} | {p.get('title', '')}"
        )
