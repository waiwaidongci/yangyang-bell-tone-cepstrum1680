from enum import StrEnum


class Role(StrEnum):
    ANALYST = "analyst"
    REVIEWER = "reviewer"
    READER = "reader"


class RunState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class Verdict(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class BellJudgment(StrEnum):
    """整件铃判音口径：正常 / 待复听。"""

    NORMAL = "normal"
    PENDING_RELISTEN = "pending_relisten"


class OutboundBasis(StrEnum):
    """出库凭证采用的判音依据：先于补报办成的保留原判，其后按重算口径。"""

    ORIGINAL = "original"
    RECOMPUTED = "recomputed"


class OutboundState(StrEnum):
    OUTBOUND = "outbound"
    RECALLED = "recalled"


class ClippingAction(StrEnum):
    REPORT = "clipping_report"
    OUTBOUND_CONFIRMATION = "outbound_confirmation"
