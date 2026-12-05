"""M5 跨区禁推品种阻断、空命中安全评测与退市接替裁定服务门面。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Sequence

from agri_seed_query.approval_catalog_ver.contracts import CatalogEditionSnapshot
from agri_seed_query.approval_catalog_ver.service import ApprovalCatalogService
from agri_seed_query.core import load_policy_config
from agri_seed_query.crop_variety_equivalents.contracts import (
    AliasResolutionResult,
    CanonicalCatalogIndex,
    ReplacementSuccessor,
)

from .contracts import (
    BanRuleRecord,
    EmptySafeEvalMetrics,
    ReplacementDirective,
    ShieldAction,
    ShieldAssessment,
    VarietyShieldVerdict,
)
from .withdrawal_guard import (
    WithdrawalGuardEngine,
    evaluate_empty_safe_metrics,
    parse_ban_rules,
)

DEFAULT_SCHEDULE_REL = Path("sample_data/regional_ban_schedule.json")

# 多去向择优的审定级别权重：国家级审定优先于省级审定
_APPROVAL_LEVEL_RANK = {"NATIONAL": 0, "PROVINCIAL": 1}


class BannedSeedShieldService:
    """结合当前生效审定目录与区域禁推清单，执行跨区阻断仲裁、接替裁定与空命中安全评测。"""

    def __init__(
        self,
        catalog_service: ApprovalCatalogService | None = None,
        schedule_path: str | Path | None = None,
        rules: Sequence[BanRuleRecord] | None = None,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self._catalog_service = catalog_service
        resolved_policy = policy if policy is not None else load_policy_config()
        self._policy = resolved_policy
        priority_weights = resolved_policy.get("shield_priority")

        if rules is not None:
            loaded_rules = tuple(rules)
        else:
            path = self._resolve_schedule_path(schedule_path)
            payload = json.loads(path.read_text(encoding="utf-8"))
            loaded_rules = parse_ban_rules(payload)

        self._rules = loaded_rules
        self._engine = WithdrawalGuardEngine(
            rules=loaded_rules,
            priority_weights=priority_weights,
        )

    @staticmethod
    def _resolve_schedule_path(schedule_path: str | Path | None) -> Path:
        if schedule_path is not None:
            candidate = Path(schedule_path)
        else:
            env_val = os.environ.get("AGRI_SEED_BAN_SCHEDULE")
            if env_val:
                candidate = Path(env_val)
            else:
                candidate = Path(__file__).resolve().parents[3] / DEFAULT_SCHEDULE_REL
        if not candidate.is_file():
            raise FileNotFoundError(f"区域禁推清单文件不存在：{candidate}")
        return candidate

    @property
    def rules(self) -> tuple[BanRuleRecord, ...]:
        return self._rules

    def screen_candidates(
        self,
        candidate_codes: Sequence[str],
        province: str,
        thermal_zone: str,
        snapshot: CatalogEditionSnapshot | None = None,
        resolutions: Sequence[AliasResolutionResult] = (),
        relevant_codes: Sequence[str] | None = None,
        routing_key: str | None = None,
        equiv_index: CanonicalCatalogIndex | None = None,
        successor_provider: Any | None = None,
    ) -> ShieldAssessment:
        """按当前生效审定目录与区域禁推优先级，输出阻断单、允许列表与接替裁定。"""
        active_snapshot = snapshot
        if active_snapshot is None:
            if self._catalog_service is None:
                raise ValueError("未提供 snapshot 且未绑定 ApprovalCatalogService")
            active_snapshot = self._catalog_service.get_active_edition(routing_key=routing_key)

        base_assessment = self._engine.assess_candidates(
            snapshot=active_snapshot,
            candidate_codes=candidate_codes,
            province=province,
            thermal_zone=thermal_zone,
            resolutions=resolutions,
            relevant_codes=relevant_codes,
        )

        directives = self._build_replacement_directives(
            assessment=base_assessment,
            snapshot=active_snapshot,
            province=province,
            thermal_zone=thermal_zone,
            equiv_index=equiv_index,
            successor_provider=successor_provider,
        )

        # 仅把通过屏蔽器的接替品种并入允许列表；禁推/跨区/撤销品种永不进入推荐
        allowed = list(base_assessment.allowed_codes)
        all_verdicts = list(base_assessment.all_verdicts)
        blocked = list(base_assessment.blocked_verdicts)
        warnings = list(base_assessment.warning_verdicts)
        existing_codes = {v.approval_code for v in all_verdicts}

        for directive in directives:
            if directive.recommended_code is None:
                continue
            rec_code = directive.recommended_code
            if rec_code in existing_codes or rec_code in allowed:
                continue
            rec_verdict = self._engine.evaluate_variety(
                variety=active_snapshot.variety_by_code()[rec_code],
                edition_id=active_snapshot.edition_id,
                province=province,
                thermal_zone=thermal_zone,
            )
            if rec_verdict.is_blocked:
                # 双保险：接替品种若在此刻命中阻断，绝不允许进入推荐
                continue
            all_verdicts.append(rec_verdict)
            existing_codes.add(rec_code)
            allowed.append(rec_code)
            if rec_verdict.action == ShieldAction.WARN_TRIAL_ONLY:
                warnings.append(rec_verdict)

        metrics = evaluate_empty_safe_metrics(
            recommended_codes=allowed,
            relevant_codes=list(relevant_codes) if relevant_codes is not None else allowed,
            total_candidates=len(all_verdicts),
            blocked_count=len(blocked),
        )
        advisory = self._compose_advisory(metrics, warnings, directives)

        return ShieldAssessment(
            edition_id=active_snapshot.edition_id,
            province=province,
            thermal_zone=thermal_zone,
            allowed_codes=tuple(allowed),
            blocked_verdicts=tuple(blocked),
            warning_verdicts=tuple(warnings),
            all_verdicts=tuple(all_verdicts),
            eval_metrics=metrics,
            advisory_message=advisory,
            replacement_directives=tuple(directives),
        )

    def _build_replacement_directives(
        self,
        assessment: ShieldAssessment,
        snapshot: CatalogEditionSnapshot,
        province: str,
        thermal_zone: str,
        equiv_index: CanonicalCatalogIndex | None,
        successor_provider: Any,
    ) -> list[ReplacementDirective]:
        """对每个被阻断的退市/禁推品种裁定接替去向，并写清推荐与拦截依据。"""
        directives: list[ReplacementDirective] = []
        variety_map = snapshot.variety_by_code()

        for blocked_verdict in assessment.blocked_verdicts:
            source_code = blocked_verdict.approval_code
            successors = self._enumerate_successors(
                source_code=source_code,
                snapshot=snapshot,
                equiv_index=equiv_index,
                successor_provider=successor_provider,
            )

            considered: list[dict[str, Any]] = []
            rejected: list[dict[str, Any]] = []
            eligible: list[tuple[ReplacementSuccessor, VarietyShieldVerdict]] = []

            for successor in successors:
                rec_variety = variety_map.get(successor.successor_code)
                if rec_variety is None:
                    rejected.append(
                        {
                            "approval_code": successor.successor_code,
                            "canonical_name": successor.successor_name,
                            "lineage_chain": list(successor.lineage_chain),
                            "reject_reason": "接替品种不在当前生效审定目录中，无法核验适种资质",
                        }
                    )
                    continue

                verdict = self._engine.evaluate_variety(
                    variety=rec_variety,
                    edition_id=snapshot.edition_id,
                    province=province,
                    thermal_zone=thermal_zone,
                )
                considered_item = {
                    "approval_code": successor.successor_code,
                    "canonical_name": successor.successor_name,
                    "hop_count": successor.hop_count,
                    "lineage_chain": list(successor.lineage_chain),
                    "shield_action": verdict.action.value,
                    "winning_rule_id": verdict.winning_rule_id,
                }
                considered.append(considered_item)

                if verdict.is_blocked:
                    rejected.append(
                        {
                            **considered_item,
                            "reject_reason": (
                                f"{verdict.action.value}：{verdict.reason}"
                            ),
                        }
                    )
                    continue
                eligible.append((successor, verdict))

            if not eligible:
                directives.append(
                    ReplacementDirective(
                        source_code=source_code,
                        source_name=blocked_verdict.canonical_name,
                        source_block_action=blocked_verdict.action.value,
                        source_block_reason=blocked_verdict.reason,
                        recommended_code=None,
                        recommended_name=None,
                        recommendation_basis=(
                            f"替代链全部 {len(successors)} 个接替去向均未通过本省/本积温带合规校验，"
                            "不予推荐，请联系县级农技推广站人工核选。"
                        ),
                        considered_candidates=tuple(considered),
                        rejected_candidates=tuple(rejected),
                        directive_status="NO_ELIGIBLE_REPLACEMENT",
                    )
                )
                continue

            winner_successor, winner_verdict = self._arbitrate_successors(
                eligible=eligible,
                snapshot=snapshot,
                thermal_zone=thermal_zone,
            )
            winner_variety = variety_map[winner_successor.successor_code]
            runner_up_names = [
                item.successor_name
                for item, _ in eligible
                if item.successor_code != winner_successor.successor_code
            ]
            basis = self._format_winner_basis(
                winner_successor=winner_successor,
                winner_verdict=winner_verdict,
                winner_variety=winner_variety,
                province=province,
                thermal_zone=thermal_zone,
                runner_up_names=runner_up_names,
            )
            directives.append(
                ReplacementDirective(
                    source_code=source_code,
                    source_name=blocked_verdict.canonical_name,
                    source_block_action=blocked_verdict.action.value,
                    source_block_reason=blocked_verdict.reason,
                    recommended_code=winner_successor.successor_code,
                    recommended_name=winner_successor.successor_name,
                    recommendation_basis=basis,
                    winning_lineage_chain=winner_successor.lineage_chain,
                    considered_candidates=tuple(considered),
                    rejected_candidates=tuple(rejected),
                    directive_status="RECOMMENDED",
                )
            )
        return directives

    def _enumerate_successors(
        self,
        source_code: str,
        snapshot: CatalogEditionSnapshot,
        equiv_index: CanonicalCatalogIndex | None,
        successor_provider: Any,
    ) -> tuple[ReplacementSuccessor, ...]:
        """枚举接替去向：优先使用 API 层注入的 M2 回调；无回调时不臆造替代关系。"""
        if successor_provider is not None:
            return tuple(successor_provider(source_code, snapshot))
        return ()

    def _arbitrate_successors(
        self,
        eligible: list[tuple[ReplacementSuccessor, VarietyShieldVerdict]],
        snapshot: CatalogEditionSnapshot,
        thermal_zone: str,
    ) -> tuple[ReplacementSuccessor, VarietyShieldVerdict]:
        """多去向择优：替代链跳数 -> 审定级别 -> 积温 GDD 偏差 -> 审定号字典序，全部可复现。"""
        variety_map = snapshot.variety_by_code()
        zone_spec = self._policy.get("thermal_zones", {}).get(thermal_zone, {})
        gdd_min, gdd_max = zone_spec.get("gdd_range_c", [0.0, float("inf")])

        def rank_key(item: tuple[ReplacementSuccessor, VarietyShieldVerdict]) -> tuple[Any, ...]:
            successor, _ = item
            variety = variety_map[successor.successor_code]
            gdd = float(variety.gdd_required_c)
            if gdd < gdd_min:
                gap = gdd_min - gdd
            elif gdd > gdd_max:
                gap = gdd - gdd_max
            else:
                gap = 0.0
            level_rank = _APPROVAL_LEVEL_RANK.get(variety.approval_level, 9)
            return (successor.hop_count, level_rank, gap, variety.approval_code)

        eligible.sort(key=rank_key)
        return eligible[0]

    def _format_winner_basis(
        self,
        winner_successor: ReplacementSuccessor,
        winner_verdict: VarietyShieldVerdict,
        winner_variety: Any,
        province: str,
        thermal_zone: str,
        runner_up_names: list[str],
    ) -> str:
        chain_text = " -> ".join(winner_successor.lineage_chain)
        parts = [
            f"替代链 {chain_text}（{winner_successor.hop_count} 跳）抵达",
            f"{winner_verdict.winning_rule_type} 校验通过（规则 {winner_verdict.winning_rule_id}）",
            f"{winner_variety.approval_level} 审定 {winner_variety.approval_code}",
            f"适宜 {province}/{thermal_zone}",
        ]
        if runner_up_names:
            parts.append(
                "同链路其他合法去向 "
                + "、".join(runner_up_names)
                + " 因跳数/审定级别/积温匹配次序靠后未入选"
            )
        return "；".join(parts) + "。"

    @staticmethod
    def _compose_advisory(
        metrics: EmptySafeEvalMetrics,
        warnings: Sequence[VarietyShieldVerdict],
        directives: Sequence[ReplacementDirective],
    ) -> str:
        if directives:
            recommended = [d for d in directives if d.recommended_code is not None]
            blocked_only = [d for d in directives if d.recommended_code is None]
            fragments: list[str] = []
            if recommended:
                names = "、".join(
                    f"{d.source_name}→{d.recommended_name}" for d in recommended
                )
                fragments.append(f"已按替代链裁定接替品种：{names}")
            if blocked_only:
                names = "、".join(d.source_name for d in blocked_only)
                fragments.append(f"{names} 的接替去向均未通过合规校验，未输出推荐")
            if warnings:
                fragments.append("部分放行品种处于试种警示期，须显眼展示警示")
            return "；".join(fragments) + "。"
        if metrics.empty_hit and metrics.blocked_count > 0:
            return "全部候选品种均命中禁推或撤销审定阻断规则，已阻断展示，请联系县级农技推广站核选替代审定品种。"
        if metrics.empty_hit:
            return "未检索到符合本种植区审定目录的合法候选品种，已安全降级为空命中提示。"
        if warnings:
            return "部分放行品种处于引种备案试种期，须在搜索结果显眼位置展示试种警示。"
        return "候选品种全部通过当前审定目录合规与跨区种植校验。"

    def evaluate_batch_metrics(
        self,
        recommended_codes: Sequence[str],
        relevant_codes: Sequence[str],
        total_candidates: int,
        blocked_count: int,
        k: int = 5,
    ) -> EmptySafeEvalMetrics:
        """显式暴露空命中安全评测接口，用于离线回归测试空候选集指标。"""
        return evaluate_empty_safe_metrics(
            recommended_codes=recommended_codes,
            relevant_codes=relevant_codes,
            total_candidates=total_candidates,
            blocked_count=blocked_count,
            k=k,
        )
