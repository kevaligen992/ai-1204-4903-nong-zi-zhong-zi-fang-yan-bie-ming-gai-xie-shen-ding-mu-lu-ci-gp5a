"""M7 审定品种改写与跨区禁推阻断凭证台账服务门面。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from agri_seed_query.agronomy_query_expander.contracts import QueryExpansionPlan
from agri_seed_query.approval_catalog_ver.contracts import CatalogEditionSnapshot
from agri_seed_query.banned_seed_shield.contracts import ShieldAssessment
from agri_seed_query.climate_zone_router.contracts import ClimateRoutingDecision
from agri_seed_query.core import CatalogSQLiteStore
from agri_seed_query.crop_variety_equivalents.contracts import AliasResolutionResult
from agri_seed_query.dialect_token_mapper.contracts import NormalizedQueryView

from .contracts import (
    ReceiptLedgerStats,
    ReceiptQueryFilter,
    ReceiptVerdictStatus,
    SeedRewriteReceipt,
)
from .ledger_store import (
    ReceiptLedgerStore,
    make_idempotency_key,
    make_receipt_id,
)


class ReceiptIssueResult:
    """凭证签发结果，携带重放与失效链信息供 API/CLI 回执展示。"""

    def __init__(
        self,
        receipt: SeedRewriteReceipt,
        replayed: bool,
        replay_count: int,
        superseded_receipt_ids: Sequence[str],
    ) -> None:
        self.receipt = receipt
        self.replayed = replayed
        self.replay_count = replay_count
        self.superseded_receipt_ids = tuple(superseded_receipt_ids)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt": self.receipt.to_dict(),
            "replayed": self.replayed,
            "replay_count": self.replay_count,
            "superseded_receipt_ids": list(self.superseded_receipt_ids),
        }


class SeedRewriteReceiptService:
    """将全链路改写方案与禁推阻断结果合成凭证，落盘 SQLite WAL 并支持原子导出。"""

    def __init__(self, store: CatalogSQLiteStore) -> None:
        self._store = store
        self._ledger = ReceiptLedgerStore(store)

    def issue_and_record_receipt(
        self,
        query_id: str,
        query_view: NormalizedQueryView,
        snapshot: CatalogEditionSnapshot,
        resolutions: Sequence[AliasResolutionResult],
        routing: ClimateRoutingDecision,
        shield: ShieldAssessment,
        expansion: QueryExpansionPlan,
        span_evidence: Sequence[dict[str, Any]] = (),
    ) -> ReceiptIssueResult:
        """根据各模块契约结果确定最终处置状态，按幂等键持久化台账凭证。"""
        has_cycle = any(item.cycle_detected for item in resolutions)
        tags: list[str] = [f"edition:{snapshot.edition_id}", f"zone:{routing.resolved_zone_id}"]
        directives = tuple(shield.replacement_directives)
        has_recommended_successor = any(
            directive.recommended_code is not None for directive in directives
        )

        if has_cycle and not shield.allowed_codes:
            status = ReceiptVerdictStatus.QUARANTINED_CYCLE
            blocking_notice = "亲本或别名替代链存在有向环，已隔离环状品种并拒绝自动改写。"
            tags.append("cycle_quarantined")
        elif shield.blocked_verdicts and not shield.allowed_codes:
            status = ReceiptVerdictStatus.BLOCKED_REGULATORY
            reasons = "；".join(v.reason for v in shield.blocked_verdicts[:2])
            blocking_notice = f"跨区禁推阻断单生效：{reasons}"
            tags.append("regulatory_blocked")
        elif routing.is_ood and not expansion.candidates:
            status = ReceiptVerdictStatus.REJECTED_OOD
            blocking_notice = "；".join(routing.rejection_reasons) or "触发 OOD 置信拒识，不输出品种改写。"
            tags.append(routing.status.value.lower())
        elif not expansion.candidates:
            status = ReceiptVerdictStatus.EMPTY_SAFE_FALLBACK
            blocking_notice = shield.advisory_message or "未命中可用审定品种，已安全降级为空结果。"
            tags.append("empty_hit")
        else:
            status = ReceiptVerdictStatus.REWRITTEN_APPROVED
            if has_recommended_successor:
                blocking_notice = self._compose_rewrite_with_block_notice(shield)
                tags.append("approved_with_replacement")
            else:
                blocking_notice = shield.advisory_message
                tags.append("approved_rewrite")

        if shield.warning_verdicts:
            tags.append("trial_warning")

        # 先判定本次是否触发目录切换后的旧推荐失效重算
        prior_receipts = self._ledger.find_prior_receipts_for_request(
            query_id=query_id,
            raw_query=query_view.raw_query,
            province=routing.province,
            thermal_zone=routing.resolved_zone_id,
            exclude_edition_id=snapshot.edition_id,
        )
        superseded_ids: list[str] = []
        supersession_note = ""
        if prior_receipts:
            superseded_ids = [item.receipt_id for item in prior_receipts]
            supersession_note = (
                f"审定目录已切换至 {snapshot.edition_id}，"
                "旧版推荐凭证按新目录失效并以本凭证重算结果为准。"
            )
            self._ledger.mark_superseded(
                receipt_ids=superseded_ids,
                supersession_note=supersession_note,
                new_receipt_id="",  # 新凭证 ID 生成后再回填
            )
            tags.append("catalog_recomputed")

        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        idempotency_key = make_idempotency_key(
            query_id=query_id,
            raw_query=query_view.raw_query,
            edition_fingerprint=snapshot.config_fingerprint,
            province=routing.province,
            thermal_zone=routing.resolved_zone_id,
        )
        receipt_id = make_receipt_id(idempotency_key)

        if superseded_ids:
            # 回填新凭证编号到失效链
            self._ledger.mark_superseded(
                receipt_ids=superseded_ids,
                supersession_note=supersession_note,
                new_receipt_id=receipt_id,
            )

        receipt = SeedRewriteReceipt(
            receipt_id=receipt_id,
            query_id=query_id,
            raw_query=query_view.raw_query,
            cleaned_query=query_view.cleaned_query,
            province=routing.province,
            thermal_zone=routing.resolved_zone_id,
            edition_id=snapshot.edition_id,
            edition_fingerprint=snapshot.config_fingerprint,
            verdict_status=status,
            span_evidence=tuple(span_evidence),
            alias_resolutions=tuple(r.to_dict() for r in resolutions),
            routing_summary=routing.to_dict(),
            shield_summary=shield.to_dict(),
            expansions=tuple(c.to_dict() for c in expansion.candidates),
            blocking_notice=blocking_notice,
            created_at=created_at,
            audit_tags=tuple(tags),
            idempotency_key=idempotency_key,
            superseded_receipt_ids=tuple(superseded_ids),
            supersession_note=supersession_note,
            replacement_directives=tuple(d.to_dict() for d in directives),
        )
        save_result = self._ledger.save_receipt(receipt)
        return ReceiptIssueResult(
            receipt=save_result.receipt,
            replayed=save_result.replayed,
            replay_count=save_result.replay_count,
            superseded_receipt_ids=superseded_ids,
        )

    @staticmethod
    def _compose_rewrite_with_block_notice(shield: ShieldAssessment) -> str:
        """同一回执同时写明拦截理由与推荐结果，满足“阻断与推荐并存可审计”。"""
        block_fragments = [
            f"{verdict.canonical_name} 被 {verdict.action.value} 拦截（{verdict.reason}）"
            for verdict in shield.blocked_verdicts
        ]
        recommend_fragments = [
            f"接替推荐 {directive.recommended_name}（{directive.recommended_code}），依据：{directive.recommendation_basis}"
            for directive in shield.replacement_directives
            if directive.recommended_code is not None
        ]
        return "；".join(block_fragments + recommend_fragments)

    def get_receipt(self, receipt_id: str) -> SeedRewriteReceipt | None:
        return self._ledger.get_receipt(receipt_id)

    def list_receipts(
        self,
        edition_id: str | None = None,
        province: str | None = None,
        verdict_status: str | None = None,
        limit: int = 20,
    ) -> list[SeedRewriteReceipt]:
        flt = ReceiptQueryFilter(
            edition_id=edition_id,
            province=province,
            verdict_status=verdict_status,
            limit=limit,
        )
        return self._ledger.query_receipts(flt)

    def ledger_stats(self) -> ReceiptLedgerStats:
        return self._ledger.compute_stats()

    def export_audit_json(
        self,
        target_path: str | Path,
        edition_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        flt = ReceiptQueryFilter(edition_id=edition_id, limit=limit)
        return self._ledger.export_audit_snapshot(target_path, flt)
