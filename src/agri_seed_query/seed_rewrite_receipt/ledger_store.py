"""审定品种改写与跨区禁推阻断凭证 SQLite WAL 台账与原子 JSON 快照引擎。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dataclasses import replace

from agri_seed_query.core import CatalogSQLiteStore, atomic_write_json

from .contracts import (
    ReceiptLedgerStats,
    ReceiptQueryFilter,
    ReceiptVerdictStatus,
    SeedRewriteReceipt,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_idempotency_key(
    query_id: str,
    raw_query: str,
    edition_fingerprint: str,
    province: str,
    thermal_zone: str,
) -> str:
    """基于请求语义与生效目录指纹生成确定性幂等键（不含时间戳，重试必然同键）。"""
    seed = "|".join(
        [
            query_id.strip(),
            raw_query.strip(),
            edition_fingerprint.strip(),
            province.strip(),
            thermal_zone.strip(),
        ]
    )
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return f"IDEM-{digest}"


def make_receipt_id(idempotency_key: str) -> str:
    """凭证编号由幂等键派生，确保同一请求重试稳定命中同一行，绝不重复落账。"""
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:12].upper()
    return f"RCPT-{digest}"


class ReceiptSaveResult:
    """台账写入结果，区分首次落账与同键重放（重放不新增行）。"""

    def __init__(self, receipt: SeedRewriteReceipt, replayed: bool, replay_count: int) -> None:
        self.receipt = receipt
        self.replayed = replayed
        self.replay_count = replay_count


class ReceiptLedgerStore:
    """将改写方案与禁推阻断凭证写入 SQLite WAL，并支持原子 JSON 审计导出。"""

    def __init__(self, store: CatalogSQLiteStore) -> None:
        self._store = store

    def save_receipt(self, receipt: SeedRewriteReceipt) -> ReceiptSaveResult:
        """按幂等键持久化凭证：同键重试只累加 replay_count，不插入第二行。"""
        payload = receipt.to_dict()
        blocked_count = len(receipt.shield_summary.get("blocked_verdicts", []))
        expansion_count = len(receipt.expansions)
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        superseded_join = ",".join(receipt.superseded_receipt_ids)

        with self._store.connect() as conn:
            existing = conn.execute(
                "SELECT receipt_id, replay_count, receipt_json, "
                "superseded_receipt_ids, is_superseded, supersession_note "
                "FROM seed_rewrite_receipts WHERE idempotency_key = ?",
                (receipt.idempotency_key,),
            ).fetchone()
            if existing is not None:
                next_replay = int(existing["replay_count"]) + 1
                # 重放只刷新重算结果；失效链/失效备注/审计标签等生命周期元数据
                # 必须以已持久化旧行为准，避免同版重试把跨目录失效关系覆盖丢失。
                legacy_payload = json.loads(str(existing["receipt_json"]))
                preserved_chain = list(
                    legacy_payload.get("superseded_receipt_ids", ())
                )
                preserved_note = str(legacy_payload.get("supersession_note", ""))
                preserved_tags = list(legacy_payload.get("audit_tags", ()))
                merged_tags = list(payload.get("audit_tags", ()))
                for tag in preserved_tags:
                    if tag not in merged_tags:
                        merged_tags.append(tag)

                payload["replay_count"] = next_replay
                payload["superseded_receipt_ids"] = preserved_chain
                payload["supersession_note"] = preserved_note
                payload["audit_tags"] = merged_tags
                serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
                conn.execute(
                    """
                    UPDATE seed_rewrite_receipts
                    SET replay_count = ?,
                        verdict_status = ?,
                        blocked_count = ?,
                        expansion_count = ?,
                        receipt_json = ?
                    WHERE idempotency_key = ?
                    """,
                    (
                        next_replay,
                        receipt.verdict_status.value,
                        blocked_count,
                        expansion_count,
                        serialized,
                        receipt.idempotency_key,
                    ),
                )
                return ReceiptSaveResult(
                    replace(
                        receipt,
                        replay_count=next_replay,
                        superseded_receipt_ids=tuple(preserved_chain),
                        supersession_note=preserved_note,
                        audit_tags=tuple(merged_tags),
                    ),
                    replayed=True,
                    replay_count=next_replay,
                )

            conn.execute(
                """
                INSERT INTO seed_rewrite_receipts (
                    receipt_id, query_id, raw_query, province, thermal_zone,
                    edition_id, edition_fingerprint, verdict_status,
                    blocked_count, expansion_count, receipt_json, created_at,
                    idempotency_key, replay_count, superseded_receipt_ids,
                    is_superseded, supersession_note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 0, ?)
                """,
                (
                    receipt.receipt_id,
                    receipt.query_id,
                    receipt.raw_query,
                    receipt.province,
                    receipt.thermal_zone,
                    receipt.edition_id,
                    receipt.edition_fingerprint,
                    receipt.verdict_status.value,
                    blocked_count,
                    expansion_count,
                    serialized,
                    receipt.created_at,
                    receipt.idempotency_key,
                    superseded_join,
                    receipt.supersession_note,
                ),
            )
        return ReceiptSaveResult(receipt, replayed=False, replay_count=0)

    def find_by_idempotency_key(self, idempotency_key: str) -> SeedRewriteReceipt | None:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM seed_rewrite_receipts WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        return self._deserialize_receipt(json.loads(str(row["receipt_json"])))

    def mark_superseded(
        self,
        receipt_ids: list[str],
        supersession_note: str,
        new_receipt_id: str,
    ) -> int:
        """将旧版目录下的历史凭证标记失效，并在 JSON 快照中登记接替新凭证编号。"""
        if not receipt_ids:
            return 0
        updated = 0
        with self._store.connect() as conn:
            for receipt_id in receipt_ids:
                row = conn.execute(
                    "SELECT receipt_json FROM seed_rewrite_receipts WHERE receipt_id = ?",
                    (receipt_id,),
                ).fetchone()
                if row is None:
                    continue
                payload = json.loads(str(row["receipt_json"]))
                chain = list(payload.get("superseded_receipt_ids", ()))
                if new_receipt_id not in chain:
                    chain.append(new_receipt_id)
                payload["superseded_receipt_ids"] = chain
                payload["supersession_note"] = supersession_note
                payload["audit_tags"] = list(payload.get("audit_tags", ()))
                if "superseded_by_new_catalog" not in payload["audit_tags"]:
                    payload["audit_tags"].append("superseded_by_new_catalog")
                conn.execute(
                    """
                    UPDATE seed_rewrite_receipts
                    SET is_superseded = 1,
                        supersession_note = ?,
                        superseded_receipt_ids = ?,
                        receipt_json = ?
                    WHERE receipt_id = ?
                    """,
                    (
                        supersession_note,
                        ",".join(chain),
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        receipt_id,
                    ),
                )
                updated += 1
        return updated

    def find_prior_receipts_for_request(
        self,
        query_id: str,
        raw_query: str,
        province: str,
        thermal_zone: str,
        exclude_edition_id: str,
    ) -> list[SeedRewriteReceipt]:
        """检索同一查询在历史目录版本下的旧凭证，用于目录切换后的失效重算判定。"""
        with self._store.connect() as conn:
            rows = conn.execute(
                """
                SELECT receipt_json FROM seed_rewrite_receipts
                WHERE query_id = ?
                  AND raw_query = ?
                  AND province = ?
                  AND thermal_zone = ?
                  AND edition_id <> ?
                  AND is_superseded = 0
                ORDER BY created_at DESC, rowid DESC
                """,
                (query_id, raw_query, province, thermal_zone, exclude_edition_id),
            ).fetchall()
        return [self._deserialize_receipt(json.loads(str(r["receipt_json"]))) for r in rows]

    def get_receipt(self, receipt_id: str) -> SeedRewriteReceipt | None:
        """按凭证编号精确查询单条审计凭证。"""
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM seed_rewrite_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
        if row is None:
            return None
        return self._deserialize_receipt(json.loads(str(row["receipt_json"])))

    def query_receipts(self, query_filter: ReceiptQueryFilter) -> list[SeedRewriteReceipt]:
        """按审定版本、省份或最终状态多条件分页检索台账凭证。"""
        clauses: list[str] = []
        params: list[Any] = []
        if query_filter.edition_id:
            clauses.append("edition_id = ?")
            params.append(query_filter.edition_id)
        if query_filter.province:
            clauses.append("province = ?")
            params.append(query_filter.province)
        if query_filter.verdict_status:
            clauses.append("verdict_status = ?")
            params.append(query_filter.verdict_status)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_val = max(1, min(int(query_filter.limit), 200))
        params.append(limit_val)

        sql = (
            "SELECT receipt_json FROM seed_rewrite_receipts "
            f"{where_sql} ORDER BY created_at DESC, rowid DESC LIMIT ?"
        )
        with self._store.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._deserialize_receipt(json.loads(str(r["receipt_json"]))) for r in rows]

    def compute_stats(self) -> ReceiptLedgerStats:
        """统计台账中各类处置状态、各审定版本及拦截条目汇总。"""
        with self._store.connect() as conn:
            total_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(blocked_count), 0) AS blk,
                       COALESCE(SUM(expansion_count), 0) AS exp
                FROM seed_rewrite_receipts
                """
            ).fetchone()
            status_rows = conn.execute(
                "SELECT verdict_status, COUNT(*) AS cnt FROM seed_rewrite_receipts GROUP BY verdict_status"
            ).fetchall()
            edition_rows = conn.execute(
                "SELECT edition_id, COUNT(*) AS cnt FROM seed_rewrite_receipts GROUP BY edition_id"
            ).fetchall()

        return ReceiptLedgerStats(
            total_receipts=int(total_row["cnt"]) if total_row else 0,
            by_status={str(r["verdict_status"]): int(r["cnt"]) for r in status_rows},
            by_edition={str(r["edition_id"]): int(r["cnt"]) for r in edition_rows},
            total_blocked_items=int(total_row["blk"]) if total_row else 0,
            total_expansions=int(total_row["exp"]) if total_row else 0,
        )

    def export_audit_snapshot(
        self,
        target_path: str | Path,
        query_filter: ReceiptQueryFilter | None = None,
    ) -> dict[str, Any]:
        """以原子写入方式导出带统计摘要的 JSON 审计台账快照。"""
        flt = query_filter or ReceiptQueryFilter(limit=200)
        receipts = self.query_receipts(flt)
        stats = self.compute_stats()
        snapshot_payload = {
            "exported_at": _utc_now_iso(),
            "filter": flt.to_dict(),
            "stats": stats.to_dict(),
            "receipts": [r.to_dict() for r in receipts],
        }
        written = atomic_write_json(target_path, snapshot_payload)
        return {
            "path": str(written),
            "exported_count": len(receipts),
            "stats": stats.to_dict(),
        }

    @staticmethod
    def _deserialize_receipt(raw: dict[str, Any]) -> SeedRewriteReceipt:
        superseded_value = raw.get("superseded_receipt_ids", ())
        if isinstance(superseded_value, str):
            superseded_tuple = tuple(part for part in superseded_value.split(",") if part)
        else:
            superseded_tuple = tuple(str(part) for part in superseded_value)
        return SeedRewriteReceipt(
            receipt_id=str(raw["receipt_id"]),
            query_id=str(raw["query_id"]),
            raw_query=str(raw["raw_query"]),
            cleaned_query=str(raw["cleaned_query"]),
            province=str(raw["province"]),
            thermal_zone=str(raw["thermal_zone"]),
            edition_id=str(raw["edition_id"]),
            edition_fingerprint=str(raw["edition_fingerprint"]),
            verdict_status=ReceiptVerdictStatus(str(raw["verdict_status"])),
            span_evidence=tuple(raw.get("span_evidence", ())),
            alias_resolutions=tuple(raw.get("alias_resolutions", ())),
            routing_summary=dict(raw.get("routing_summary", {})),
            shield_summary=dict(raw.get("shield_summary", {})),
            expansions=tuple(raw.get("expansions", ())),
            blocking_notice=str(raw.get("blocking_notice", "")),
            created_at=str(raw["created_at"]),
            audit_tags=tuple(str(t) for t in raw.get("audit_tags", ())),
            idempotency_key=str(raw.get("idempotency_key", "")),
            replay_count=int(raw.get("replay_count", 0)),
            superseded_receipt_ids=superseded_tuple,
            supersession_note=str(raw.get("supersession_note", "")),
            replacement_directives=tuple(raw.get("replacement_directives", ())),
        )
