"""覆盖委托 API：认领、回执、核销、分段验收、未覆盖区段派工与夜班接手。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query

from app.services.coverage import CoverageError, coverage_service

router = APIRouter(prefix="/api/coverage", tags=["覆盖委托"])


def _field(payload: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in payload and payload[name] not in (None, ""):
            return payload[name]
    return default


def _call(handler, *args, **kwargs):  # noqa: ANN001
    try:
        return handler(*args, **kwargs)
    except CoverageError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error


@router.get("/areas")
def list_areas() -> dict[str, Any]:
    """调查片区：同名水源按调查区编号区分。"""
    return {"items": coverage_service.list_areas(), "total": len(coverage_service.list_areas())}


@router.get("/crews")
def list_crews() -> dict[str, Any]:
    """班组及其巡护范围（调查区编号）。"""
    crews = coverage_service.list_crews()
    return {"items": crews, "total": len(crews)}


@router.post("/crews")
def register_crew(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """登记/更新班组巡护范围，范围必须写调查区编号或完整调查区域名。"""
    return _call(
        coverage_service.register_crew,
        crew_name=_field(payload, "班组", "crew_name", default=""),
        patrol_scope=_field(payload, "巡护范围", "patrol_scope", default=[]),
        shift=_field(payload, "班次", "shift", default="白班"),
        lead=_field(payload, "负责人", "lead", default=""),
    )


@router.get("/assignments")
def list_assignments(
    area_code: str | None = Query(default=None, alias="调查区编号"),
    crew: str | None = Query(default=None, alias="班组"),
    status: str | None = Query(default=None, alias="状态"),
) -> dict[str, Any]:
    """覆盖委托待办视图：按调查区、班组、状态筛选。"""
    rows = coverage_service.list_assignments(area_code=area_code, crew=crew, status=status)
    return {"items": rows, "total": len(rows), "page": 1, "size": len(rows) or 20}


@router.get("/assignments/{assignment_id}")
def get_assignment(assignment_id: int) -> dict[str, Any]:
    return _call(coverage_service.get_assignment, assignment_id)


@router.get("/assignments/{assignment_id}/verify")
def verify_assignment(assignment_id: int) -> dict[str, Any]:
    """核对：按派工当时区段快照检查走了哪些区段、哪些还没走到。"""
    return _call(coverage_service.verify, assignment_id)


@router.post("/surveys/{survey_id}/apply")
def apply_for_review(
    survey_id: int,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    """调查负责人为复查申请覆盖委托；可保留整区复查名额。"""
    return _call(
        coverage_service.apply_for_review,
        survey_id,
        applicant=_field(payload, "申请人", "applicant", default="调查负责人"),
        retain_whole_area_quota=bool(
            _field(payload, "保留整区复查名额", "retain_whole_area_quota", default=True)
        ),
        round_no=_field(payload, "轮次", "round_no"),
        reuse_open=bool(_field(payload, "复用既有委托", "reuse_open", default=False)),
        segments=_field(payload, "区段", "segments"),
    )


@router.post("/assignments/{assignment_id}/claim")
def claim_assignment(
    assignment_id: int,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    """班组按调查区认领；同名水源的其他片区巡护范围不能代办。"""
    return _call(
        coverage_service.claim,
        assignment_id,
        crew_name=_field(payload, "班组", "crew_name", default=""),
        patrol_scope=_field(payload, "巡护范围", "patrol_scope"),
    )


@router.post("/assignments/{assignment_id}/segments/{segment_name}/passability")
def set_segment_passability(
    assignment_id: int,
    segment_name: str,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    """分段设置通行状态：北段可通行、南段封闭互不影响。"""
    passability = _field(payload, "通行状态", "passability", default="可通行")
    return _call(
        coverage_service.set_segment_passability,
        assignment_id,
        segment_name,
        passability=passability,
        sync_area=bool(_field(payload, "同步片区", "sync_area", default=True)),
    )


@router.post("/assignments/{assignment_id}/segments/{segment_name}/receipts")
def submit_receipt(
    assignment_id: int,
    segment_name: str,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    """提交覆盖回执；并发重复回执只核销一次，仍挂原核销号。"""
    return _call(
        coverage_service.submit_receipt,
        assignment_id,
        segment_name,
        crew_name=_field(payload, "班组", "crew_name"),
        patrol_scope=_field(payload, "巡护范围", "patrol_scope"),
        patrol_id=_field(payload, "巡护记录id", "巡护记录", "patrol_id"),
        round_no=_field(payload, "轮次", "round_no"),
        receipt_code=_field(payload, "回执编号", "receipt_code"),
        takeover=bool(_field(payload, "接手", "takeover", default=False)),
        review=bool(_field(payload, "审阅", "review", default=False)),
        operator=_field(payload, "操作人", "operator", default=""),
    )


@router.post("/assignments/{assignment_id}/segments/{segment_name}/accept")
def accept_segment(
    assignment_id: int,
    segment_name: str,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    """分段验收；没有实际核销记录的区段不得验收。"""
    return _call(
        coverage_service.accept_segment,
        assignment_id,
        segment_name,
        acceptor=_field(payload, "验收人", "acceptor", default="调查负责人"),
    )


@router.post("/assignments/{assignment_id}/complete")
def complete_assignment(
    assignment_id: int,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    """整单完成；未走到区段会被拒绝。"""
    return _call(
        coverage_service.complete_assignment,
        assignment_id,
        consume_quota=bool(_field(payload, "占用整区名额", "consume_quota", default=False)),
    )


@router.post("/assignments/{assignment_id}/dispatch-remaining")
def dispatch_remaining(
    assignment_id: int,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    """把未覆盖区段继续派工到新委托。"""
    return _call(
        coverage_service.dispatch_remaining,
        assignment_id,
        applicant=_field(payload, "申请人", "applicant"),
    )


@router.get("/available")
def available_work(
    shift: str | None = Query(default=None, alias="班次"),
    crew_name: str | None = Query(default=None, alias="班组"),
) -> dict[str, Any]:
    """夜班可领取工作概览。"""
    return coverage_service.available_work(shift=shift, crew_name=crew_name)


@router.get("/receipts")
def list_receipts(assignment_id: int | None = Query(default=None, alias="委托id")) -> dict[str, Any]:
    return coverage_service.list_receipts(assignment_id=assignment_id)


@router.post("/receipts/{receipt_id}/takeover")
def takeover_receipt(
    receipt_id: int,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    """晚班凭回执接手；原轮次开放时才能沿原轮次继续核销。"""
    return _call(
        coverage_service.takeover_receipt,
        receipt_id,
        crew_name=_field(payload, "班组", "crew_name", default=""),
        shift=_field(payload, "班次", "shift", default="晚班"),
        patrol_scope=_field(payload, "巡护范围", "patrol_scope"),
    )


@router.post("/patrols/{patrol_id}/review")
def review_patrol(
    patrol_id: int,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    """审阅巡护记录：只核销实际走到的区段，未走到的不会被标成完成。"""
    return _call(
        coverage_service.review_patrol,
        patrol_id,
        _field(payload, "委托", "委托编号", "assignment", "assignment_id", default=""),
        _field(payload, "区段", "segments", default=[]),
        crew_name=_field(payload, "班组", "crew_name"),
        patrol_scope=_field(payload, "巡护范围", "patrol_scope"),
        operator=_field(payload, "操作人", "operator", default=""),
    )


@router.post("/surveys/{survey_id}/redraw")
def redraw_survey(
    survey_id: int,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    """重新划区；既有委托继续按派工当时区段快照核对。"""
    return _call(
        coverage_service.redraw_survey,
        survey_id,
        segments=_field(payload, "区段", "segments", default=[]),
        water_name=_field(payload, "水源名称", "water_name"),
        passability=_field(payload, "通行状态", "passability", default="可通行"),
    )
