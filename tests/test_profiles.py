from pathlib import Path
from types import SimpleNamespace
import pytest

from batch_qa.profiles import load_preset, resolve_app_config, run_snapshot_sync


def test_profile_and_cli_set_override():
    cfg, merged, layers = resolve_app_config(
        base_config_path=Path("config.yaml"),
        profile_ref="video_osint_shahed",
        profiles_dir=Path("configs/profiles"),
        cli_set_items=[
            "qa.allowed_labels=shahed,geran_jet",
            "qa.max_kf_per_clip_hold=2100",
            "qa.require_100pct_completion=false",
        ],
    )
    assert merged["qa"]["allowed_labels"] == ["shahed", "geran_jet"]
    assert merged["qa"]["max_kf_per_clip_hold"] == 2100
    assert merged["qa"]["require_100pct_completion"] is False
    assert merged["qa"]["min_box_dim_pct"] == 0.08
    assert cfg.qa.max_kf_per_clip_hold == 2100
    assert "profile:video_osint_shahed" in layers


def test_preset_load_and_unknown_key_rejected():
    preset = load_preset("p101_snow", Path("configs/projects.yaml"))
    assert preset["project_ids"] == [101]

    with pytest.raises(ValueError, match="Невідомий параметр"):
        resolve_app_config(
            base_config_path=Path("config.yaml"),
            cli_set_items=["qa.non_existent_param=123"],
        )


def test_run_snapshot_sync_uses_update_data_and_strips_venv(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (tmp_path / "update_data.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[project]\nname='dummy'\n", encoding="utf-8")

    captured = {}

    def fake_run(cmd, cwd, env, check):
        captured["cmd"] = cmd
        captured["cwd"] = cwd
        captured["has_venv"] = "VIRTUAL_ENV" in env
        return SimpleNamespace(returncode=0)

    monkeypatch.setenv("VIRTUAL_ENV", "/tmp/other_venv")
    monkeypatch.setattr("batch_qa.profiles.shutil.which", lambda _: "/usr/bin/uv")
    monkeypatch.setattr("batch_qa.profiles.subprocess.run", fake_run)

    run_snapshot_sync(data_dir=data_dir)
    assert captured["cmd"] == ["uv", "run", "python", "update_data.py"]
    assert captured["cwd"] == tmp_path.resolve()
    assert captured["has_venv"] is False


def test_run_snapshot_sync_raises_on_nonzero_exit(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    monkeypatch.setattr(
        "batch_qa.profiles.subprocess.run",
        lambda *a, **kw: SimpleNamespace(returncode=1),
    )

    with pytest.raises(RuntimeError, match="кодом 1"):
        run_snapshot_sync(data_dir=data_dir, sync_cmd="python custom_sync.py")
