"""M7 改写方案与跨区禁推阻断凭证台账单元测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agri_seed_query.agronomy_query_expander import AgronomyQueryExpanderService
from agri_seed_query.approval_catalog_ver import ApprovalCatalogService
from agri_seed_query.banned_seed_shield import BannedSeedShieldService
from agri_seed_query.climate_zone_router import ClimateZoneRouterService
from agri_seed_query.core import CatalogSQLiteStore
from agri_seed_query.crop_variety_equivalents import CropVarietyEquivalentsService
from agri_seed_query.dialect_token_mapper import DialectTokenMapperService
from agri_seed_query.seed_rewrite_receipt import (
    ReceiptVerdictStatus,
    SeedRewriteReceiptService,
)

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestSeedRewriteReceipt(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m7_")
        self.db_path = Path(self._tmp.name) / "m7.sqlite3"
        self.store = CatalogSQLiteStore(self.db_path)
        self.catalog_svc = ApprovalCatalogService(self.store)
        self.v1_snap, _ = self.catalog_svc.publish_and_activate_file(
            SAMPLE_DIR / "approval_catalog_v1.json"
        )
        self.v2_snap = self.catalog_svc.publish_from_file(
            SAMPLE_DIR / "approval_catalog_v2.json"
        )
        self.mapper = DialectTokenMapperService()
        self.equiv_svc = CropVarietyEquivalentsService(self.catalog_svc)
        self.router = ClimateZoneRouterService()
        self.shield = BannedSeedShieldService(catalog_service=self.catalog_svc)
        self.expander = AgronomyQueryExpanderService()
        self.receipt_svc = SeedRewriteReceiptService(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_and_record(
        self,
        query_id: str,
        raw_query: str,
        province: str,
        zone: str,
        snapshot,
    ):
        view = self.mapper.parse_query(raw_query)
        mentions = list(view.variety_mentions) or [t.normalized_text for t in view.tokens]
        equiv_index, resolutions = self.equiv_svc.resolve_mentions(mentions, snapshot=snapshot)
        codes = [r.approval_code for r in resolutions if r.matched and r.approval_code]
        routing = self.router.route_and_calibrate(view, snapshot, province, zone, codes)
        shield_res = self.shield.screen_candidates(
            codes,
            province,
            routing.resolved_zone_id,
            snapshot,
            resolutions,
            equiv_index=equiv_index,
            successor_provider=lambda source_code, snap: self.equiv_svc.enumerate_successors(
                source_code, snap
            ),
        )
        expansion = self.expander.expand_query(view, snapshot, routing, shield_res)
        return self.receipt_svc.issue_and_record_receipt(
            query_id=query_id,
            query_view=view,
            snapshot=snapshot,
            resolutions=resolutions,
            routing=routing,
            shield=shield_res,
            expansion=expansion,
            span_evidence=self.mapper.extract_span_evidence(view),
        ).receipt

    def test_record_and_reload_approved_receipt_from_sqlite_wal(self) -> None:
        """测试正常改写凭证落盘 SQLite WAL，重连数据库后字段无损回读。"""
        rcpt = self._run_and_record("Q-R1", "先育三三五耐密", "吉林", "NORTHEAST_COLD", self.v1_snap)
        self.assertEqual(rcpt.verdict_status, ReceiptVerdictStatus.REWRITTEN_APPROVED)
        self.assertGreaterEqual(len(rcpt.expansions), 1)

        reloaded_svc = SeedRewriteReceiptService(CatalogSQLiteStore(self.db_path))
        fetched = reloaded_svc.get_receipt(rcpt.receipt_id)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched.edition_fingerprint, self.v1_snap.config_fingerprint)
        self.assertEqual(fetched.raw_query, "先育三三五耐密")

    def test_regulatory_block_receipt_classification(self) -> None:
        """退市撤销品种命中替代链时，回执同时写明拦截理由与合法接替推荐，不把撤销品种写进推荐。"""
        rcpt = self._run_and_record("Q-R2", "老农大108", "河南", "HUANGHUAI_SUMMER", self.v1_snap)
        # v1 替代链指向郑单958（河南/黄淮海合法），因此给出带接替的改写而非空阻断
        self.assertEqual(rcpt.verdict_status, ReceiptVerdictStatus.REWRITTEN_APPROVED)
        self.assertIn("BLOCK_REVOKED", rcpt.blocking_notice)
        self.assertIn("郑单958", rcpt.blocking_notice)
        recommended_codes = {item["approval_code"] for item in rcpt.expansions}
        self.assertNotIn("旧审玉1999003", recommended_codes)
        self.assertIn("国审玉2000009", recommended_codes)
        directives = rcpt.replacement_directives
        self.assertEqual(len(directives), 1)
        self.assertEqual(directives[0]["source_code"], "旧审玉1999003")
        self.assertEqual(directives[0]["recommended_code"], "国审玉2000009")
        self.assertEqual(directives[0]["directive_status"], "RECOMMENDED")

    def test_idempotent_retry_keeps_single_ledger_row(self) -> None:
        """同一请求重试共享确定性幂等键，仅累加 replay_count，台账不产生第二行。"""
        first = self._run_and_record("Q-IDEM-1", "先育三三五耐密", "吉林", "NORTHEAST_COLD", self.v1_snap)
        second = self._run_and_record("Q-IDEM-1", "先育三三五耐密", "吉林", "NORTHEAST_COLD", self.v1_snap)
        third = self._run_and_record("Q-IDEM-1", "先育三三五耐密", "吉林", "NORTHEAST_COLD", self.v1_snap)
        self.assertEqual(first.receipt_id, second.receipt_id)
        self.assertEqual(second.receipt_id, third.receipt_id)
        self.assertTrue(first.idempotency_key.startswith("IDEM-"))
        # 直接查台账确认物理行只有一条，重放计数为 2
        reloaded = self.receipt_svc.get_receipt(first.receipt_id)
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.replay_count, 2)
        stats = self.receipt_svc.ledger_stats()
        idem_rows = [
            r for r in self.receipt_svc.list_receipts(limit=200) if r.query_id == "Q-IDEM-1"
        ]
        self.assertEqual(len(idem_rows), 1)
        del stats

    def test_catalog_switch_invalidates_prior_receipt_and_recomputes(self) -> None:
        """接替品种在新目录被撤销/禁推时，旧凭证失效并按新目录重算，失效链可回溯。"""
        # v1 下老农大108 的接替推荐为郑单958
        v1_rcpt = self._run_and_record(
            "Q-LIFE-1", "老农大108", "河南", "HUANGHUAI_SUMMER", self.v1_snap
        )
        self.assertEqual(v1_rcpt.replacement_directives[0]["recommended_code"], "国审玉2000009")

        # 激活 v2：替代链改指先玉1483，重算产生新凭证并标记旧凭证失效
        self.catalog_svc.activate("NAT-2026-Q1", canary_ratio=1.0)
        v2_rcpt = self._run_and_record(
            "Q-LIFE-1", "老农大108", "河南", "HUANGHUAI_SUMMER", self.v2_snap
        )
        self.assertNotEqual(v1_rcpt.receipt_id, v2_rcpt.receipt_id)
        self.assertEqual(v2_rcpt.replacement_directives[0]["recommended_code"], "国审玉20250088")
        self.assertIn(v1_rcpt.receipt_id, v2_rcpt.superseded_receipt_ids)
        self.assertIn("catalog_recomputed", v2_rcpt.audit_tags)

        stale = self.receipt_svc.get_receipt(v1_rcpt.receipt_id)
        self.assertIsNotNone(stale)
        self.assertIn("superseded_by_new_catalog", stale.audit_tags)
        self.assertIn(v2_rcpt.receipt_id, stale.superseded_receipt_ids)
        self.assertTrue(stale.supersession_note)

    def test_same_edition_replay_preserves_supersession_chain(self) -> None:
        """跨目录重算后，在新版目录下同请求重试不得覆盖已登记的失效链与失效备注。"""
        v1_rcpt = self._run_and_record(
            "Q-LIFE-2", "老农大108", "河南", "HUANGHUAI_SUMMER", self.v1_snap
        )
        q3_snap, _ = self.catalog_svc.publish_and_activate_file(
            Path(__file__).parent / "fixtures" / "catalog_successor_revoked.json"
        )
        recomputed = self._run_and_record(
            "Q-LIFE-2", "老农大108", "河南", "HUANGHUAI_SUMMER", q3_snap
        )
        self.assertEqual(
            recomputed.replacement_directives[0]["recommended_code"], "国审玉20260777"
        )
        self.assertIn(v1_rcpt.receipt_id, recomputed.superseded_receipt_ids)

        # 同版重试：replayed 但失效链、备注、审计标签必须保留
        replayed = self._run_and_record(
            "Q-LIFE-2", "老农大108", "河南", "HUANGHUAI_SUMMER", q3_snap
        )
        self.assertEqual(replayed.receipt_id, recomputed.receipt_id)
        self.assertEqual(replayed.replay_count, 1)
        self.assertIn(v1_rcpt.receipt_id, replayed.superseded_receipt_ids)
        self.assertTrue(replayed.supersession_note)
        self.assertIn("catalog_recomputed", replayed.audit_tags)

        persisted = self.receipt_svc.get_receipt(recomputed.receipt_id)
        self.assertIn(v1_rcpt.receipt_id, persisted.superseded_receipt_ids)
        self.assertTrue(persisted.supersession_note)
        # 物理行仍是两条（v1 旧凭证 + 新凭证），重试不建行
        life_rows = [
            r for r in self.receipt_svc.list_receipts(limit=200) if r.query_id == "Q-LIFE-2"
        ]
        self.assertEqual(len(life_rows), 2)

    def test_ood_and_cycle_verdict_classification(self) -> None:
        """测试 OOD 拒识与替代链有向环分别归类为 REJECTED_OOD 和 QUARANTINED_CYCLE。"""
        ood_rcpt = self._run_and_record("Q-R3", "太空霸王龙九号", "山东", "HUANGHUAI_SUMMER", self.v1_snap)
        self.assertEqual(ood_rcpt.verdict_status, ReceiptVerdictStatus.REJECTED_OOD)

        cyc_rcpt = self._run_and_record("Q-R4", "环测玉A", "吉林", "NORTHEAST_COLD", self.v2_snap)
        self.assertEqual(cyc_rcpt.verdict_status, ReceiptVerdictStatus.QUARANTINED_CYCLE)
        self.assertIn("cycle_quarantined", cyc_rcpt.audit_tags)

    def test_filtered_queries_by_edition_province_and_status(self) -> None:
        """测试按审定版本、省份和状态组合过滤检索台账凭证。"""
        self._run_and_record("Q-F1", "先玉335 耐密", "吉林", "NORTHEAST_COLD", self.v1_snap)
        self._run_and_record("Q-F2", "大棒335 耐密", "河南", "HUANGHUAI_SUMMER", self.v2_snap)

        by_v2 = self.receipt_svc.list_receipts(edition_id="NAT-2026-Q1")
        self.assertEqual(len(by_v2), 1)
        self.assertEqual(by_v2[0].verdict_status, ReceiptVerdictStatus.BLOCKED_REGULATORY)

        by_jilin = self.receipt_svc.list_receipts(province="吉林", verdict_status="REWRITTEN_APPROVED")
        self.assertEqual(len(by_jilin), 1)

    def test_ledger_stats_aggregation(self) -> None:
        """测试台账聚合统计（总数、按状态、按版本、阻断项与扩展项计数）。"""
        self._run_and_record("Q-S1", "郑丹九五八抗倒", "河南", "HUANGHUAI_SUMMER", self.v1_snap)
        # v2 河南先玉335 命中省级禁推且无替代链，维持纯阻断状态
        self._run_and_record("Q-S2", "大棒335 耐密", "河南", "HUANGHUAI_SUMMER", self.v2_snap)
        stats = self.receipt_svc.ledger_stats()
        self.assertEqual(stats.total_receipts, 2)
        self.assertEqual(stats.by_status.get("REWRITTEN_APPROVED"), 1)
        self.assertEqual(stats.by_status.get("BLOCKED_REGULATORY"), 1)
        self.assertGreaterEqual(stats.total_blocked_items, 1)
        self.assertGreaterEqual(stats.total_expansions, 1)

    def test_atomic_json_audit_snapshot_export(self) -> None:
        """测试原子 JSON 审计台账导出生成合法 JSON 且无残留临时文件。"""
        self._run_and_record("Q-E1", "小德美亚极早熟", "黑龙江", "NORTHEAST_COLD", self.v1_snap)
        export_path = Path(self._tmp.name) / "audit" / "receipts_snapshot.json"
        meta = self.receipt_svc.export_audit_json(export_path)
        self.assertEqual(meta["exported_count"], 1)
        self.assertTrue(export_path.is_file())

        loaded = json.loads(export_path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["stats"]["total_receipts"], 1)
        self.assertEqual(len(loaded["receipts"]), 1)
        leftover_tmps = list(export_path.parent.glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])


if __name__ == "__main__":
    unittest.main()
