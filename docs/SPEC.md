# 农资种子方言别名改写与审定目录词典生效 — 架构与契约规范 (`SPEC`)

## 1. 业务对象与主链路

- **输入**：农户方言/错别字/熟期缩写查询词（`raw_query`）、种植省份（`province`）、农艺积温带（`thermal_zone`，可选）以及国家级/省级农作物品种审定目录词典（JSON）。
- **输出**：标准化审定品种改写方案（`QueryExpansionPlan`）与跨区禁推品种阻断单（`ShieldAssessment`），合成可审计凭证（`SeedRewriteReceipt`）落盘至 SQLite WAL。

## 2. 模块依赖拓扑（无环 DAG）

所有跨模块调用仅通过各子包的 `__init__.py`、`contracts.py` 或 `service.py` 公开门面衔接，禁止直接导入其他模块的私有引擎文件：

```
core/catalog_sqlite.py (SQLite WAL + 原子 JSON + 策略加载)
        │
        ├──► M1 dialect_token_mapper (叶模块：方言切分与原文偏移)
        ├──► M3 approval_catalog_ver (审定目录版本发布、灰度与指纹校验)
        │        │
        │        ├──► M2 crop_variety_equivalents (别名等价类并查集 + 替代链环检测)
        │        ├──► M4 climate_zone_router (积温带路由 + 温度缩放 OOD 拒识) ◄── M1
        │        └──► M5 banned_seed_shield (显式优先级阻断 + 空命中评测) ◄── M2
        │                 │
        │                 └──► M6 agronomy_query_expander (长度归一化束搜索 + 版本缓存失效) ◄── M1, M3, M4
        │                          │
        └──────────────────────────┴──► M7 seed_rewrite_receipt (台账落盘与原子审计快照) ◄── M1..M6
```

## 3. 核心契约与持久化表结构

### 3.1 SQLite WAL 表定义（`src/agri_seed_query/core/catalog_sqlite.py`）

- `catalog_editions`：存储已发布审定目录版本（`edition_id` 主键、`edition_seq`、`config_fingerprint`、`payload_json`、`state`、`canary_ratio`）。
- `catalog_activation_state`：单槽位生效指针（`active_edition_id`、`canary_edition_id`、`canary_ratio`、`active_fingerprint`、`edition_seq`）。
- `catalog_audit_events`：版本发布、激活、灰度与回滚事件日志。
- `seed_rewrite_receipts`：全链路改写方案与禁推阻断凭证台账，支持按 `edition_id`、`province`、`verdict_status` 索引检索。表内含确定性 `idempotency_key`（部分唯一索引）、`replay_count` 重放计数与 `is_superseded`/`supersession_note` 失效链字段；历史库通过 `_migrate_receipt_schema` 增量加列平滑升级。

### 3.2 显式禁推优先级矩阵（`configs/seed_catalog_policy.json`）

| 规则类型 | 优先级分值 | 处置动作 | 说明 |
| --- | ---: | --- | --- |
| `REVOKED_NATIONAL` | 100 | `BLOCK_REVOKED` | 国家级公告撤销审定，全国强制停止推广 |
| `PROVINCIAL_BAN` | 80 | `BLOCK_PROVINCIAL_BAN` | 省级高发病害或农艺风险区暂停推广 |
| `THERMAL_ZONE_OUT_OF_BOUNDS` | 60 | `BLOCK_OUT_OF_ZONE` | 超出审定适宜积温带，禁止跨区推广 |
| `TRIAL_ONLY_WARNING` | 30 | `WARN_TRIAL_ONLY` | 仅限完成引种备案地块小面积试种警示 |
| `APPROVED_ALLOW` | 10 | `ALLOW` | 常规审定目录放行规则 |

### 3.3 最终凭证处置状态（`ReceiptVerdictStatus`）

- `REWRITTEN_APPROVED`：品种合法、积温带匹配且至少生成 1 条长度归一化改写候选。含退市品种经替代链裁定出合法接替品种的场景（审计标签 `approved_with_replacement`）。
- `BLOCKED_REGULATORY`：候选品种全部命中撤销审定、省级禁推或跨种植区阻断规则，且无任何合法接替去向。
- `REJECTED_OOD`：触发未知黑话、跨积温带 GDD 严重失配或温度校准低置信拒识。
- `QUARANTINED_CYCLE`：查询命中的替代链存在有向环，已安全隔离防止无限递归。
- `EMPTY_SAFE_FALLBACK`：未命中可用审定品种，空候选集安全降级并给出有限评测指标。

### 3.4 退市老品种接替裁定（`ReplacementDirective`）

当农户搜索命中已退市/撤销品种时，系统不得只做全量阻断，也不得把禁推或跨区不适品种写进推荐，而是输出结构化接替裁定单：

- **多去向枚举（M2 `enumerate_successors`）**：BFS 遍历替代有向图，三色 DFS 已隔离的回边不参与展开；中间节点若同样被撤销则继续向下游追踪；同一接替品种多链路可达时保留最短链，并附带完整 `lineage_chain`/`via_edges` 依据。
- **合规再校验（M5）**：每个接替去向都过与源头相同的屏蔽器（撤销 100 > 省禁 80 > 跨区 60 > 试种 30 > 放行 10）。命中阻断的去向只进 `rejected_candidates` 并写明 `BLOCK_*` 理由，**绝不进入 `allowed_codes`/推荐**。
- **多去向择优依据（全序可复现）**：替代链跳数（近者优先）→ 审定级别（国审优先于省审）→ 对本积温带的 GDD 偏差（小者优先）→ 审定号字典序。裁定单 `recommendation_basis` 写清胜者链路、命中规则、审定级别与适种区，并说明其他合法去向为何未入选。
- **无合法去向**：全部接替均未通过合规校验时 `directive_status=NO_ELIGIBLE_REPLACEMENT`、`recommended_code=null`，提示联系县级农技推广站人工核选，不编造推荐。
- **回执同单写明**：`blocking_notice` 同时包含源头品种的拦截动作/理由与接替推荐结果及依据。

### 3.5 幂等存证与目录切换失效重算

- **确定性幂等键**：`idempotency_key = SHA256(query_id | raw_query | edition_fingerprint | province | thermal_zone)`，不含时间戳。同一请求重试（含跨进程）命中同一台账行，仅累加 `replay_count`，物理行不重复落账；HTTP 响应返回 `replayed`/`replay_count`。
- **目录切换失效重算**：同一查询在新目录版本下重算时，通过 `find_prior_receipts_for_request` 找出历史版本下未失效的旧凭证，置 `is_superseded=1`、打 `superseded_by_new_catalog` 标签并双向登记失效链（旧凭证 `superseded_receipt_ids` 指向新凭证，新凭证回指旧凭证）。接替品种随后被撤销时，旧推荐即随之失效并按新目录替代链重算。

## 4. 接口契约（CLI 与 HTTP API）

### 4.1 CLI (`python3 -m agri_seed_query.cli`)

- `demo`：激活 v1 审定目录并处理 `sample_data/farmer_queries_normal.json`，输出结构化 JSON。
- `degraded`：先预热 v1 再切换至 v2 审定目录，验证缓存失效与 `sample_data/farmer_queries_degraded.json` 全量边界场景。
- `activate --catalog <path> [--canary-ratio 1.0]`：发布并激活目录。
- `rewrite --query <text> --province <prov> [--zone <zone>]`：执行单条改写并落盘凭证。
- `receipts [--edition-id <id>] [--province <prov>] [--status <st>] [--export <path>]`：检索台账或原子导出 JSON 审计快照。

### 4.2 HTTP API (`python3 -m agri_seed_query.api`, 宿主机端口 `18203` -> 容器 `8000`)

- `GET /healthz`：健康检查与 SQLite WAL 状态、当前生效版本摘要。
- `GET /routes`：路由清单。
- `GET /api/editions`：版本列表与当前生效快照摘要。
- `POST /api/editions/activate`：发布并全量或灰度激活审定目录。
- `POST /api/editions/rollback`：回滚主生效版本。
- `POST /api/rewrite`：执行全链路方言改写与跨区阻断并返回凭证。
- `GET /api/receipts` / `GET /api/receipts/<receipt_id>`：审计台账分页检索与详情查询。
