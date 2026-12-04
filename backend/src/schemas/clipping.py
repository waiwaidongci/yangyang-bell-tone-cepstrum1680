"""削顶补报、出库确认与补录复判的请求结构。"""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.domain.contract import Observation


class ClippingReportInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    # 涉事短窗（观测行 id），至少一个；必须属于该 run 的批次。
    window_ids: list[str] = Field(min_length=1, max_length=5000)
    note: str = Field(default="", max_length=600)


class OutboundConfirmInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    # 本次确认出库的整件铃 id；系统按并发次序决定原判/重算依据并逐件给结论。
    bell_ids: list[str] = Field(min_length=1, max_length=500)
    note: str = Field(default="", max_length=600)


class SupplementaryRecordingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bell: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    profile: str | None = Field(default=None, min_length=1, max_length=32,
                               pattern=r"^[A-Za-z0-9._-]+$")
    # 补录的 32 点短窗帧，形状与导入观测一致。
    rows: list[Observation] = Field(min_length=1, max_length=200)
    note: str = Field(default="", max_length=600)


class ClippingReportItem(BaseModel):
    id: object
    run_id: object
    sequence: int
    window_ids: list[str]
    clipped_bells: list[str]
    tainted_profiles: list[str]
    note: str
    actor_id: object | None
    created_at: datetime


class OutboundEventItem(BaseModel):
    id: object
    confirmation_id: object
    run_id: object
    sequence: int
    bell: str
    profile: str
    basis: Literal["original", "recomputed"]
    judgment: Literal["normal", "pending_relisten"]
    status: Literal["outbound", "recalled"]
    report_watermark: int
    used_window_ids: list[str]
    detail: dict
    created_at: datetime
