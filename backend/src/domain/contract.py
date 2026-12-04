"""Input contract for 青铜展陈铃复制件录音复听."""
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator


SLUG = 'yangyang-bell-tone-cepstrum'
TITLE = '青铜展陈铃复制件录音复听'
METHOD = '实倒谱短窗特征'
TEAM = '迁州民艺馆复制件工坊的三位清样员和一位录音技师'
WORKFLOW = '展陈用青铜铃复制件出库前按锤头录一段衰减。原流程只看谱峰截图，增益变化会影响人工读数，同批试敲重复安排，音色漂移与录音过弱也需分流。'
DOWNSTREAM = '交接释放后的倒谱向量、各款参考铃的距离与按同款锤头校准组批处理的听音清单。'
RESOURCE = 'bronze-replica-chime-windows'
SAMPLE_FILE = 'qianzhou-bronze-chime-c11.json'
MIN_ROWS = 35


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    profile: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    bell: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    striker: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    reading_kind: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    x01: float = Field(ge=-3, le=3)
    x02: float = Field(ge=-3, le=3)
    x03: float = Field(ge=-3, le=3)
    x04: float = Field(ge=-3, le=3)
    x05: float = Field(ge=-3, le=3)
    x06: float = Field(ge=-3, le=3)
    x07: float = Field(ge=-3, le=3)
    x08: float = Field(ge=-3, le=3)
    x09: float = Field(ge=-3, le=3)
    x10: float = Field(ge=-3, le=3)
    x11: float = Field(ge=-3, le=3)
    x12: float = Field(ge=-3, le=3)
    x13: float = Field(ge=-3, le=3)
    x14: float = Field(ge=-3, le=3)
    x15: float = Field(ge=-3, le=3)
    x16: float = Field(ge=-3, le=3)
    x17: float = Field(ge=-3, le=3)
    x18: float = Field(ge=-3, le=3)
    x19: float = Field(ge=-3, le=3)
    x20: float = Field(ge=-3, le=3)
    x21: float = Field(ge=-3, le=3)
    x22: float = Field(ge=-3, le=3)
    x23: float = Field(ge=-3, le=3)
    x24: float = Field(ge=-3, le=3)
    x25: float = Field(ge=-3, le=3)
    x26: float = Field(ge=-3, le=3)
    x27: float = Field(ge=-3, le=3)
    x28: float = Field(ge=-3, le=3)
    x29: float = Field(ge=-3, le=3)
    x30: float = Field(ge=-3, le=3)
    x31: float = Field(ge=-3, le=3)
    x32: float = Field(ge=-3, le=3)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    cepstral_terms: int = Field(6, ge=3, le=10)
    # 提交计算时可显式剔除的失效短窗（如已知削顶窗）；削顶补报重算走
    # clipping 服务按全部已生效补报取并集，不依赖该字段。
    excluded_window_ids: list[str] = Field(default_factory=list, max_length=5000)

    @field_validator("excluded_window_ids")
    @classmethod
    def _validate_excluded_ids(cls, values: list[str]) -> list[str]:
        pattern = re.compile(r"^[A-Za-z0-9._-]+$")
        for value in values:
            if not isinstance(value, str) or not 1 <= len(value) <= 48 or not pattern.fullmatch(value):
                raise ValueError("excluded_window_ids must be observation ids matching ^[A-Za-z0-9._-]+$.")
        if len(set(values)) != len(values):
            raise ValueError("excluded_window_ids must be unique within a run.")
        return values


def normalize(rows):
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise ValueError("Observation IDs must be unique within a batch.")
    return rows


RULE = {"metric": 'reference_holdout_accuracy', "operator": '>=', "threshold": 0.85,
        "success_action": 'release_bronze_listening_sessions', "fallback_action": 'remeasure_bell_reference_profiles'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value >= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }


# 削顶补报子系统的口径与路由清单，供 /api/workflow 与回读方发现。
CLIPPING_RULES = {
    "report_invalidates": "补报列出的涉事短窗立即失效；用这些短窗拟合的参考中心标记污染并按剩余录音重算倒谱。",
    "recompute_gate": RULE["metric"],
    "recompute_threshold": RULE["threshold"],
    "outbound_conditions": ["batch_gate_passes_original_threshold", "has_clean_short_window", "bell_judgment_normal"],
    "already_outbound_basis": "先于补报办成的出库凭证保留原判音依据，不随重算改写。",
    "recall_transition": "补录复判仅在整件判音由 normal 转为 pending_relisten 时生成召回。",
    "concurrency_ordering": "补报与出库确认在每 run 的事务咨询锁内分配共享单调序号，序号顺序即办成（提交）先后。",
    "recompute_scope": "重算放行按当时已生效的全部补报取失效窗并集。",
    "readback": "每件放行或召回均可回读其判音使用的全部录音短窗 id。",
}

CLIPPING_ROUTES = [
    {"method": "POST", "path": "/api/runs/{run_id}/clipping-reports", "purpose": "提交削顶补报，列出涉事短窗"},
    {"method": "GET", "path": "/api/runs/{run_id}/clipping-reports", "purpose": "列出本 run 全部补报与次序"},
    {"method": "POST", "path": "/api/runs/{run_id}/clipping-recompute", "purpose": "按全部已生效补报重算倒谱并生成重算放行快照"},
    {"method": "GET", "path": "/api/runs/{run_id}/clipping-recompute", "purpose": "读取最近一次重算放行"},
    {"method": "POST", "path": "/api/runs/{run_id}/outbound-confirmations", "purpose": "出库确认（并发按序号认定原判/重算依据）"},
    {"method": "GET", "path": "/api/runs/{run_id}/outbound-confirmations", "purpose": "列出出库确认与凭证事件"},
    {"method": "POST", "path": "/api/runs/{run_id}/supplementary-recordings", "purpose": "提交补录短窗并自动复判、按需召回"},
    {"method": "GET", "path": "/api/runs/{run_id}/supplementary-recordings", "purpose": "列出补录与复判"},
    {"method": "GET", "path": "/api/runs/{run_id}/recalls", "purpose": "列出召回记录"},
    {"method": "GET", "path": "/api/runs/{run_id}/clipping", "purpose": "补报/重算/出库/补录/召回统一回读与时间线"},
    {"method": "GET", "path": "/api/runs/{run_id}/clipping/bells/{bell}", "purpose": "单件铃每件放行或召回所用录音溯源"},
]
