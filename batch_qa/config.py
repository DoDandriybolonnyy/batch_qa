from pathlib import Path
from pydantic import BaseModel, Field
import yaml


class TariffConfig(BaseModel):
    img_rate_per_1000: float = 250.0
    img_billing_unit: str = Field("task", pattern="^(task|object)$")
    vid_rate_per_1000_kf: float = 100.0
    qc_bonus_pct: float = 0.15
    max_rework_rate_for_bonus: float = 0.10


class QARulesConfig(BaseModel):
    exclude_user_ids: list[int] = [1]
    forbidden_label_prefixes: list[str] = ["auto_"]
    allowed_labels: list[str] = []
    filename_regex: str = ""
    max_kf_per_clip_hold: int = 1500
    kf_median_multiplier_hold: float = 3.0
    min_median_for_multiplier: int = 100
    sam_dense_max_stride: int = 2
    min_video_lead_time_sec: float = 15.0
    lead_time_cap_sec: float = 7200.0
    geom_warn_tolerance: float = 0.5
    geom_blocker_tolerance: float = 10.0
    min_box_dim_pct: float = 0.15
    min_track_frames: int = 2
    spot_check_sample_rate: float = 0.15
    spot_check_min_per_user: int = 2
    require_100pct_completion: bool = True


class AppConfig(BaseModel):
    tariffs: TariffConfig = TariffConfig()
    qa: QARulesConfig = QARulesConfig()


def load_config(path: Path | None) -> AppConfig:
    if path is None or not path.exists():
        return AppConfig()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return AppConfig.model_validate(raw)
