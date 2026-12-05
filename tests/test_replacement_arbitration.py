"""退市老品种接替裁定专项测试：多去向择优依据、禁推/跨区过滤、接替撤销后失效重算。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agri_seed_query.approval_catalog_ver import ApprovalCatalogService
from agri_seed_query.banned_seed_shield import BannedSeedShieldService, ShieldAction
from agri_seed_query.core import CatalogSQLiteStore
from agri_seed_query.crop_variety_equivalents import CropVarietyEquivalentsService

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"


class TestReplacementArbitration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_repl_")
        self.store = CatalogSQLiteStore(Path(self._tmp.name) / "repl.sqlite3")
        self.catalog_svc = ApprovalCatalogService(self.store)
        self.equiv_svc = CropVarietyEquivalentsService(self.catalog_svc)
        self.shield = BannedSeedShieldService(catalog_service=self.catalog_svc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _screen(self, snapshot, source_code: str, province: str, zone: str):
        successors = self.equiv_svc.enumerate_successors(source_code, snapshot)
        assessment = self.shield.screen_candidates(
            candidate_codes=[source_code],
            province=province,
            thermal_zone=zone,
            snapshot=snapshot,
            equiv_index=self.equiv_svc.get_index_for_snapshot(snapshot),
            successor_provider=lambda code, snap: self.equiv_svc.enumerate_successors(code, snap),
        )
        return successors, assessment

    def test_multiple_successors_arbitrated_with_explicit_basis(self) -> None:
        """多去向时按 跳数→审定级别→GDD 偏差→审定号 裁定，回执写清为何选它而非其他。"""
        snap, _ = self.catalog_svc.publish_and_activate_file(
            FIXTURE_DIR / "catalog_multi_successor.json"
        )
        successors, assessment = self._screen(
            snap, "旧审玉1999003", "河南", "HUANGHUAI_SUMMER"
        )
        # 四个接替去向全部被枚举
        self.assertEqual(
            {item.successor_code for item in successors},
            {"国审玉2000009", "国审玉20250088", "黑审玉2016012", "国审玉2010009"},
        )
        self.assertEqual(len(assessment.replacement_directives), 1)
        directive = assessment.replacement_directives[0]
        # 全部为 1 跳、国审优先于省审，国审三者 GDD 均落在黄淮海区间，最终按审定号字典序
        self.assertEqual(directive.directive_status, "RECOMMENDED")
        self.assertEqual(directive.recommended_code, "国审玉2000009")
        self.assertIn("国审玉2000009", directive.recommendation_basis)
        self.assertIn("未入选", directive.recommendation_basis)
        # 省审德美亚1号虽在考虑列表，但因级别次序靠后未入选（它本身也不在黄淮海适种区）
        considered = {item["approval_code"] for item in directive.considered_candidates}
        self.assertEqual(len(considered), 4)
        # 推荐列表只含合法品种，撤销源头与被拦截品种均不得进入
        self.assertNotIn("旧审玉1999003", assessment.allowed_codes)
        self.assertIn("国审玉2000009", assessment.allowed_codes)

    def test_cross_zone_and_non_crop_successors_never_recommended(self) -> None:
        """跨积温带不适宜的接替品种只能进落选清单并写明拦截理由，绝不出现在推荐中。"""
        snap, _ = self.catalog_svc.publish_and_activate_file(
            FIXTURE_DIR / "catalog_blocked_successors.json"
        )
        _, assessment = self._screen(
            snap, "旧审玉1999003", "河南", "HUANGHUAI_SUMMER"
        )
        directive = assessment.replacement_directives[0]
        # 琼香晚占是华南热带水稻，跨区到黄淮海必然 BLOCK_OUT_OF_ZONE
        rejected_map = {
            item["approval_code"]: item["reject_reason"]
            for item in directive.rejected_candidates
        }
        self.assertIn("琼审稻2019004", rejected_map)
        self.assertIn("BLOCK_OUT_OF_ZONE", rejected_map["琼审稻2019004"])
        # 合法的登海605 成为唯一推荐
        self.assertEqual(directive.recommended_code, "国审玉2010009")
        self.assertNotIn("琼审稻2019004", assessment.allowed_codes)
        self.assertEqual(
            assessment.all_verdicts[0].approval_code, "旧审玉1999003"
        )
        allowed_verdict_codes = {
            v.approval_code for v in assessment.all_verdicts if not v.is_blocked
        }
        self.assertNotIn("琼审稻2019004", allowed_verdict_codes)

    def test_no_eligible_successor_when_all_routes_blocked(self) -> None:
        """所有接替去向都撞上禁推/跨区时，裁定单明确 NO_ELIGIBLE_REPLACEMENT 且不编造推荐。"""
        snap, _ = self.catalog_svc.publish_and_activate_file(
            FIXTURE_DIR / "catalog_blocked_successors.json"
        )
        # 海南/华南热带场景：先玉1483 跨区被阻断，琼香晚占本地合法
        _, assessment_henan = self._screen(
            snap, "旧审玉1999003", "海南", "SOUTH_TROPICAL"
        )
        directive_hainan = assessment_henan.replacement_directives[0]
        # 海南下琼香晚占合法 -> 有推荐；反向验证全阻断则无推荐
        self.assertEqual(directive_hainan.recommended_code, "琼审稻2019004")

        # 构造全阻断：东北冷凉区，两个接替品种均不在 NORTHEAST_COLD 适宜区
        _, assessment_cold = self._screen(
            snap, "旧审玉1999003", "黑龙江", "NORTHEAST_COLD"
        )
        cold_directive = assessment_cold.replacement_directives[0]
        self.assertIsNone(cold_directive.recommended_code)
        self.assertEqual(cold_directive.directive_status, "NO_ELIGIBLE_REPLACEMENT")
        self.assertEqual(assessment_cold.allowed_codes, ())
        self.assertGreaterEqual(len(cold_directive.rejected_candidates), 2)

    def test_revoked_successor_chain_traverses_to_new_terminal(self) -> None:
        """接替品种自身被撤销时，沿替代链继续向下游追踪到新有效品种。"""
        snap, _ = self.catalog_svc.publish_and_activate_file(
            FIXTURE_DIR / "catalog_successor_revoked.json"
        )
        successors, assessment = self._screen(
            snap, "旧审玉1999003", "河南", "HUANGHUAI_SUMMER"
        )
        # 农大108 -> 先玉1483(撤销) -> 先玉1888(有效)，枚举器跳过中间撤销节点
        terminal_codes = {item.successor_code for item in successors}
        self.assertNotIn("国审玉20250088", terminal_codes)
        self.assertIn("国审玉20260777", terminal_codes)
        chain = successors[0].lineage_chain
        self.assertEqual(
            list(chain), ["旧审玉1999003", "国审玉20250088", "国审玉20260777"]
        )
        directive = assessment.replacement_directives[0]
        self.assertEqual(directive.recommended_code, "国审玉20260777")
        self.assertEqual(directive.recommended_name, "先玉1888")
        # 被撤销的中间接替品种绝不能进入推荐
        self.assertNotIn("国审玉20250088", assessment.allowed_codes)

    def test_diamond_chain_keeps_shortest_path_and_dedupes_successor(self) -> None:
        """同一接替品种经直达与中转两条链路可达时，只保留最短链且不重复计为两个去向。"""
        snap, _ = self.catalog_svc.publish_and_activate_file(
            FIXTURE_DIR / "catalog_diamond_successor.json"
        )
        successors = self.equiv_svc.enumerate_successors("旧审玉1999003", snap)
        # 郑单958 既可 1 跳直达，也可经退市中转甲 2 跳抵达，去重后只出现一次且取 1 跳链
        zhengdan = [s for s in successors if s.successor_code == "国审玉2000009"]
        self.assertEqual(len(zhengdan), 1)
        self.assertEqual(zhengdan[0].hop_count, 1)
        self.assertEqual(list(zhengdan[0].lineage_chain), ["旧审玉1999003", "国审玉2000009"])
        # 中转甲自身已撤销，不得作为接替去向输出
        self.assertNotIn("旧审玉2018007", {s.successor_code for s in successors})
        # 三个有效终端：郑单958、先玉1483、登海605
        self.assertEqual(
            {s.successor_code for s in successors},
            {"国审玉2000009", "国审玉20250088", "国审玉2010009"},
        )

    def test_blocked_verdict_keeps_highest_priority_action(self) -> None:
        """源头退市品种的阻断动作仍由显式优先级矩阵裁决，不被替代推荐弱化。"""
        snap, _ = self.catalog_svc.publish_and_activate_file(
            FIXTURE_DIR / "catalog_multi_successor.json"
        )
        _, assessment = self._screen(
            snap, "旧审玉1999003", "河南", "HUANGHUAI_SUMMER"
        )
        source_verdict = next(
            v for v in assessment.blocked_verdicts if v.approval_code == "旧审玉1999003"
        )
        self.assertEqual(source_verdict.action, ShieldAction.BLOCK_REVOKED)
        self.assertEqual(source_verdict.winning_priority, 100)


if __name__ == "__main__":
    unittest.main()
