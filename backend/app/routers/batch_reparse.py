"""批量重解析专用接口。

通用资源路由只覆盖列表/登记/动作三件套；离散段申请、逐批次确认、
模板差异追加、并排对照等领域动作在此独立成路由，路由层不做业务判断，
全部逻辑下沉到 BatchReparseService。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.services.batch_reparse import batch_reparse_service

router = APIRouter(prefix="/api/batch-reparse", tags=["批量重解析"])


class SegmentPayload(BaseModel):
    start: int = Field(description="段起始批次序号")
    end: int = Field(description="段截止批次序号")


class ApplicationPayload(BaseModel):
    reason: str = ""
    target_version: str
    coverage_strategy: str = "旧投递保留"
    segments: list[SegmentPayload]
    source: str = "手工申请"
    diff_no: str = ""
    order_no: str = ""


class SegmentActionPayload(BaseModel):
    seq: int | None = None
    note: str = ""
    deliver_ok: bool = True


class DiffPayload(BaseModel):
    diff_no: str
    old_version: str
    new_version: str
    affected_seqs: list[int]
    reason: str = ""
    coverage_strategy: str = "旧投递保留"


class ComparePayload(BaseModel):
    order_nos: list[str]


def _result(ok: bool, message: str, data: Any = None) -> dict[str, Any]:
    return {"ok": ok, "message": message, "data": data}


@router.get("/catalog")
def catalog() -> dict[str, Any]:
    """批次目录：原送达值与最新重解析发布值并排可查。"""
    return _result(True, "批次目录已就绪", {
        "items": batch_reparse_service.list_catalog(),
    })


@router.post("/preview")
def preview(payload: ApplicationPayload) -> dict[str, Any]:
    """核定离散段的模板版本、表达式、受影响批次与间隔批次，不建单。"""
    ok, message, data = batch_reparse_service.preview_application(
        reason=payload.reason, target_version=payload.target_version,
        coverage_strategy=payload.coverage_strategy,
        segments=[s.model_dump() for s in payload.segments],
        source=payload.source, diff_no=payload.diff_no)
    return _result(ok, message, data)


@router.post("/orders")
def submit(payload: ApplicationPayload) -> dict[str, Any]:
    """提交可逐段编辑的批量重解析申请，服务端逐段核定后建单。"""
    ok, message, order = batch_reparse_service.submit_application(
        reason=payload.reason, target_version=payload.target_version,
        coverage_strategy=payload.coverage_strategy,
        segments=[s.model_dump() for s in payload.segments],
        source=payload.source, diff_no=payload.diff_no,
        order_no=payload.order_no)
    return _result(ok, message, order)


@router.get("/orders")
def list_orders() -> dict[str, Any]:
    return _result(True, "批量重解析单清单已就绪", {
        "items": batch_reparse_service.list_orders(),
    })


@router.get("/orders/{order_no}")
def get_order(order_no: str) -> dict[str, Any]:
    order = batch_reparse_service.get_order(order_no)
    if order is None:
        return _result(False, f"批量重解析单 {order_no} 不存在")
    return _result(True, "批量单详情已就绪", order)


@router.post("/segments/{segment_id}/claim")
def claim(segment_id: str) -> dict[str, Any]:
    ok, message, order = batch_reparse_service.claim_segment(segment_id)
    return _result(ok, message, order)


@router.post("/segments/{segment_id}/pause")
def pause(segment_id: str, payload: SegmentActionPayload) -> dict[str, Any]:
    if payload.seq is None:
        return _result(False, "暂停出件必须指定批次序号 seq")
    ok, message, order = batch_reparse_service.pause_output(
        segment_id, payload.seq)
    return _result(ok, message, order)


@router.post("/segments/{segment_id}/resume")
def resume(segment_id: str, payload: SegmentActionPayload) -> dict[str, Any]:
    if payload.seq is None:
        return _result(False, "恢复出件必须指定批次序号 seq")
    ok, message, order = batch_reparse_service.resume_output(
        segment_id, payload.seq)
    return _result(ok, message, order)


@router.post("/segments/{segment_id}/confirm")
def confirm(segment_id: str, payload: SegmentActionPayload) -> dict[str, Any]:
    if payload.seq is None:
        return _result(False, "逐批次确认必须指定批次序号 seq")
    ok, message, order = batch_reparse_service.confirm_segment(
        segment_id, payload.seq, deliver_ok=payload.deliver_ok, note=payload.note)
    return _result(ok, message, order)


@router.post("/orders/{order_no}/interrupt")
def interrupt(order_no: str, payload: SegmentActionPayload) -> dict[str, Any]:
    ok, message, order = batch_reparse_service.interrupt_order(
        order_no, payload.note or "执行中断，保留未完段现场")
    return _result(ok, message, order)


@router.post("/orders/{order_no}/resume")
def resume_order(order_no: str) -> dict[str, Any]:
    ok, message, order = batch_reparse_service.resume_order(order_no)
    return _result(ok, message, order)


@router.post("/diffs/apply")
def apply_diff(payload: DiffPayload) -> dict[str, Any]:
    """应用迟到模板差异：离散影响序号逐段建追加单，原单重叠段标记受另一版影响。"""
    ok, message, order = batch_reparse_service.apply_template_diff(
        diff_no=payload.diff_no, old_version=payload.old_version,
        new_version=payload.new_version, affected_seqs=payload.affected_seqs,
        reason=payload.reason, coverage_strategy=payload.coverage_strategy)
    return _result(ok, message, order)


@router.get("/diffs/ledger")
def diff_ledger() -> dict[str, Any]:
    return _result(True, "差异台账已就绪", {
        "items": batch_reparse_service.list_diff_ledger(),
    })


@router.post("/compare")
def compare(payload: ComparePayload) -> dict[str, Any]:
    ok, message, data = batch_reparse_service.compare_orders(payload.order_nos)
    return _result(ok, message, data)


@router.get("/triggers")
def triggers(seq: int | None = None) -> dict[str, Any]:
    return _result(True, "触发原因与表达式留痕已就绪", {
        "items": batch_reparse_service.list_triggers(seq),
    })


@router.get("/batches/{seq}/history")
def batch_history(seq: int) -> dict[str, Any]:
    return _result(True, "批次重解析送达历史已就绪", {
        "items": batch_reparse_service.delivery_history(seq),
    })
