"""__NAME__领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService


class PatrolRecordService(BaseModuleService):
    MODULE = "patrol_record"
    ENTITY = "巡护日志"
    OPERATION_TERM = "提交日志"
    LIST_FIELDS = ["巡护路线", "巡护人员", "发现情况", "威胁类型", "处置措施", "巡护日期", "环境条件", "备注说明",
                   "调查区编号", "班组", "巡护范围", "核销号", "覆盖区段", "覆盖委托编号", "完成区段"]
    REQUIRED_FIELDS = ["巡护路线", "巡护人员", "发现情况"]
    STATUS_ORDER = ["待填写", "已填写", "已审阅", "需跟进"]
    ACTION_RULES = {"提交日志": "已填写", "审阅通过": "已审阅", "标记跟进": "需跟进"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is None:
            return entry, missing
        # 巡护记录必须明确属于哪个调查区；只写同名水源会被判定为不能代办其他片区。
        entry["调查区编号"] = str(values.get("调查区编号") or "")
        entry["巡护范围"] = str(values.get("巡护范围") or entry["调查区编号"])
        entry["班组"] = str(values.get("班组") or values.get("巡护人员") or "")
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry, message = super().run_action(entry_id, action)
        if entry is None:
            return entry, message
        if action == "审阅通过":
            # 审阅时用已认领的覆盖委托核销实际走到的区段；没走到的区段留在委托里继续派工。
            assignment_ref = entry.get("覆盖委托编号") or entry.get("覆盖委托id")
            walked = str(entry.get("完成区段") or "").strip()
            if not assignment_ref and walked:
                from app.services.coverage import CoverageError, coverage_service

                area_code = str(entry.get("调查区编号") or "").strip()
                open_rows = [
                    row for row in coverage_service.list_assignments()
                    if row.get("轮次状态") == "进行中"
                    and (not area_code or row.get("调查区编号") == area_code)
                ]
                if len(open_rows) == 1:
                    assignment_ref = open_rows[0]["委托编号"]
            if assignment_ref and walked:
                from app.services.coverage import CoverageError, coverage_service

                try:
                    result = coverage_service.review_patrol(
                        entry_id,
                        assignment_ref,
                        walked,
                        crew_name=str(entry.get("班组") or "") or None,
                        operator=str(entry.get("巡护人员") or ""),
                    )
                except CoverageError as error:
                    return entry, f"巡护日志已审阅，但覆盖核销未通过：{error.message}"
                entry["核销号"] = (result.get("write_offs") or [{}])[0].get("核销号")
                entry["覆盖区段"] = walked
                uncovered = result.get("未覆盖区段") or []
                if uncovered:
                    message = (
                        f"巡护日志已审阅并核销「{walked}」；"
                        f"未走到区段：{'、'.join(uncovered)}，可继续派工"
                    )
                else:
                    message = f"巡护日志已审阅，覆盖委托区段已全部核销"
        return entry, message

    def domain_snapshot(self) -> dict[str, Any]:
        snapshot = super().domain_snapshot()
        snapshot["coverage_write_offs"] = sum(
            1 for row in self._rows() if row.get("核销号")
        )
        return snapshot

    @staticmethod
    def _rows() -> list[dict[str, Any]]:
        from app.store import store

        return store.rows("patrol_record")
