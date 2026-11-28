"""覆盖委托业务断言：认领、回执、核销、分段验收、重新划区与夜班接手。

不依赖 pytest，直接 python3 -m unittest backend/tests/test_coverage.py 即可运行。
"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.coverage import CoverageError, coverage_service
from app.store import store


def reset() -> None:
    # 种子数据可能被上一个用例改过，重新从 SEED 载入，保证用例互不影响。
    store.reload()
    coverage_service.reset()


class CoverageBase(unittest.TestCase):
    def setUp(self) -> None:
        reset()

    def assignment(self, area_code: str) -> dict:
        return next(
            row for row in coverage_service.list_assignments() if row["调查区编号"] == area_code
        )


class TestClaimScope(CoverageBase):
    def test_same_name_water_other_area_cannot_claim(self):
        """乙区班组不能认领甲区同名水源的委托。"""
        assignment = self.assignment("HQ-A")
        with self.assertRaises(CoverageError) as ctx:
            coverage_service.claim(assignment["id"], crew_name="乙区巡护班")
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIn("同名水源", ctx.exception.message)

    def test_neighbor_scope_cannot_claim(self):
        """邻区巡护范围（HQ-C）不能代办甲区。"""
        assignment = self.assignment("HQ-A")
        with self.assertRaises(CoverageError) as ctx:
            coverage_service.claim(assignment["id"], crew_name="邻区巡护班")
        self.assertEqual(ctx.exception.status_code, 403)

    def test_area_owner_can_claim_own_area_only(self):
        """甲区班组能认领甲区；乙区班组能认领乙区，互不串区。"""
        a = self.assignment("HQ-A")
        b = self.assignment("HQ-B")
        ok_a = coverage_service.claim(a["id"], crew_name="甲区巡护班")
        self.assertTrue(ok_a["ok"])
        ok_b = coverage_service.claim(b["id"], crew_name="乙区巡护班")
        self.assertTrue(ok_b["ok"])
        self.assertEqual(self.assignment("HQ-A")["认领班组"], "甲区巡护班")
        self.assertEqual(self.assignment("HQ-B")["认领班组"], "乙区巡护班")

    def test_explicit_scope_binds_to_area_code(self):
        """临时班组用巡护范围声明 HQ-A 才能认领甲区。"""
        assignment = self.assignment("HQ-A")
        result = coverage_service.claim(
            assignment["id"], crew_name="临时班组", patrol_scope=["HQ-A"]
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["assignment"]["巡护范围"], ["HQ-A"])


class TestSegmentAndWriteOff(CoverageBase):
    def setUp(self) -> None:
        super().setUp()
        self.a = self.assignment("HQ-A")
        coverage_service.claim(self.a["id"], crew_name="甲区巡护班")

    def test_closed_segment_rejects_receipt(self):
        """南段仍封闭，不能提交覆盖回执。"""
        with self.assertRaises(CoverageError) as ctx:
            coverage_service.submit_receipt(
                self.a["id"], "南段", crew_name="甲区巡护班", patrol_id=4
            )
        self.assertIn("仍封闭", ctx.exception.message)

    def test_north_segment_write_off_keeps_south_open(self):
        """北段核销后，南段仍未覆盖，可以继续派工。"""
        result = coverage_service.submit_receipt(
            self.a["id"], "北段", crew_name="甲区巡护班", patrol_id=4
        )
        self.assertFalse(result["duplicate"])
        self.assertEqual(result["未覆盖区段"], ["南段"])
        assignment = coverage_service.get_assignment(self.a["id"])
        self.assertEqual(assignment["未走到区段"], ["南段"])
        self.assertEqual(assignment["已核销区段数"], 1)

    def test_neighbor_water_patrol_cannot_write_off(self):
        """同名水源邻区（HQ-C）的巡护记录不能代办甲区。"""
        with self.assertRaises(CoverageError) as ctx:
            coverage_service.submit_receipt(
                self.a["id"], "北段", crew_name="甲区巡护班", patrol_id=5
            )
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(coverage_service.get_assignment(self.a["id"])["已核销区段数"], 0)

    def test_unwalked_segment_cannot_be_accepted(self):
        """没走到南段时不能验收南段，也不能整单完成。"""
        coverage_service.submit_receipt(
            self.a["id"], "北段", crew_name="甲区巡护班", patrol_id=4
        )
        coverage_service.accept_segment(self.a["id"], "北段")
        with self.assertRaises(CoverageError) as ctx:
            coverage_service.accept_segment(self.a["id"], "南段")
        self.assertIn("不得标记为已完成复查", ctx.exception.message)
        with self.assertRaises(CoverageError):
            coverage_service.complete_assignment(self.a["id"])

    def test_segments_accepted_separately_then_unseal(self):
        """北段先验收；解封后南段沿回执办理剩余区段，两段分别验收。"""
        coverage_service.submit_receipt(
            self.a["id"], "北段", crew_name="甲区巡护班", patrol_id=4
        )
        coverage_service.accept_segment(self.a["id"], "北段")
        status = coverage_service.get_assignment(self.a["id"])["状态"]
        self.assertEqual(status, "部分验收")

        coverage_service.set_segment_passability(self.a["id"], "南段", passability="可通行")
        result = coverage_service.submit_receipt(
            self.a["id"], "南段", crew_name="甲区巡护班", patrol_id=4
        )
        self.assertFalse(result["duplicate"])
        coverage_service.accept_segment(self.a["id"], "南段")
        final = coverage_service.complete_assignment(self.a["id"])
        self.assertTrue(final["assignment"]["复查完成"])

    def test_whole_area_quota_retained(self):
        """调查负责人保留整区复查名额时，委托完成不占用名额。"""
        coverage_service.submit_receipt(
            self.a["id"], "北段", crew_name="甲区巡护班", patrol_id=4
        )
        coverage_service.set_segment_passability(self.a["id"], "南段", passability="可通行")
        coverage_service.submit_receipt(
            self.a["id"], "南段", crew_name="甲区巡护班", patrol_id=4
        )
        coverage_service.accept_segment(self.a["id"], "北段")
        coverage_service.accept_segment(self.a["id"], "南段")
        result = coverage_service.complete_assignment(self.a["id"])
        self.assertEqual(result["整区复查名额"], "保留")
        survey = store.find("habitat_survey", 4)
        self.assertFalse(survey.get("复查完成"))
        self.assertEqual(survey.get("复查名额"), "整区复查名额保留")


class TestConcurrentReceipt(CoverageBase):
    def test_parallel_receipts_write_off_once(self):
        """并发提交同一段覆盖回执，只产生一个核销号，实际巡护记录仍挂该核销号。"""
        assignment = self.assignment("HQ-A")
        coverage_service.claim(assignment["id"], crew_name="甲区巡护班")
        patrol_ids = (4, 4)
        results: list[dict] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(2, timeout=5)

        def worker(patrol_id: int) -> None:
            try:
                barrier.wait()
                results.append(
                    coverage_service.submit_receipt(
                        assignment["id"], "北段",
                        crew_name="甲区巡护班", patrol_id=patrol_id,
                    )
                )
            except Exception as error:  # noqa: BLE001
                errors.append(error)

        threads = [threading.Thread(target=worker, args=(pid,)) for pid in patrol_ids]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertFalse(errors)
        self.assertEqual(len(results), 2)
        self.assertEqual(len(coverage_service.write_offs), 1)
        numbers = {result["write_off"]["核销号"] for result in results}
        self.assertEqual(len(numbers), 1)
        duplicates = [result["duplicate"] for result in results]
        self.assertIn(True, duplicates)
        self.assertIn(False, duplicates)
        self.assertEqual(store.find("patrol_record", 4)["核销号"], numbers.pop())

    def test_duplicate_receipt_links_original_write_off(self):
        """重复回执不新建核销号，实际巡护记录仍挂原核销号。"""
        assignment = self.assignment("HQ-A")
        coverage_service.claim(assignment["id"], crew_name="甲区巡护班")
        first = coverage_service.submit_receipt(
            assignment["id"], "北段", crew_name="甲区巡护班", patrol_id=4
        )
        second = coverage_service.submit_receipt(
            assignment["id"], "北段", crew_name="甲区巡护班", patrol_id=4, receipt_code="GP-NIGHT"
        )
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["write_off"]["核销号"], second["write_off"]["核销号"])
        self.assertEqual(store.find("patrol_record", 4)["核销号"], first["write_off"]["核销号"])
        self.assertEqual(len(coverage_service.write_offs), 1)


class TestPatrolReview(CoverageBase):
    def test_review_writes_off_only_walked_segments(self):
        """审阅巡护记录只核销实际走到的北段，南段保持可派工。"""
        assignment = self.assignment("HQ-A")
        coverage_service.claim(assignment["id"], crew_name="甲区巡护班")
        result = coverage_service.review_patrol(4, assignment["id"], "北段")
        self.assertTrue(result["ok"])
        self.assertEqual(result["未覆盖区段"], ["南段"])
        patrol = store.find("patrol_record", 4)
        self.assertEqual(patrol["status"], "已审阅")
        self.assertEqual(patrol["核销号"], result["write_offs"][0]["核销号"])

    def test_review_blocks_neighbor_patrol(self):
        """邻区巡护记录不能用于甲区委托的审阅核销。"""
        assignment = self.assignment("HQ-A")
        coverage_service.claim(assignment["id"], crew_name="甲区巡护班")
        result = coverage_service.review_patrol(5, assignment["id"], "北段")
        self.assertFalse(result["ok"])
        self.assertIn("同名水源", " ".join(result["errors"]))

    def test_uncovered_segments_can_be_redispatched(self):
        """未覆盖区段继续派工成新委托，原委托不会把它标成已完成。"""
        assignment = self.assignment("HQ-A")
        coverage_service.claim(assignment["id"], crew_name="甲区巡护班")
        coverage_service.submit_receipt(
            assignment["id"], "北段", crew_name="甲区巡护班", patrol_id=4
        )
        coverage_service.accept_segment(assignment["id"], "北段")
        dispatch = coverage_service.dispatch_remaining(assignment["id"])
        self.assertEqual(dispatch["dispatched_segments"], ["南段"])
        self.assertEqual(dispatch["source_assignment"]["已转派区段"], ["南段"])
        self.assertFalse(dispatch["source_assignment"]["复查完成"])
        new_assignment = dispatch["assignment"]
        self.assertEqual(new_assignment["轮次"], 2)
        self.assertEqual([seg["名称"] for seg in new_assignment["区段"]], ["南段"])
        with self.assertRaises(CoverageError):
            coverage_service.submit_receipt(
                assignment["id"], "南段", crew_name="甲区巡护班", patrol_id=4
            )


class TestRedraw(CoverageBase):
    def test_redraw_keeps_existing_assignment_snapshot(self):
        """重新划区后，既有委托继续按派工当时区段核对。"""
        assignment = self.assignment("HQ-A")
        coverage_service.claim(assignment["id"], crew_name="甲区巡护班")
        result = coverage_service.redraw_survey(
            4,
            segments=[
                {"名称": "东段", "通行状态": "可通行"},
                {"名称": "西段", "通行状态": "封闭"},
            ],
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["existing_assignments"][0]["兼容"])
        verify = coverage_service.verify(assignment["id"])
        self.assertEqual([seg["名称"] for seg in verify["派工区段快照"]], ["北段", "南段"])
        self.assertIn("东段", verify["派工后新增区段"])

        with self.assertRaises(CoverageError):
            coverage_service.submit_receipt(
                assignment["id"], "东段", crew_name="甲区巡护班", patrol_id=4
            )
        self.assertEqual(
            coverage_service.get_assignment(assignment["id"])["已核销区段数"], 0
        )


class TestNightShiftTakeover(CoverageBase):
    def test_night_shift_can_receive_and_continue_round(self):
        """晚班凭回执接手，原轮次仍开放时可沿原轮次继续核销。"""
        assignment = self.assignment("HQ-A")
        coverage_service.claim(assignment["id"], crew_name="甲区巡护班")
        receipt = coverage_service.submit_receipt(
            assignment["id"], "北段", crew_name="甲区巡护班", patrol_id=4
        )["receive"]
        result = coverage_service.takeover_receipt(
            receipt["id"], crew_name="晚班巡护班", shift="晚班"
        )
        self.assertTrue(result["can_continue_round"])
        self.assertEqual(result["轮次"], 1)
        self.assertEqual(result["剩余待核销区段"], ["南段"])
        self.assertEqual(result["剩余可核销区段"], [])
        self.assertEqual(result["封闭待解封区段"], ["南段"])
        self.assertIn("沿原轮次", result["message"])

        # 接手后晚班可以沿原轮次核销（南段解封后）
        coverage_service.set_segment_passability(assignment["id"], "南段", passability="可通行")
        follow = coverage_service.submit_receipt(
            assignment["id"], "南段", crew_name="晚班巡护班", patrol_id=4
        )
        self.assertFalse(follow["duplicate"])
        self.assertEqual(follow["write_off"]["轮次"], 1)

    def test_takeover_denied_for_uncovered_area(self):
        """晚班班组巡护范围不含该调查区时不能接手。"""
        assignment = self.assignment("HQ-A")
        coverage_service.claim(assignment["id"], crew_name="甲区巡护班")
        receipt = coverage_service.submit_receipt(
            assignment["id"], "北段", crew_name="甲区巡护班", patrol_id=4
        )["receive"]
        with self.assertRaises(CoverageError) as ctx:
            coverage_service.takeover_receipt(
                receipt["id"], crew_name="乙区巡护班", shift="晚班"
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_other_shift_crew_must_take_over_before_write_off(self):
        """非认领班组直接回执会被拒绝，必须先凭回执接手。"""
        assignment = self.assignment("HQ-A")
        coverage_service.claim(assignment["id"], crew_name="甲区巡护班")
        with self.assertRaises(CoverageError) as ctx:
            coverage_service.submit_receipt(
                assignment["id"], "北段", crew_name="晚班巡护班", patrol_id=4
            )
        self.assertEqual(ctx.exception.status_code, 409)

    def test_closed_round_cannot_continue(self):
        """原轮次已关闭时，接手回执只能新开轮次。"""
        assignment = self.assignment("HQ-A")
        coverage_service.claim(assignment["id"], crew_name="甲区巡护班")
        receipt = coverage_service.submit_receipt(
            assignment["id"], "北段", crew_name="甲区巡护班", patrol_id=4
        )["receive"]
        coverage_service.accept_segment(assignment["id"], "北段")
        coverage_service.set_segment_passability(assignment["id"], "南段", passability="可通行")
        coverage_service.submit_receipt(
            assignment["id"], "南段", crew_name="甲区巡护班", patrol_id=4
        )
        coverage_service.accept_segment(assignment["id"], "南段")
        coverage_service.complete_assignment(assignment["id"])
        result = coverage_service.takeover_receipt(
            receipt["id"], crew_name="晚班巡护班", shift="晚班"
        )
        self.assertFalse(result["can_continue_round"])
        self.assertIn("已关闭", result["message"])

    def test_available_work_respects_shift_scope(self):
        """晚班待办只列出其巡护范围覆盖的调查区。"""
        work = coverage_service.available_work(shift="晚班", crew_name="晚班巡护班")
        codes = {item["调查区编号"] for item in work["items"]}
        self.assertTrue(codes.issubset({"HQ-A", "HQ-B"}))


class TestSameWaterTwoAreas(CoverageBase):
    def test_two_archives_same_water_independent(self):
        """两处同名水源各自申请认领，检查甲区核销范围和乙区原安排。"""
        a = self.assignment("HQ-A")
        b = self.assignment("HQ-B")
        coverage_service.claim(a["id"], crew_name="甲区巡护班")
        coverage_service.claim(b["id"], crew_name="乙区巡护班")

        with self.assertRaises(CoverageError):
            coverage_service.submit_receipt(
                a["id"], "南段", crew_name="甲区巡护班", patrol_id=4
            )
        north = coverage_service.submit_receipt(
            a["id"], "北段", crew_name="甲区巡护班", patrol_id=4
        )
        self.assertEqual(north["assignment"]["已核销区段数"], 1)
        self.assertEqual(north["未覆盖区段"], ["南段"])

        b_state = coverage_service.get_assignment(b["id"])
        self.assertEqual([seg["名称"] for seg in b_state["区段"]], ["北段", "南段"])
        self.assertEqual(
            coverage_service.get_assignment(a["id"])["派工区段快照"][1]["通行状态"], "封闭"
        )
        self.assertEqual(
            b_state["区段"][1]["通行状态"], "可通行"
        )
        self.assertEqual(b_state["已核销区段数"], 0)


class TestSurveyIntegration(CoverageBase):
    def test_apply_review_via_survey_action_is_idempotent(self):
        """调查档案申请复查会复用已有开放委托，不重复建单。"""
        from app.services.habitat_survey import HabitatSurveyService

        service = HabitatSurveyService()
        result = coverage_service.apply_for_review(4, reuse_open=True)
        self.assertTrue(result["reused"])
        entry, message = service.run_action(4, "申请复查")
        self.assertIsNotNone(entry)
        self.assertEqual(len(coverage_service.list_assignments(area_code="HQ-A")), 1)

    def test_new_survey_with_same_water_gets_own_area(self):
        """调查档案按调查区编号区分，同名水源不会自动合并。"""
        from app.services.habitat_survey import HabitatSurveyService

        service = HabitatSurveyService()
        entry, missing = service.create_entry({
            "调查区域": "青龙泉新增区",
            "植被类型": "混交林",
            "水源距离": "15m",
            "水源名称": "青龙泉",
        })
        self.assertFalse(missing)
        self.assertEqual(entry["调查区编号"], f"HQ-{int(entry['id']):03d}")  # 按档案号生成，未复用甲/乙
        self.assertEqual(entry["水源名称"], "青龙泉")


if __name__ == "__main__":
    unittest.main(verbosity=2)
