"""覆盖委托领域服务：栖息地复查委托、班组认领、覆盖回执、分段核销与验收。

业务约束（全部在服务层判定，路由层只做参数搬运）：
  1. 认领按「调查区编号」匹配班组巡护范围，同名水源的不同片区不能互相代办。
  2. 巡护记录审阅时，用已认领的覆盖委托核销实际走到的区段；未走到的区段不会被标成完成。
  3. 同一委托的北段、南段可分别通行/验收；调查负责人可保留整区复查名额。
  4. 回执是夜班接活的凭据；接手时判断原轮次是否仍开放，开放才可沿原轮次继续核销。
  5. 同一区段并发回执只产生一个核销号，后续回执仍挂到原核销号。
  6. 重新划区只影响之后派工的委托；既有委托按派工当时的区段快照核对。
"""
from __future__ import annotations

import copy
import threading
from datetime import datetime
from typing import Any, Iterable

from app.store import store


def now_text() -> str:
    return datetime.now().isoformat(timespec="seconds")


class CoverageError(Exception):
    """可预期的业务错误：路由层会把它转换成 {ok: false, message}。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


SEED_AREAS: list[dict[str, Any]] = [
    {
        "调查区编号": "HQ-A",
        "调查区域": "青龙泉甲区",
        "水源名称": "青龙泉",
        "调查档案": 4,
        "区段": [
            {"名称": "北段", "通行状态": "可通行", "备注": "主巡护路"},
            {"名称": "南段", "通行状态": "封闭", "备注": "雨季塌方封闭"},
        ],
        "备注说明": "与乙区同名水源，但属于独立调查片区",
    },
    {
        "调查区编号": "HQ-B",
        "调查区域": "青龙泉乙区",
        "水源名称": "青龙泉",
        "调查档案": 5,
        "区段": [
            {"名称": "北段", "通行状态": "可通行", "备注": "主巡护路"},
            {"名称": "南段", "通行状态": "可通行", "备注": "缓坡林道"},
        ],
        "备注说明": "与甲区同名水源，但属于独立调查片区",
    },
    {
        "调查区编号": "HQ-C",
        "调查区域": "青龙泉邻区",
        "水源名称": "青龙泉",
        "调查档案": None,
        "区段": [
            {"名称": "北段", "通行状态": "可通行", "备注": "邻区水源巡护路"},
            {"名称": "南段", "通行状态": "可通行", "备注": "邻区水源巡护路"},
        ],
        "备注说明": "同名水源的邻区，巡护范围不能用于甲/乙区委托",
    },
]

SEED_CREWS: list[dict[str, Any]] = [
    {"班组": "甲区巡护班", "巡护范围": ["HQ-A"], "班次": "白班", "负责人": "巡护员甲"},
    {"班组": "乙区巡护班", "巡护范围": ["HQ-B"], "班次": "白班", "负责人": "巡护员乙"},
    {"班组": "邻区巡护班", "巡护范围": ["HQ-C"], "班次": "白班", "负责人": "巡护员丙"},
    {"班组": "晚班巡护班", "巡护范围": ["HQ-A", "HQ-B"], "班次": "晚班", "负责人": "夜班值班员"},
]


class CoverageService:
    """内存版覆盖委托仓库；使用可重入锁保证并发回执只核销一次。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    # ------------------------------------------------------------------ 初始化
    def reset(self) -> None:
        with self._lock:
            self.areas: list[dict[str, Any]] = copy.deepcopy(SEED_AREAS)
            self.crews: list[dict[str, Any]] = copy.deepcopy(SEED_CREWS)
            self.assignments: list[dict[str, Any]] = []
            self.receipts: list[dict[str, Any]] = []
            self.write_offs: list[dict[str, Any]] = []
            self._next_assignment_id = 1
            self._next_receipt_id = 1
            self._next_write_off_id = 1
            # 同一委托 + 区段 + 轮次只允许一个核销号
            self._write_off_index: dict[tuple[int, str, int], dict[str, Any]] = {}
            # 为两处同名水源的复查档案各建一份待认领委托，调查员进页面即可看到待办。
            for survey_id in (4, 5):
                survey = store.find("habitat_survey", survey_id)
                if survey is not None:
                    try:
                        self.apply_for_review(survey_id, retain_whole_area_quota=True)
                    except CoverageError:
                        continue

    # ------------------------------------------------------------------ 基础工具
    def _find_assignment(self, ref: int | str) -> dict[str, Any] | None:
        if isinstance(ref, str):
            stripped = ref.strip()
            for row in self.assignments:
                if row.get("委托编号") == stripped or str(row.get("id")) == stripped:
                    return row
            return None
        return next((row for row in self.assignments if int(row.get("id", 0)) == int(ref)), None)

    def _assignment_ref(self, ref: Any) -> dict[str, Any]:
        """把委托 id、委托编号或空值统一解析成一份委托；空值用于优先匹配当前开放委托。"""
        if ref in (None, ""):
            open_rows = [row for row in self.assignments if row.get("轮次状态") == "进行中"]
            if len(open_rows) == 1:
                return open_rows[0]
            raise CoverageError("请指定覆盖委托编号或委托 id")
        if isinstance(ref, str) and ref.strip().isdigit():
            ref = int(ref.strip())
        assignment = self._find_assignment(ref)
        if assignment is None:
            raise CoverageError(f"覆盖委托 {ref} 不存在", status_code=404)
        return assignment

    def _find_area(self, code: str | None, name: str | None = None) -> dict[str, Any] | None:
        if code:
            for area in self.areas:
                if area["调查区编号"] == code:
                    return area
        if name:
            # 只做调查档案全名匹配，绝不用水源名匹配，避免同名水源串区。
            for area in self.areas:
                if area["调查区域"] == name:
                    return area
        return None

    def _find_crew(self, name: str | None) -> dict[str, Any] | None:
        if not name:
            return None
        for crew in self.crews:
            if crew["班组"] == name:
                return crew
        return None

    def _scope_tokens(self, raw: Any) -> list[str]:
        if raw is None:
            return []
        if isinstance(raw, (list, tuple, set)):
            return [str(item).strip() for item in raw if str(item).strip()]
        return [
            token.strip()
            for token in str(raw).replace("，", ",").replace("、", ",").split(",")
            if token.strip()
        ]

    def _scope_covers(self, scope: Any, area: dict[str, Any]) -> bool:
        """巡护范围按调查区编号或完整调查区域名匹配；水源名不算覆盖。"""
        tokens = self._scope_tokens(scope)
        for token in tokens:
            if token == area["调查区编号"] or token == area["调查区域"]:
                return True
        return False

    def _resolve_scope(self, crew_name: str | None, provided: Any) -> list[str]:
        crew = self._find_crew(crew_name)
        if crew is not None:
            return list(crew.get("巡护范围", []))
        tokens = self._scope_tokens(provided)
        if tokens:
            return tokens
        raise CoverageError(f"班组「{crew_name or '未填写'}」未登记巡护范围，无法判断能否认领")

    def _require_scope(self, crew_name: str | None, provided: Any, area: dict[str, Any]) -> list[str]:
        scope = self._resolve_scope(crew_name, provided)
        if not self._scope_covers(scope, area):
            raise CoverageError(
                f"班组「{crew_name or '未填写'}」巡护范围未覆盖调查区 {area['调查区编号']}"
                f"（{area['调查区域']}）；同名水源「{area.get('水源名称', '')}」的其他片区巡护不能代办",
                status_code=403,
            )
        return scope

    def _ensure_area_for_survey(self, survey: dict[str, Any]) -> dict[str, Any]:
        code = str(survey.get("调查区编号") or "").strip()
        area = self._find_area(code, str(survey.get("调查区域") or "").strip())
        if area is not None:
            if survey.get("id") is not None and area.get("调查档案") is None:
                area["调查档案"] = int(survey["id"])
            # 同名水源可能有多份档案：以完整调查区域名命中的片区号为准，回填到档案上。
            survey["调查区编号"] = area["调查区编号"]
            if not survey.get("水源名称"):
                survey["水源名称"] = area.get("水源名称", "")
            return area

        # 兼容老调查档案：没有片区编号时自动建一个独立片区，编号来自档案，绝不按水源名合并。
        code = code or f"HQ-{int(survey.get('id', 0)):03d}"
        name = str(survey.get("调查区域") or code).strip()
        area = {
            "调查区编号": code,
            "调查区域": name,
            "水源名称": str(survey.get("水源名称") or name),
            "调查档案": int(survey["id"]) if survey.get("id") is not None else None,
            "区段": [
                {"名称": "北段", "通行状态": "可通行", "备注": "默认区段"},
                {"名称": "南段", "通行状态": "可通行", "备注": "默认区段"},
            ],
            "备注说明": "由调查档案自动建立片区",
        }
        self.areas.append(area)
        return area

    @staticmethod
    def _snapshot(area: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "名称": segment["名称"],
                "通行状态": segment.get("通行状态", "可通行"),
                "备注": segment.get("备注", ""),
            }
            for segment in area.get("区段", [])
        ]

    def _segment(self, assignment: dict[str, Any], name: str) -> dict[str, Any] | None:
        return next((seg for seg in assignment["区段"] if seg["名称"] == name), None)

    def _refresh_status(self, assignment: dict[str, Any]) -> None:
        accepted = [seg for seg in assignment["区段"] if seg.get("验收状态") == "已验收"]
        walked = [seg for seg in assignment["区段"] if seg.get("核销状态") == "已核销"]
        transferred = [seg for seg in assignment["区段"] if seg.get("转派委托")]
        if (
            assignment["区段"]
            and not transferred
            and all(seg.get("验收状态") == "已验收" for seg in assignment["区段"])
        ):
            assignment["状态"] = "已验收"
            assignment["轮次状态"] = "已关闭"
            assignment["复查完成"] = True
            assignment["完成时间"] = assignment.get("完成时间") or now_text()
        elif transferred and accepted and all(
            seg.get("验收状态") == "已验收"
            for seg in assignment["区段"]
            if not seg.get("转派委托")
        ):
            # 自己负责的区段验收完了，但未覆盖区段已经转派：整区复查未完成。
            assignment["状态"] = "已转派"
            assignment["复查完成"] = False
        elif accepted:
            assignment["状态"] = "部分验收"
        elif assignment.get("认领班组"):
            assignment["状态"] = "已认领"
        else:
            assignment["状态"] = "待认领"
        assignment["已核销区段数"] = len(walked)
        assignment["已验收区段数"] = len(accepted)
        assignment["未走到区段"] = [
            seg["名称"] for seg in assignment["区段"]
            if seg.get("核销状态") != "已核销" and seg.get("验收状态") != "已验收"
        ]
        assignment["已转派区段"] = [
            seg["名称"] for seg in assignment["区段"] if seg.get("转派委托")
        ]

    def _assignment_view(self, assignment: dict[str, Any]) -> dict[str, Any]:
        self._refresh_status(assignment)
        return assignment

    def _open_segments(self, assignment: dict[str, Any]) -> list[str]:
        """还能提交回执的区段：未封闭、未核销、未验收、未转派。"""
        return [
            seg["名称"]
            for seg in assignment["区段"]
            if seg.get("通行状态") != "封闭"
            and seg.get("核销状态") != "已核销"
            and seg.get("验收状态") != "已验收"
            and not seg.get("转派委托")
        ]

    def _patrol_scope_ok(self, patrol: dict[str, Any], area: dict[str, Any]) -> bool:
        """判断巡护记录是否真的属于目标调查区。

        同一水源可能有多个调查片区，因此水源名本身不构成巡护范围；
        只有调查区编号、完整调查区域名或显式巡护范围才能说明它覆盖了该片区。
        """
        patrol_area = str(patrol.get("调查区编号") or "").strip()
        if patrol_area:
            return patrol_area == area["调查区编号"]
        scope = patrol.get("巡护范围")
        if scope:
            return self._scope_covers(scope, area)

        route = str(patrol.get("巡护路线") or "").strip()
        if not route:
            # 没写片区信息的老记录不做片区判断，避免误伤历史数据。
            return True
        # 路线里点名了别的调查区编号或别的完整调查区域名，明确不能代办。
        for other in self.areas:
            if other["调查区编号"] == area["调查区编号"]:
                continue
            if other["调查区编号"] in route or other["调查区域"] in route:
                return False
        if route == area["调查区域"] or area["调查区编号"] in route:
            return True
        # 只写了水源名且该水源被多个片区共用：无法证明覆盖目标片区，不能代办。
        water = str(area.get("水源名称") or "")
        if water and water in route:
            same_water = [item for item in self.areas if item.get("水源名称") == water]
            if len(same_water) > 1:
                return False
        return True

    # ------------------------------------------------------------------ 查询
    def list_areas(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self.areas)

    def list_crews(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self.crews)

    def list_assignments(
        self,
        *,
        area_code: str | None = None,
        crew: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.assignments
            if area_code:
                rows = [row for row in rows if row.get("调查区编号") == area_code]
            if crew:
                rows = [
                    row for row in rows
                    if row.get("认领班组") == crew or row.get("接班班组") == crew
                ]
            if status:
                rows = [row for row in rows if row.get("状态") == status]
            return [copy.deepcopy(self._assignment_view(row)) for row in rows]

    def get_assignment(self, assignment_id: int) -> dict[str, Any]:
        with self._lock:
            assignment = self._find_assignment(assignment_id)
            if assignment is None:
                raise CoverageError(f"覆盖委托 {assignment_id} 不存在", status_code=404)
            return copy.deepcopy(self._assignment_view(assignment))

    def verify(self, assignment_id: int) -> dict[str, Any]:
        with self._lock:
            assignment = self._find_assignment(assignment_id)
            if assignment is None:
                raise CoverageError(f"覆盖委托 {assignment_id} 不存在", status_code=404)
            self._refresh_status(assignment)
            segments = []
            for snapshot in assignment["派工区段快照"]:
                live = self._segment(assignment, snapshot["名称"]) or {}
                segments.append({
                    "名称": snapshot["名称"],
                    "派工时通行状态": snapshot["通行状态"],
                    "当前通行状态": live.get("通行状态", snapshot["通行状态"]),
                    "核销状态": live.get("核销状态", "未核销"),
                    "验收状态": live.get("验收状态", "待验收"),
                    "核销号": live.get("核销号"),
                    "走了没有": live.get("核销状态") == "已核销",
                    "是否已转派": bool(live.get("转派委托")),
                })
            complete = bool(assignment["区段"]) and all(
                seg["验收状态"] == "已验收" for seg in segments
            ) and not any(seg["是否已转派"] for seg in segments)
            return {
                "ok": True,
                "委托编号": assignment["委托编号"],
                "调查区编号": assignment["调查区编号"],
                "调查区域": assignment["调查区域"],
                "派工区段快照": copy.deepcopy(assignment["派工区段快照"]),
                "区段": segments,
                "完成复查": complete,
                "未走到区段": [seg["名称"] for seg in segments if not seg["走了没有"]],
                "派工后新增区段": sorted(
                    set(self._area_segment_names(assignment)) - {seg["名称"] for seg in assignment["区段"]}
                ),
                "说明": "按派工当时区段快照核对，重新划区不影响既有委托",
            }

    def _area_segment_names(self, assignment: dict[str, Any]) -> list[str]:
        area = self._find_area(assignment.get("调查区编号"))
        return [seg["名称"] for seg in area.get("区段", [])] if area else []

    # ------------------------------------------------------------------ 委托建立
    def apply_for_review(
        self,
        survey_id: int,
        *,
        applicant: str = "调查负责人",
        retain_whole_area_quota: bool = True,
        round_no: int | None = None,
        reuse_open: bool = False,
        segments: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            survey = store.find("habitat_survey", survey_id)
            if survey is None:
                raise CoverageError(f"调查档案 {survey_id} 不存在", status_code=404)
            area = self._ensure_area_for_survey(survey)

            if reuse_open:
                existing = next(
                    (
                        row for row in self.assignments
                        if row.get("调查档案") == survey_id
                        and row.get("状态") not in ("已验收", "已关闭", "已转派")
                        and row.get("轮次状态") == "进行中"
                    ),
                    None,
                )
                if existing is not None:
                    self._refresh_status(existing)
                    return {
                        "ok": True,
                        "message": f"调查档案 {survey_id} 已有覆盖委托 {existing['委托编号']}",
                        "assignment": copy.deepcopy(existing),
                        "reused": True,
                    }

            snapshot = self._snapshot(area)
            if segments is not None:
                requested = [str(name) for name in segments]
                snapshot = [seg for seg in snapshot if seg["名称"] in requested] or snapshot

            assignment_id = self._next_assignment_id
            self._next_assignment_id += 1
            assignment = {
                "id": assignment_id,
                "委托编号": f"CV-{assignment_id:04d}",
                "委托类型": "复查覆盖",
                "调查档案": survey_id,
                "调查区域": area["调查区域"],
                "调查区编号": area["调查区编号"],
                "水源名称": area.get("水源名称", ""),
                "申请人": applicant,
                "轮次": round_no or 1,
                "轮次状态": "进行中",
                "状态": "待认领",
                "认领班组": None,
                "巡护范围": [],
                "接班班组": None,
                "保留整区复查名额": bool(retain_whole_area_quota),
                "整区复查名额": "保留" if retain_whole_area_quota else "待占用",
                "派工区段快照": copy.deepcopy(snapshot),
                "区段": [
                    {
                        **copy.deepcopy(seg),
                        "核销状态": "未核销",
                        "验收状态": "待验收",
                        "核销号": None,
                        "巡护记录id": None,
                        "核销时间": None,
                        "核销班组": None,
                        "验收时间": None,
                        "验收人": None,
                        "转派委托": None,
                    }
                    for seg in snapshot
                ],
                "来源委托": None,
                "派工时间": now_text(),
                "认领时间": None,
                "完成时间": None,
                "复查完成": False,
                "已核销区段数": 0,
                "已验收区段数": 0,
                "未走到区段": [seg["名称"] for seg in snapshot],
                "已转派区段": [],
            }
            self.assignments.append(assignment)
            survey["覆盖委托编号"] = assignment["委托编号"]
            survey["覆盖委托状态"] = assignment["状态"]
            survey["保留整区复查名额"] = bool(retain_whole_area_quota)
            return {
                "ok": True,
                "message": f"已为调查档案 {survey_id} 建立覆盖委托 {assignment['委托编号']}",
                "assignment": copy.deepcopy(self._assignment_view(assignment)),
                "reused": False,
            }

    def ensure_area(
        self,
        *,
        area_code: str,
        area_name: str,
        water_name: str = "",
        segments: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._find_area(area_code, area_name) is not None:
                raise CoverageError(f"调查区 {area_code} 已存在")
            area = {
                "调查区编号": area_code,
                "调查区域": area_name,
                "水源名称": water_name or area_name,
                "调查档案": None,
                "区段": [
                    {"名称": name, "通行状态": "可通行", "备注": "登记区段"}
                    for name in (segments or ["北段", "南段"])
                ],
                "备注说明": "手工登记片区",
            }
            self.areas.append(area)
            return copy.deepcopy(area)

    # ------------------------------------------------------------------ 认领
    def claim(
        self,
        assignment_id: int,
        *,
        crew_name: str,
        patrol_scope: Any = None,
    ) -> dict[str, Any]:
        with self._lock:
            assignment = self._find_assignment(assignment_id)
            if assignment is None:
                raise CoverageError(f"覆盖委托 {assignment_id} 不存在", status_code=404)
            area = self._find_area(assignment["调查区编号"])
            if area is None:
                raise CoverageError(f"委托所在调查区 {assignment['调查区编号']} 不存在", status_code=404)
            self._refresh_status(assignment)
            if assignment["状态"] != "待认领":
                raise CoverageError(
                    f"覆盖委托 {assignment['委托编号']} 当前状态为 {assignment['状态']}，不能重复认领"
                )
            scope = self._require_scope(crew_name, patrol_scope, area)
            assignment["认领班组"] = crew_name
            assignment["巡护范围"] = scope
            assignment["认领时间"] = now_text()
            assignment["状态"] = "已认领"
            survey = store.find("habitat_survey", assignment["调查档案"])
            if survey is not None:
                survey["覆盖委托状态"] = assignment["状态"]
                survey["认领班组"] = crew_name
            return {
                "ok": True,
                "message": f"班组「{crew_name}」已认领 {assignment['委托编号']}（{area['调查区域']}）",
                "assignment": copy.deepcopy(self._assignment_view(assignment)),
            }

    def register_crew(
        self,
        *,
        crew_name: str,
        patrol_scope: Any,
        shift: str = "白班",
        lead: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            scope = self._scope_tokens(patrol_scope)
            if not scope:
                raise CoverageError("班组巡护范围不能为空")
            existing = self._find_crew(crew_name)
            if existing is not None:
                existing["巡护范围"] = scope
                existing["班次"] = shift
                if lead:
                    existing["负责人"] = lead
                return {"ok": True, "message": f"班组「{crew_name}」已更新", "crew": copy.deepcopy(existing)}
            crew = {"班组": crew_name, "巡护范围": scope, "班次": shift, "负责人": lead}
            self.crews.append(crew)
            return {"ok": True, "message": f"班组「{crew_name}」已登记", "crew": copy.deepcopy(crew)}

    # ------------------------------------------------------------------ 区段状态
    def set_segment_passability(
        self,
        assignment_id: int,
        segment_name: str,
        *,
        passability: str,
        sync_area: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            assignment = self._find_assignment(assignment_id)
            if assignment is None:
                raise CoverageError(f"覆盖委托 {assignment_id} 不存在", status_code=404)
            if passability not in ("可通行", "封闭"):
                raise CoverageError("通行状态只能是「可通行」或「封闭」")
            segment = self._segment(assignment, segment_name)
            if segment is None:
                raise CoverageError(
                    f"区段「{segment_name}」不在委托 {assignment['委托编号']} 派工时的区段快照内"
                )
            segment["通行状态"] = passability
            segment["通行状态变更时间"] = now_text()
            if sync_area:
                area = self._find_area(assignment["调查区编号"])
                if area is not None:
                    area_segment = next(
                        (seg for seg in area.get("区段", []) if seg["名称"] == segment_name),
                        None,
                    )
                    if area_segment is not None:
                        area_segment["通行状态"] = passability
            return {
                "ok": True,
                "message": f"{assignment['委托编号']} 的{segment_name}已设为「{passability}」",
                "assignment": copy.deepcopy(self._assignment_view(assignment)),
            }

    # ------------------------------------------------------------------ 回执与核销
    def _validate_receipt_inputs(
        self,
        assignment: dict[str, Any],
        segment_name: str,
        *,
        crew_name: str | None,
        patrol_scope: Any,
        patrol_id: int | None,
        takeover: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        self._refresh_status(assignment)
        if assignment["状态"] in ("已验收", "已关闭"):
            raise CoverageError(f"覆盖委托 {assignment['委托编号']} 已结束，不能再提交回执", status_code=409)
        if assignment["轮次状态"] == "已关闭":
            raise CoverageError(f"委托 {assignment['委托编号']} 的原轮次已关闭，需新开轮次")
        segment = self._segment(assignment, segment_name)
        if segment is None:
            raise CoverageError(
                f"区段「{segment_name}」不在派工当时快照内，不能用新划区替代既有委托核对"
            )
        if segment.get("转派委托"):
            raise CoverageError(
                f"区段「{segment_name}」已转派给 {segment['转派委托']}，不能在本委托重复核销"
            )
        if segment.get("通行状态") == "封闭":
            raise CoverageError(f"区段「{segment_name}」仍封闭，不能提交覆盖回执")

        area = self._find_area(assignment["调查区编号"])
        if area is None:
            raise CoverageError(f"调查区 {assignment['调查区编号']} 不存在", status_code=404)
        if crew_name:
            self._require_scope(crew_name, patrol_scope, area)
            claimed = assignment.get("认领班组")
            if not claimed:
                # 有巡护范围的班组提交回执即视为接活；没有范围时上面已经拒绝。
                assignment["认领班组"] = crew_name
                assignment["巡护范围"] = list(
                    self._resolve_scope(crew_name, patrol_scope)
                )
                assignment["认领时间"] = assignment.get("认领时间") or now_text()
            elif claimed != crew_name and assignment.get("接班班组") != crew_name and not takeover:
                raise CoverageError(
                    f"委托 {assignment['委托编号']} 已由「{claimed}」认领；"
                    f"「{crew_name}」需先凭回执接手才能继续核销",
                    status_code=409,
                )

        patrol = store.find("patrol_record", patrol_id) if patrol_id is not None else None
        if patrol_id is not None and patrol is None:
            raise CoverageError(f"巡护记录 {patrol_id} 不存在", status_code=404)
        if patrol is not None and not self._patrol_scope_ok(patrol, area):
            raise CoverageError(
                f"巡护记录 {patrol_id} 属于「{patrol.get('调查区编号') or patrol.get('巡护路线', '其他片区')}」，"
                f"不能代办 {area['调查区编号']}（{area['调查区域']}）的覆盖回执；同名水源不构成巡护范围",
                status_code=403,
            )
        return segment, patrol

    def submit_receipt(
        self,
        assignment_ref: int | str,
        segment_name: str,
        *,
        crew_name: str | None = None,
        patrol_scope: Any = None,
        patrol_id: int | None = None,
        round_no: int | None = None,
        receipt_code: str | None = None,
        takeover: bool = False,
        review: bool = False,
        operator: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            assignment = self._assignment_ref(assignment_ref)
            segment, patrol = self._validate_receipt_inputs(
                assignment, segment_name,
                crew_name=crew_name, patrol_scope=patrol_scope, patrol_id=patrol_id,
                takeover=takeover,
            )
            effective_round = int(round_no or assignment["轮次"])
            if effective_round != int(assignment["轮次"]):
                raise CoverageError(
                    f"委托 {assignment['委托编号']} 当前为第 {assignment['轮次']} 轮，"
                    f"不能直接按第 {effective_round} 轮核销；新轮次需另开委托"
                )
            key = (int(assignment["id"]), segment_name, effective_round)
            existing = self._write_off_index.get(key)
            if existing is not None:
                return self._record_duplicate(
                    assignment, segment, existing, patrol,
                    crew_name=crew_name, receipt_code=receipt_code,
                    takeover=takeover, review=review, operator=operator,
                )

            write_off_id = self._next_write_off_id
            self._next_write_off_id += 1
            write_off = {
                "id": write_off_id,
                "核销号": f"WO-{write_off_id:04d}",
                "委托id": assignment["id"],
                "委托编号": assignment["委托编号"],
                "调查区编号": assignment["调查区编号"],
                "区段": segment_name,
                "轮次": effective_round,
                "巡护记录id": patrol_id,
                "班组": crew_name or assignment.get("认领班组"),
                "操作人": operator or crew_name or assignment.get("认领班组"),
                "核销时间": now_text(),
            }
            self.write_offs.append(write_off)
            self._write_off_index[key] = write_off

            segment["核销状态"] = "已核销"
            segment["核销号"] = write_off["核销号"]
            segment["巡护记录id"] = patrol_id
            segment["核销时间"] = write_off["核销时间"]
            segment["核销班组"] = write_off["班组"]
            if takeover and crew_name:
                assignment["接班班组"] = crew_name
                assignment["接班时间"] = now_text()
            self._refresh_status(assignment)

            receipt_id = self._next_receipt_id
            self._next_receipt_id += 1
            receipt = {
                "id": receipt_id,
                "回执编号": receipt_code or f"GP-{receipt_id:04d}",
                "委托id": assignment["id"],
                "委托编号": assignment["委托编号"],
                "调查区编号": assignment["调查区编号"],
                "区段": segment_name,
                "轮次": effective_round,
                "巡护记录id": patrol_id,
                "班组": crew_name or assignment.get("认领班组"),
                "核销号": write_off["核销号"],
                "实际核销号": write_off["核销号"],
                "状态": "已核销",
                "重复": False,
                "提交时间": now_text(),
                "接班": bool(takeover),
            }
            self.receipts.append(receipt)

            if patrol is not None:
                patrol["核销号"] = write_off["核销号"]
                patrol["覆盖委托编号"] = assignment["委托编号"]
                patrol["覆盖回执编号"] = receipt["回执编号"]
                patrol["覆盖区段"] = segment_name
                if review:
                    patrol["status"] = "已审阅"
                    patrol["pending"] = False
                    patrol["完成区段"] = segment_name

            survey = store.find("habitat_survey", assignment["调查档案"])
            if survey is not None:
                survey["覆盖委托状态"] = assignment["状态"]
                survey["覆盖委托核销数"] = assignment["已核销区段数"]

            return {
                "ok": True,
                "message": f"{assignment['委托编号']} 的{segment_name}已核销，核销号 {write_off['核销号']}",
                "duplicate": False,
                "write_off": copy.deepcopy(write_off),
                "receive": copy.deepcopy(receipt),
                "assignment": copy.deepcopy(self._assignment_view(assignment)),
                "未覆盖区段": [
                    seg["名称"] for seg in assignment["区段"]
                    if seg.get("核销状态") != "已核销" and not seg.get("转派委托")
                ],
            }

    def _record_duplicate(
        self,
        assignment: dict[str, Any],
        segment: dict[str, Any],
        write_off: dict[str, Any],
        patrol: dict[str, Any] | None,
        *,
        crew_name: str | None,
        receipt_code: str | None,
        takeover: bool,
        review: bool,
        operator: str,
    ) -> dict[str, Any]:
        """并发/重复回执：不再生成核销号，实际巡护记录仍挂到原核销号。"""
        receipt_id = self._next_receipt_id
        self._next_receipt_id += 1
        receipt = {
            "id": receipt_id,
            "回执编号": receipt_code or f"GP-{receipt_id:04d}",
            "委托id": assignment["id"],
            "委托编号": assignment["委托编号"],
            "调查区编号": assignment["调查区编号"],
            "区段": segment["名称"],
            "轮次": write_off["轮次"],
            "巡护记录id": patrol.get("id") if patrol else None,
            "班组": crew_name or assignment.get("认领班组"),
            "核销号": write_off["核销号"],
            "实际核销号": write_off["核销号"],
            "状态": "重复回执",
            "重复": True,
            "提交时间": now_text(),
            "接班": bool(takeover),
        }
        self.receipts.append(receipt)
        if patrol is not None:
            # 实际巡护记录仍关联原核销号，不新建第二个核销号。
            patrol["核销号"] = write_off["核销号"]
            patrol["覆盖委托编号"] = assignment["委托编号"]
            patrol["覆盖回执编号"] = receipt["回执编号"]
            patrol["覆盖区段"] = segment["名称"]
            patrol["重复回执"] = True
            if review:
                patrol["status"] = "已审阅"
                patrol["pending"] = False
                patrol["完成区段"] = segment["名称"]
        if takeover and crew_name:
            assignment["接班班组"] = crew_name
            assignment["接班时间"] = assignment.get("接班时间") or now_text()
        return {
            "ok": True,
            "message": (
                f"{assignment['委托编号']} 的{segment['名称']}已核销过，"
                f"本次为重复回执，仍使用原核销号 {write_off['核销号']}"
            ),
            "duplicate": True,
            "write_off": copy.deepcopy(write_off),
            "receive": copy.deepcopy(receipt),
            "assignment": copy.deepcopy(self._assignment_view(assignment)),
            "未覆盖区段": [
                seg["名称"] for seg in assignment["区段"]
                if seg.get("核销状态") != "已核销" and not seg.get("转派委托")
            ],
        }

    def review_patrol(
        self,
        patrol_id: int,
        assignment_ref: int | str,
        segments: Iterable[str] | str,
        *,
        crew_name: str | None = None,
        patrol_scope: Any = None,
        operator: str = "",
    ) -> dict[str, Any]:
        """审阅巡护记录：只核销实际完成的区段，未走到的区段保持原状。"""
        names = (
            [part.strip() for part in segments.replace("、", ",").replace("，", ",").split(",") if part.strip()]
            if isinstance(segments, str)
            else [str(name).strip() for name in segments if str(name).strip()]
        )
        if not names:
            raise CoverageError("请至少提交一个实际走到的区段")
        patrol = store.find("patrol_record", patrol_id)
        if patrol is None:
            raise CoverageError(f"巡护记录 {patrol_id} 不存在", status_code=404)
        with self._lock:
            assignment = self._assignment_ref(assignment_ref)
            area = self._find_area(assignment["调查区编号"])
            if area is None:
                raise CoverageError(f"调查区 {assignment['调查区编号']} 不存在", status_code=404)
            # 巡护记录必须来自该调查区；同名水源的邻区记录不能代办。
            if not self._patrol_scope_ok(patrol, area):
                return {
                    "ok": False,
                    "message": (
                        f"巡护记录 {patrol_id} 属于"
                        f"「{patrol.get('调查区编号') or patrol.get('巡护路线', '其他片区')}」，"
                        f"不能代办 {area['调查区编号']}（{area['调查区域']}）的覆盖回执；"
                        f"同名水源不构成巡护范围"
                    ),
                    "errors": ["同名水源的其他片区巡护不能代办"],
                    "write_offs": [],
                    "assignment": copy.deepcopy(self._assignment_view(assignment)),
                    "未覆盖区段": [
                        seg["名称"] for seg in assignment["区段"]
                        if seg.get("核销状态") != "已核销" and not seg.get("转派委托")
                    ],
                }
            crew = crew_name or str(patrol.get("班组") or assignment.get("认领班组") or "")
            if assignment.get("认领班组") and crew and crew != assignment["认领班组"]:
                crew_registered = self._find_crew(crew)
                if crew_registered is None or not self._scope_covers(
                    crew_registered.get("巡护范围"), area
                ):
                    return {
                        "ok": False,
                        "message": f"巡护记录 {patrol_id} 的班组「{crew}」不是该委托的认领班组，不能核销",
                        "errors": [f"班组「{crew}」不在该委托巡护范围内"],
                        "write_offs": [],
                        "assignment": copy.deepcopy(self._assignment_view(assignment)),
                        "未覆盖区段": [
                            seg["名称"] for seg in assignment["区段"]
                            if seg.get("核销状态") != "已核销" and not seg.get("转派委托")
                        ],
                    }
            results = []
            errors: list[str] = []
            for name in names:
                try:
                    result = self.submit_receipt(
                        assignment["id"], name,
                        crew_name=crew, patrol_scope=patrol_scope,
                        patrol_id=patrol_id, review=True, operator=operator,
                    )
                    results.append(result)
                except CoverageError as error:
                    errors.append(error.message)
            if errors:
                # 有错误时不影响已成功提交的区段，但明确列出未提交项。
                return {
                    "ok": bool(results),
                    "message": "部分区段未核销：" + "；".join(errors),
                    "write_offs": [result["write_off"] for result in results],
                    "errors": errors,
                    "assignment": copy.deepcopy(self._assignment_view(assignment)),
                    "未覆盖区段": [
                        seg["名称"] for seg in assignment["区段"]
                        if seg.get("核销状态") != "已核销" and not seg.get("转派委托")
                    ],
                }
            patrol["审阅时间"] = now_text()
            return {
                "ok": True,
                "message": f"巡护记录 {patrol_id} 已按覆盖委托核销 {len(results)} 个区段",
                "write_offs": [result["write_off"] for result in results],
                "duplicates": [result["duplicate"] for result in results],
                "assignment": copy.deepcopy(self._assignment_view(assignment)),
                "未覆盖区段": [
                    seg["名称"] for seg in assignment["区段"]
                    if seg.get("核销状态") != "已核销" and not seg.get("转派委托")
                ],
            }

    # ------------------------------------------------------------------ 验收 / 完成
    def accept_segment(
        self,
        assignment_id: int,
        segment_name: str,
        *,
        acceptor: str = "调查负责人",
    ) -> dict[str, Any]:
        with self._lock:
            assignment = self._find_assignment(assignment_id)
            if assignment is None:
                raise CoverageError(f"覆盖委托 {assignment_id} 不存在", status_code=404)
            segment = self._segment(assignment, segment_name)
            if segment is None:
                raise CoverageError(f"区段「{segment_name}」不在派工当时快照内")
            if segment.get("转派委托"):
                raise CoverageError(f"区段「{segment_name}」已转派给 {segment['转派委托']}，不能在本委托验收")
            if segment.get("验收状态") == "已验收":
                return {
                    "ok": True,
                    "message": f"{segment_name}已经验收",
                    "assignment": copy.deepcopy(self._assignment_view(assignment)),
                    "already_accepted": True,
                }
            if segment.get("核销状态") != "已核销":
                raise CoverageError(
                    f"区段「{segment_name}」没有实际走到的核销记录，不得标记为已完成复查",
                    status_code=409,
                )
            segment["验收状态"] = "已验收"
            segment["验收时间"] = now_text()
            segment["验收人"] = acceptor
            self._refresh_status(assignment)
            if assignment["状态"] == "已验收":
                if assignment.get("保留整区复查名额"):
                    assignment["整区复查名额"] = "保留"
                else:
                    assignment["整区复查名额"] = "已占用"
            survey = store.find("habitat_survey", assignment["调查档案"])
            if survey is not None:
                survey["覆盖委托状态"] = assignment["状态"]
                survey["已验收区段"] = [
                    seg["名称"] for seg in assignment["区段"] if seg.get("验收状态") == "已验收"
                ]
                if assignment["状态"] == "已验收" and not assignment.get("保留整区复查名额"):
                    survey["复查完成"] = True
            return {
                "ok": True,
                "message": f"{assignment['委托编号']} 的{segment_name}已验收",
                "assignment": copy.deepcopy(self._assignment_view(assignment)),
                "保留整区复查名额": bool(assignment.get("保留整区复查名额")),
                "整区复查名额": assignment.get("整区复查名额"),
            }

    def complete_assignment(
        self,
        assignment_id: int,
        *,
        consume_quota: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            assignment = self._find_assignment(assignment_id)
            if assignment is None:
                raise CoverageError(f"覆盖委托 {assignment_id} 不存在", status_code=404)
            self._refresh_status(assignment)
            unfinished = [
                seg["名称"] for seg in assignment["区段"]
                if seg.get("验收状态") != "已验收" and not seg.get("转派委托")
            ]
            transferred = [
                seg["名称"] for seg in assignment["区段"] if seg.get("转派委托")
            ]
            if unfinished:
                raise CoverageError(
                    "以下区段尚未走到并验收，不能标记为已完成复查："
                    + "、".join(unfinished),
                    status_code=409,
                )
            if transferred:
                # 未覆盖区段已经转派给新委托：本委托只结清自己负责的部分，
                # 整区并没有复查完成，不能把调查档案标成已完成。
                assignment["状态"] = "已转派"
                assignment["轮次状态"] = "已关闭"
                assignment["复查完成"] = False
                assignment["完成时间"] = assignment.get("完成时间") or now_text()
                survey = store.find("habitat_survey", assignment["调查档案"])
                if survey is not None:
                    survey["覆盖委托状态"] = "已转派"
                return {
                    "ok": True,
                    "message": (
                        f"{assignment['委托编号']} 已核销区段验收完毕；"
                        f"未覆盖区段 {'、'.join(transferred)} 已转派，整区复查尚未完成"
                    ),
                    "assignment": copy.deepcopy(self._assignment_view(assignment)),
                    "整区复查名额": assignment["整区复查名额"],
                    "转派区段": transferred,
                    "复查完成": False,
                }
            assignment["状态"] = "已验收"
            assignment["复查完成"] = True
            assignment["轮次状态"] = "已关闭"
            assignment["完成时间"] = assignment.get("完成时间") or now_text()
            if consume_quota:
                assignment["整区复查名额"] = "已占用"
                assignment["保留整区复查名额"] = False
            elif assignment.get("保留整区复查名额"):
                assignment["整区复查名额"] = "保留"
            survey = store.find("habitat_survey", assignment["调查档案"])
            if survey is not None:
                survey["覆盖委托状态"] = "已验收"
                if consume_quota:
                    survey["复查完成"] = True
                    survey["复查名额"] = "已占用"
                else:
                    survey["复查名额"] = "整区复查名额保留"
            return {
                "ok": True,
                "message": f"{assignment['委托编号']} 全部区段已完成复查",
                "assignment": copy.deepcopy(self._assignment_view(assignment)),
                "整区复查名额": assignment["整区复查名额"],
            }

    # ------------------------------------------------------------------ 未覆盖区段派工
    def dispatch_remaining(self, assignment_id: int, *, applicant: str | None = None) -> dict[str, Any]:
        with self._lock:
            assignment = self._find_assignment(assignment_id)
            if assignment is None:
                raise CoverageError(f"覆盖委托 {assignment_id} 不存在", status_code=404)
            self._refresh_status(assignment)
            remaining = [
                seg for seg in assignment["区段"]
                if seg.get("核销状态") != "已核销"
                and seg.get("验收状态") != "已验收"
                and not seg.get("转派委托")
            ]
            if not remaining:
                raise CoverageError(
                    f"{assignment['委托编号']} 没有未覆盖区段，无需继续派工"
                )

            area = self._find_area(assignment["调查区编号"])
            current = {
                seg["名称"]: seg for seg in (area or {}).get("区段", [])
            }
            snapshot = []
            for seg in remaining:
                source = current.get(seg["名称"], seg)
                snapshot.append({
                    "名称": seg["名称"],
                    "通行状态": source.get("通行状态", seg.get("通行状态", "可通行")),
                    "备注": source.get("备注", seg.get("备注", "")),
                })

            assignment_id_new = self._next_assignment_id
            self._next_assignment_id += 1
            new_assignment = {
                "id": assignment_id_new,
                "委托编号": f"CV-{assignment_id_new:04d}",
                "委托类型": "剩余区段派工",
                "调查档案": assignment["调查档案"],
                "调查区域": assignment["调查区域"],
                "调查区编号": assignment["调查区编号"],
                "水源名称": assignment.get("水源名称", ""),
                "申请人": applicant or assignment.get("申请人", "调查负责人"),
                "轮次": int(assignment["轮次"]) + 1,
                "轮次状态": "进行中",
                "状态": "待认领",
                "认领班组": None,
                "巡护范围": [],
                "接班班组": None,
                "保留整区复查名额": assignment.get("保留整区复查名额", True),
                "整区复查名额": assignment.get("整区复查名额", "保留"),
                "派工区段快照": copy.deepcopy(snapshot),
                "区段": [
                    {
                        **copy.deepcopy(seg),
                        "核销状态": "未核销",
                        "验收状态": "待验收",
                        "核销号": None,
                        "巡护记录id": None,
                        "核销时间": None,
                        "核销班组": None,
                        "验收时间": None,
                        "验收人": None,
                        "转派委托": None,
                    }
                    for seg in snapshot
                ],
                "来源委托": assignment["委托编号"],
                "派工时间": now_text(),
                "认领时间": None,
                "完成时间": None,
                "复查完成": False,
                "已核销区段数": 0,
                "已验收区段数": 0,
                "未走到区段": [seg["名称"] for seg in snapshot],
                "已转派区段": [],
            }
            self.assignments.append(new_assignment)

            for seg in remaining:
                seg["转派委托"] = new_assignment["委托编号"]
                seg["转派时间"] = now_text()
            self._refresh_status(assignment)
            survey = store.find("habitat_survey", assignment["调查档案"])
            if survey is not None:
                survey["最新覆盖委托编号"] = new_assignment["委托编号"]
                survey["未覆盖派工区段"] = [seg["名称"] for seg in snapshot]

            return {
                "ok": True,
                "message": (
                    f"{assignment['委托编号']} 未覆盖的 {len(snapshot)} 个区段已派工为 "
                    f"{new_assignment['委托编号']}"
                ),
                "source_assignment": copy.deepcopy(self._assignment_view(assignment)),
                "assignment": copy.deepcopy(self._assignment_view(new_assignment)),
                "dispatched_segments": [seg["名称"] for seg in snapshot],
            }

    # ------------------------------------------------------------------ 夜班 / 回执接手
    def available_work(self, *, shift: str | None = None, crew_name: str | None = None) -> dict[str, Any]:
        with self._lock:
            crew = self._find_crew(crew_name)
            scope = list(crew.get("巡护范围", [])) if crew else []
            items = []
            for assignment in self.assignments:
                self._refresh_status(assignment)
                if assignment["状态"] in ("已验收", "已关闭"):
                    continue
                area = self._find_area(assignment["调查区编号"])
                if crew is not None and area is not None and not self._scope_covers(scope, area):
                    continue
                open_segments = self._open_segments(assignment)
                if not open_segments and assignment["状态"] != "待认领":
                    continue
                round_open = assignment.get("轮次状态") == "进行中"
                items.append({
                    "委托编号": assignment["委托编号"],
                    "调查区编号": assignment["调查区编号"],
                    "调查区域": assignment["调查区域"],
                    "水源名称": assignment.get("水源名称", ""),
                    "状态": assignment["状态"],
                    "认领班组": assignment.get("认领班组"),
                    "轮次": assignment["轮次"],
                    "轮次状态": assignment.get("轮次状态"),
                    "可领取": assignment["状态"] == "待认领",
                    "可回执区段": open_segments,
                    "可沿原轮次核销": round_open,
                    "说明": (
                        "原轮次仍开放，接手后沿原轮次核销"
                        if round_open else "原轮次已关闭，接手需新开轮次"
                    ),
                })
            return {"ok": True, "shift": shift or "未指定", "items": items, "total": len(items)}

    def list_receipts(self, *, assignment_id: int | None = None) -> dict[str, Any]:
        with self._lock:
            rows = self.receipts
            if assignment_id is not None:
                rows = [row for row in rows if int(row.get("委托id", 0)) == int(assignment_id)]
            return {"ok": True, "items": copy.deepcopy(rows), "total": len(rows)}

    def takeover_receipt(
        self,
        receipt_id: int,
        *,
        crew_name: str,
        shift: str = "晚班",
        patrol_scope: Any = None,
    ) -> dict[str, Any]:
        with self._lock:
            receipt = next(
                (row for row in self.receipts if int(row.get("id", 0)) == int(receipt_id)), None
            )
            if receipt is None:
                raise CoverageError(f"覆盖回执 {receipt_id} 不存在", status_code=404)
            assignment = self._find_assignment(int(receipt["委托id"]))
            if assignment is None:
                raise CoverageError(f"回执关联的覆盖委托 {receipt['委托编号']} 不存在", status_code=404)
            area = self._find_area(assignment["调查区编号"])
            if area is None:
                raise CoverageError(f"调查区 {assignment['调查区编号']} 不存在", status_code=404)
            scope = self._require_scope(crew_name, patrol_scope, area)
            self._refresh_status(assignment)
            round_open = (
                assignment.get("轮次状态") == "进行中"
                and assignment["状态"] not in ("已验收", "已关闭")
            )
            if round_open:
                assignment["接班班组"] = crew_name
                assignment["接班时间"] = now_text()
                receipt["接班班组"] = crew_name
                receipt["接班时间"] = assignment["接班时间"]
                receipt["接班班次"] = shift
                receipt["班次"] = shift
            return {
                "ok": round_open,
                "message": (
                    f"可接手 {assignment['委托编号']}，继续沿原轮次 {assignment['轮次']} 核销"
                    if round_open
                    else f"{assignment['委托编号']} 原轮次 {assignment['轮次']} 已关闭，不能沿原轮次核销，需新开轮次"
                ),
                "can_continue_round": round_open,
                "轮次": assignment["轮次"],
                "轮次状态": assignment.get("轮次状态"),
                "assignment": copy.deepcopy(self._assignment_view(assignment)),
                "receipt": copy.deepcopy(receipt),
                "巡护范围": scope,
                "班次": shift,
                "剩余待核销区段": [
                    seg["名称"] for seg in assignment["区段"]
                    if seg.get("核销状态") != "已核销" and not seg.get("转派委托")
                ],
                "剩余可核销区段": self._open_segments(assignment),
                "封闭待解封区段": [
                    seg["名称"] for seg in assignment["区段"]
                    if seg.get("通行状态") == "封闭" and seg.get("核销状态") != "已核销"
                ],
            }

    # ------------------------------------------------------------------ 重新划区
    def redraw_survey(
        self,
        survey_id: int,
        *,
        segments: Iterable[str | dict[str, Any]],
        water_name: str | None = None,
        passability: str = "可通行",
    ) -> dict[str, Any]:
        with self._lock:
            survey = store.find("habitat_survey", survey_id)
            if survey is None:
                raise CoverageError(f"调查档案 {survey_id} 不存在", status_code=404)
            area = self._ensure_area_for_survey(survey)
            if water_name:
                area["水源名称"] = water_name
                survey["水源名称"] = water_name

            new_segments: list[dict[str, Any]] = []
            for item in segments:
                if isinstance(item, dict):
                    name = str(item.get("名称") or item.get("name") or "").strip()
                    status = str(item.get("通行状态") or item.get("passability") or passability)
                else:
                    name = str(item).strip()
                    status = passability
                if not name:
                    continue
                if status not in ("可通行", "封闭"):
                    raise CoverageError(f"区段「{name}」的通行状态只能是「可通行」或「封闭」")
                new_segments.append({"名称": name, "通行状态": status, "备注": "重新划区"})
            if not new_segments:
                raise CoverageError("重新划区至少需要一个区段")

            area["区段"] = new_segments
            area["重新划区时间"] = now_text()
            survey["区段划分"] = "、".join(seg["名称"] for seg in new_segments)
            survey["重新划区时间"] = area["重新划区时间"]

            compatible = []
            for assignment in self.assignments:
                if assignment.get("调查档案") != survey_id:
                    continue
                self._refresh_status(assignment)
                compatible.append({
                    "委托编号": assignment["委托编号"],
                    "轮次": assignment["轮次"],
                    "状态": assignment["状态"],
                    "派工区段快照": copy.deepcopy(assignment["派工区段快照"]),
                    "按派工时区段核对": True,
                    "当前区段": [seg["名称"] for seg in new_segments],
                    "兼容": True,
                    "说明": "既有委托继续使用派工当时快照，重新划区只影响之后派工的委托",
                })
            return {
                "ok": True,
                "message": f"调查档案 {survey_id} 已重新划区，既有 {len(compatible)} 份委托继续按派工时快照核对",
                "area": copy.deepcopy(area),
                "segments": copy.deepcopy(new_segments),
                "existing_assignments": compatible,
            }


coverage_service = CoverageService()
