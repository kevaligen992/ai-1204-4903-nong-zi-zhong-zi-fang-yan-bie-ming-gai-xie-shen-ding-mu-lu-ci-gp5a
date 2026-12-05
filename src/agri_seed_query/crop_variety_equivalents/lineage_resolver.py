"""品种别名等价类并查集归并与亲本替代链有向环检测引擎。"""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable

from agri_seed_query.approval_catalog_ver.contracts import (
    CatalogEditionSnapshot,
    CatalogVarietyRecord,
)

from .contracts import (
    AliasResolutionResult,
    CanonicalCatalogIndex,
    ConflictArbitrationNote,
    CycleBreakReport,
    EquivalenceCluster,
    ReplacementSuccessor,
)


def _normalize_key(term: str) -> str:
    return term.strip().upper() if term.strip().isascii() else term.strip()


def _variety_rank_key(record: CatalogVarietyRecord) -> tuple[int, int, str]:
    """审定级别冲突仲裁排序键：国家级 > 省级，活跃 > 撤销，字典序稳定。"""
    level_priority = 0 if record.approval_level == "NATIONAL" else 1
    status_priority = 0 if record.status == "ACTIVE" else 1
    return (level_priority, status_priority, record.approval_code)


class DisjointSetMerger:
    """支持冲突感知的品种别名并查集（Union-Find）。"""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}
        self._anchor_code: dict[str, str] = {}

    def add(self, node: str, anchor_code: str | None = None) -> None:
        key = _normalize_key(node)
        if key not in self._parent:
            self._parent[key] = key
        if anchor_code is not None:
            root = self.find(key)
            if root not in self._anchor_code:
                self._anchor_code[root] = anchor_code

    def find(self, node: str) -> str:
        key = _normalize_key(node)
        if key not in self._parent:
            self._parent[key] = key
            return key
        root = key
        while self._parent[root] != root:
            root = self._parent[root]
        curr = key
        while self._parent[curr] != root:
            nxt = self._parent[curr]
            self._parent[curr] = root
            curr = nxt
        return root

    def root_anchor(self, node: str) -> str | None:
        return self._anchor_code.get(self.find(node))

    def union_with_guard(
        self,
        left: str,
        right: str,
        variety_map: dict[str, CatalogVarietyRecord],
    ) -> ConflictArbitrationNote | None:
        """合并两个等价节点；若两侧已绑定不同审定品种则阻止误合并并返回仲裁记录。"""
        r_left = self.find(left)
        r_right = self.find(right)
        if r_left == r_right:
            return None

        code_left = self._anchor_code.get(r_left)
        code_right = self._anchor_code.get(r_right)

        if code_left and code_right and code_left != code_right:
            rec_left = variety_map[code_left]
            rec_right = variety_map[code_right]
            ordered = sorted([rec_left, rec_right], key=_variety_rank_key)
            winner = ordered[0]
            return ConflictArbitrationNote(
                bridged_edge=(left, right),
                competing_codes=(code_left, code_right),
                winner_code=winner.approval_code,
                reason=(
                    f"拒绝脏别名边 ({left} <-> {right}) 跨审定品种合并："
                    f"{code_left} 与 {code_right} 保持独立簇，高优先级主审定号为 {winner.approval_code}"
                ),
            )

        if r_left < r_right:
            self._parent[r_right] = r_left
            merged_root = r_left
        else:
            self._parent[r_left] = r_right
            merged_root = r_right

        resolved_code = code_left or code_right
        if resolved_code:
            self._anchor_code[merged_root] = resolved_code
        return None

    def grouped_members(self) -> dict[str, list[str]]:
        groups: dict[str, list[str]] = defaultdict(list)
        for node in sorted(self._parent):
            groups[self.find(node)].append(node)
        return groups


class LineageEquivalenceResolver:
    """结合审定目录构建品种等价类簇与有向替代链环检测器。"""

    def build_index(
        self,
        snapshot: CatalogEditionSnapshot,
        extra_alias_links: Iterable[tuple[str, str]] = (),
        extra_replacement_edges: Iterable[tuple[str, str]] = (),
    ) -> CanonicalCatalogIndex:
        """针对特定审定目录版本构建等价类映射表与安全替代终端映射。"""
        variety_map = snapshot.variety_by_code()
        dsu = DisjointSetMerger()
        conflicts: list[ConflictArbitrationNote] = []

        # 1. 注册每个审定品种的主名、审定号与官方登记别名
        for rec in snapshot.varieties:
            dsu.add(rec.approval_code, anchor_code=rec.approval_code)
            dsu.add(rec.canonical_name, anchor_code=rec.approval_code)
            note = dsu.union_with_guard(rec.approval_code, rec.canonical_name, variety_map)
            if note:
                conflicts.append(note)
            for alias in rec.aliases:
                dsu.add(alias)
                note = dsu.union_with_guard(rec.canonical_name, alias, variety_map)
                if note:
                    conflicts.append(note)

        # 2. 合并审定目录与外部方言别名传递链
        for left, right in list(snapshot.alias_links) + list(extra_alias_links):
            dsu.add(left)
            dsu.add(right)
            note = dsu.union_with_guard(left, right, variety_map)
            if note:
                conflicts.append(note)

        # 3. 汇总每个有效簇并构造 alias_to_code
        alias_to_code: dict[str, str] = {}
        clusters: list[EquivalenceCluster] = []
        for idx, (root, members) in enumerate(sorted(dsu.grouped_members().items()), 1):
            anchor = dsu.root_anchor(root)
            if not anchor or anchor not in variety_map:
                continue
            rec = variety_map[anchor]
            for member in members:
                alias_to_code[member] = rec.approval_code
            clusters.append(
                EquivalenceCluster(
                    cluster_id=f"{snapshot.edition_id}-CL-{idx:03d}",
                    canonical_name=rec.canonical_name,
                    approval_code=rec.approval_code,
                    approval_level=rec.approval_level,
                    members=tuple(sorted(members)),
                )
            )

        # 4. 构造亲本/退市替代有向图并执行三色 DFS 环检测
        adjacency: dict[str, list[str]] = defaultdict(list)
        for rec in snapshot.varieties:
            if rec.parent_replacement:
                adjacency[rec.approval_code].append(rec.parent_replacement)
        for src, dst in list(snapshot.replacement_edges) + list(extra_replacement_edges):
            src_key = alias_to_code.get(_normalize_key(src), src.strip())
            dst_key = alias_to_code.get(_normalize_key(dst), dst.strip())
            if dst_key not in adjacency[src_key]:
                adjacency[src_key].append(dst_key)

        cycles, safe_next = self._detect_and_break_cycles(adjacency)
        replacement_terminal = self._compute_terminal_map(safe_next)
        replacement_adjacency = {
            src: tuple(dst for dst in targets if (src, dst) not in {e.quarantined_edge for e in cycles})
            for src, targets in adjacency.items()
        }
        replacement_adjacency = {src: dst for src, dst in replacement_adjacency.items() if dst}

        return CanonicalCatalogIndex(
            edition_id=snapshot.edition_id,
            edition_fingerprint=snapshot.config_fingerprint,
            alias_to_code=alias_to_code,
            clusters=tuple(clusters),
            conflicts=tuple(conflicts),
            cycles=tuple(cycles),
            replacement_terminal=replacement_terminal,
            replacement_adjacency=replacement_adjacency,
        )

    def _detect_and_break_cycles(
        self,
        adjacency: dict[str, list[str]],
    ) -> tuple[list[CycleBreakReport], dict[str, str]]:
        """使用三色 DFS（0未访问/1在栈中/2已完成）检测有向环并安全剪断回边。"""
        color: dict[str, int] = {}
        stack: list[str] = []
        cycles: list[CycleBreakReport] = []
        quarantined_edges: set[tuple[str, str]] = set()

        nodes = sorted(set(adjacency.keys()) | {n for vals in adjacency.values() for n in vals})

        def dfs(node: str) -> None:
            color[node] = 1
            stack.append(node)
            for nxt in adjacency.get(node, ()):
                state = color.get(nxt, 0)
                if state == 1:
                    start_idx = stack.index(nxt)
                    cycle_nodes = tuple(stack[start_idx:] + [nxt])
                    edge = (node, nxt)
                    if edge not in quarantined_edges:
                        quarantined_edges.add(edge)
                        fallback = sorted(set(cycle_nodes))[0]
                        cycles.append(
                            CycleBreakReport(
                                cycle_nodes=cycle_nodes,
                                quarantined_edge=edge,
                                fallback_node=fallback,
                                reason=(
                                    f"检测到替代链有向环 {' -> '.join(cycle_nodes)}，"
                                    f"已截断回边 {node} -> {nxt} 防止无限递归"
                                ),
                            )
                        )
                elif state == 0:
                    dfs(nxt)
            stack.pop()
            color[node] = 2

        for n in nodes:
            if color.get(n, 0) == 0:
                dfs(n)

        safe_next: dict[str, str] = {}
        for src, targets in adjacency.items():
            for dst in targets:
                if (src, dst) not in quarantined_edges:
                    safe_next[src] = dst
                    break
        return cycles, safe_next

    @staticmethod
    def _compute_terminal_map(safe_next: dict[str, str]) -> dict[str, str]:
        """在无环替代图上安全迭代追踪每个节点的最终替代目标。"""
        terminals: dict[str, str] = {}
        for start in safe_next:
            visited: set[str] = {start}
            curr = start
            while curr in safe_next:
                nxt = safe_next[curr]
                if nxt in visited:
                    break
                visited.add(nxt)
                curr = nxt
            terminals[start] = curr
        return terminals

    def resolve_mention(
        self,
        mention: str,
        index: CanonicalCatalogIndex,
        snapshot: CatalogEditionSnapshot,
    ) -> AliasResolutionResult:
        """解析单个方言品种提及，同时报告是否落入被隔离的有向环中。"""
        norm_key = _normalize_key(mention)
        variety_map = snapshot.variety_by_code()

        for cyc in index.cycles:
            if mention.strip() in cyc.cycle_nodes or norm_key in cyc.cycle_nodes:
                return AliasResolutionResult(
                    query_mention=mention,
                    matched=False,
                    canonical_name=None,
                    approval_code=None,
                    resolved_replacement_code=None,
                    resolved_replacement_name=None,
                    lineage_chain=cyc.cycle_nodes,
                    cycle_detected=True,
                    cycle_path=cyc.cycle_nodes,
                )

        code = index.alias_to_code.get(norm_key)
        if not code or code not in variety_map:
            return AliasResolutionResult(
                query_mention=mention,
                matched=False,
                canonical_name=None,
                approval_code=None,
                resolved_replacement_code=None,
                resolved_replacement_name=None,
            )

        rec = variety_map[code]
        terminal_code = index.replacement_terminal.get(code)
        terminal_rec = variety_map.get(terminal_code) if terminal_code else None
        chain = (code, terminal_code) if terminal_code and terminal_code != code else (code,)

        return AliasResolutionResult(
            query_mention=mention,
            matched=True,
            canonical_name=rec.canonical_name,
            approval_code=rec.approval_code,
            resolved_replacement_code=terminal_rec.approval_code if terminal_rec else None,
            resolved_replacement_name=terminal_rec.canonical_name if terminal_rec else None,
            lineage_chain=chain,
            cycle_detected=False,
        )

    def enumerate_successors(
        self,
        source_code: str,
        index: CanonicalCatalogIndex,
        snapshot: CatalogEditionSnapshot,
    ) -> tuple[ReplacementSuccessor, ...]:
        """枚举退市/撤销品种的全部接替去向（多去向、传递链、环安全）。

        - BFS 遍历替代有向图，已隔离回边不参与展开，杜绝无限递归；
        - 同一接替品种经多条链路可达时仅保留最短链路，并保留首次访问边序；
        - 中间节点若同样已撤销，继续向下游追踪，直到抵达目录内有效品种或链路耗尽；
        - 每个去向都附带完整 lineage_chain 与 via_edges 作为裁定依据。
        """
        variety_map = snapshot.variety_by_code()
        if source_code not in variety_map:
            return ()

        quarantined = {edge for cyc in index.cycles for edge in (cyc.quarantined_edge,)}
        adjacency = {
            src: [dst for dst in dsts if (src, dst) not in quarantined]
            for src, dsts in index.replacement_adjacency.items()
        }

        successors: list[ReplacementSuccessor] = []
        best_path: dict[str, list[str]] = {}
        best_edges: dict[str, list[tuple[str, str]]] = {}
        queue: list[tuple[str, list[str], list[tuple[str, str]]]] = [
            (source_code, [source_code], [])
        ]
        visited_paths: set[str] = {source_code}

        while queue:
            current, chain, edges = queue.pop(0)
            for nxt in adjacency.get(current, ()):
                edge = (current, nxt)
                if nxt in chain:
                    # 防御性环路剪枝：正常情况下回边已被三色 DFS 隔离
                    continue
                next_chain = chain + [nxt]
                next_edges = edges + [edge]
                if nxt in visited_paths and nxt in best_path:
                    if len(next_chain) >= len(best_path[nxt]):
                        continue
                visited_paths.add(nxt)
                best_path[nxt] = next_chain
                best_edges[nxt] = next_edges
                rec = variety_map.get(nxt)
                if rec is None:
                    continue
                if rec.status == "REVOKED":
                    # 中间接替品种自身也被撤销：继续沿其替代边向更下游追踪
                    queue.append((nxt, next_chain, next_edges))
                    continue
                queue.append((nxt, next_chain, next_edges))

        source_rec = variety_map[source_code]
        for successor_code in sorted(best_path):
            rec = variety_map.get(successor_code)
            if rec is None or rec.status == "REVOKED" or successor_code == source_code:
                continue
            chain = best_path[successor_code]
            successors.append(
                ReplacementSuccessor(
                    source_code=source_code,
                    source_name=source_rec.canonical_name,
                    successor_code=rec.approval_code,
                    successor_name=rec.canonical_name,
                    lineage_chain=tuple(chain),
                    hop_count=len(chain) - 1,
                    successor_status=rec.status,
                    via_edges=tuple(best_edges[successor_code]),
                )
            )

        # 稳定排序：先近后远（替代链短优先），同跳数按审定号字典序，保证多去向裁定可复现
        successors.sort(key=lambda item: (item.hop_count, item.successor_code))
        return tuple(successors)
