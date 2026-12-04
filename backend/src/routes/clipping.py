"""Clipping supplementary reports, recomputed release, concurrent outbound
confirmation, supplementary re-recording/recall and provenance readback."""
from uuid import UUID

from fastapi import APIRouter, Depends

from src.security import current_user
from src.schemas.clipping import (
    ClippingReportInput,
    OutboundConfirmInput,
    SupplementaryRecordingInput,
)
from src.services import clipping as service

router = APIRouter(prefix="/runs/{run_id}", tags=["Clipping correction and outbound"])


# ---------------------------------------------------------------------------
# 削顶补报
# ---------------------------------------------------------------------------

@router.post("/clipping-reports", status_code=201)
def file_clipping_report(run_id: UUID, data: ClippingReportInput,
                         user=Depends(current_user)):
    """提交削顶补报：列出涉事短窗；失效与中心污染在重算时生效。"""
    return service.file_report(run_id, data, user["id"])


@router.get("/clipping-reports")
def list_clipping_reports(run_id: UUID, _user=Depends(current_user)):
    return service.list_reports(run_id)


@router.post("/clipping/reports", status_code=201, include_in_schema=False)
def file_clipping_report_alias(run_id: UUID, data: ClippingReportInput,
                               user=Depends(current_user)):
    return service.file_report(run_id, data, user["id"])


@router.get("/clipping/reports", include_in_schema=False)
def list_clipping_reports_alias(run_id: UUID, _user=Depends(current_user)):
    return service.list_reports(run_id)


# ---------------------------------------------------------------------------
# 重算放行
# ---------------------------------------------------------------------------

@router.post("/clipping-recompute", status_code=201)
def recompute_clipping_release(run_id: UUID, user=Depends(current_user)):
    """按已生效的全部补报取失效窗并集，用剩余录音重算倒谱与整件出库结论。"""
    return service.recompute_release(run_id, user["id"])


@router.get("/clipping-recompute")
def latest_clipping_recompute(run_id: UUID, _user=Depends(current_user)):
    return service.latest_recompute(run_id)


@router.post("/clipping/recompute", status_code=201, include_in_schema=False)
def recompute_clipping_release_alias(run_id: UUID, user=Depends(current_user)):
    return service.recompute_release(run_id, user["id"])


# ---------------------------------------------------------------------------
# 出库确认（与补报并发，按办成先后认定依据）
# ---------------------------------------------------------------------------

@router.post("/outbound-confirmations", status_code=201)
def confirm_outbound(run_id: UUID, data: OutboundConfirmInput,
                     user=Depends(current_user)):
    """确认整件铃出库；先于补报办成的保留原判依据，其后按重算口径逐件认定。"""
    return service.confirm_outbound(run_id, data, user["id"])


@router.get("/outbound-confirmations")
def list_outbound_confirmations(run_id: UUID, _user=Depends(current_user)):
    return service.list_confirmations(run_id)


@router.post("/outbound", status_code=201, include_in_schema=False)
def confirm_outbound_alias(run_id: UUID, data: OutboundConfirmInput,
                           user=Depends(current_user)):
    return service.confirm_outbound(run_id, data, user["id"])


@router.get("/outbound", include_in_schema=False)
def list_outbound_alias(run_id: UUID, _user=Depends(current_user)):
    return service.list_confirmations(run_id)


# ---------------------------------------------------------------------------
# 补录复判与召回
# ---------------------------------------------------------------------------

@router.post("/supplementary-recordings", status_code=201)
def submit_supplementary_recording(run_id: UUID, data: SupplementaryRecordingInput,
                                   user=Depends(current_user)):
    """提交补录短窗并复判；已出库铃 normal->pending_relisten 时自动召回。"""
    return service.submit_supplementary(run_id, data, user["id"])


@router.get("/supplementary-recordings")
def list_supplementary_recordings(run_id: UUID, _user=Depends(current_user)):
    return service.list_supplementary(run_id)


@router.post("/re-recordings", status_code=201, include_in_schema=False)
def submit_supplementary_alias(run_id: UUID, data: SupplementaryRecordingInput,
                               user=Depends(current_user)):
    return service.submit_supplementary(run_id, data, user["id"])


@router.get("/recalls")
def list_recalls(run_id: UUID, _user=Depends(current_user)):
    return service.list_recalls(run_id)


@router.get("/recall", include_in_schema=False)
def list_recalls_alias(run_id: UUID, _user=Depends(current_user)):
    return service.list_recalls(run_id)


# ---------------------------------------------------------------------------
# 回读溯源
# ---------------------------------------------------------------------------

@router.get("/clipping")
def clipping_overview(run_id: UUID, _user=Depends(current_user)):
    """补报/重算/出库/补录/召回统一回读，含按序号排列的办成时间线。"""
    return service.overview(run_id)


@router.get("/clipping/ledger", include_in_schema=False)
def clipping_ledger_alias(run_id: UUID, _user=Depends(current_user)):
    return service.overview(run_id)


@router.get("/clipping/bells/{bell}")
def clipping_bell_readback(run_id: UUID, bell: str, _user=Depends(current_user)):
    """单件铃回读：每件放行/召回分别用了哪些录音短窗。"""
    return service.bell_readback(run_id, bell)
