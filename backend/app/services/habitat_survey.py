"""栖息地调查服务：在通用骨架之上挂接「复查覆盖委托」，调查区、水源、区段划分随档案登记。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.coverage import coverage_service
from app.store import store


class HabitatSurveyService(BaseModuleService):
    MODULE = "habitat_survey"
    ENTITY = "调查数据"
    OPERATION_TERM = "开始调查"
    LIST_FIELDS = [
        "调查区域", "植被类型", "水源距离", "人为干扰", "食物丰富度",
        "调查人", "调查日期", "备注说明", "水源名称", "调查区编号", "区段划分",
    ]
    REQUIRED_FIELDS = ["调查区域", "植被类型", "水源距离"]
    STATUS_ORDER = ["待调查", "调查中", "已报告", "需复查"]
    ACTION_RULES = {"开始调查": "调查中", "提交报告": "已报告", "申请复查": "需复查"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is None:
            return entry, missing
        # 调查档案的片区身份：优先按完整调查区域名对齐已登记片区，否则按档案号生成。
        area_name = str(entry.get("调查区域") or "").strip()
        known_area = next(
            (area for area in coverage_service.list_areas() if area["调查区域"] == area_name),
            None,
        )
        entry["调查区编号"] = str(
            values.get("调查区编号") or (known_area and known_area["调查区编号"]) or f"HQ-{int(entry['id']):03d}"
        )
        entry["水源名称"] = str(
            values.get("水源名称") or (known_area and known_area.get("水源名称")) or area_name or ""
        )
        entry["区段划分"] = str(values.get("区段划分") or "北段、南段")
        entry["复查完成"] = False
        entry["保留整区复查名额"] = False
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry, message = super().run_action(entry_id, action)
        if entry is None:
            return entry, message
        if action == "申请复查":
            # 申请复查即为该调查档案建立/复用一份覆盖委托，供班组按调查区认领。
            try:
                result = coverage_service.apply_for_review(entry_id, reuse_open=True)
            except Exception as error:  # noqa: BLE001 - 统一转成可读提示
                return entry, f"{self.ENTITY}已{action}，但覆盖委托未建立：{error}"
            entry["覆盖委托编号"] = result["assignment"]["委托编号"]
            entry["覆盖委托状态"] = result["assignment"]["状态"]
            message = f"{self.ENTITY}已{action}，覆盖委托 {result['assignment']['委托编号']} 待班组按调查区认领"
        return entry, message

    def domain_snapshot(self) -> dict[str, Any]:
        snapshot = super().domain_snapshot()
        assignments = coverage_service.list_assignments()
        snapshot["coverage"] = {
            "assignments": len(assignments),
            "pending_claim": sum(1 for item in assignments if item.get("状态") == "待认领"),
            "claimed": sum(1 for item in assignments if item.get("认领班组")),
            "completed": sum(1 for item in assignments if item.get("复查完成")),
        }
        return snapshot

    def list_entries(self, **kwargs: Any):
        rows, total = super().list_entries(**kwargs)
        # 让调查列表直接带出覆盖委托状态，调查员能看到复查进行到哪一步。
        for row in rows:
            assignment = next(
                (
                    item for item in coverage_service.list_assignments(
                        area_code=str(row.get("调查区编号") or "")
                    )
                    if item.get("调查档案") == row.get("id")
                ),
                None,
            )
            if assignment is not None:
                row["覆盖委托编号"] = assignment["委托编号"]
                row["覆盖委托状态"] = assignment["状态"]
                row["已核销区段"] = [
                    seg["名称"] for seg in assignment["区段"] if seg.get("核销状态") == "已核销"
                ]
                row["未走到区段"] = assignment.get("未走到区段", [])
                row["保留整区复查名额"] = assignment.get("保留整区复查名额")
        return rows, total
