# 系统数据契约与接口规范

## 1. 业务域模型与数据表

系统采用 SQLite WAL（`PRAGMA journal_mode=WAL`）持久化以下核心实体表：

- `lexicon_families(family, active_version_tag, revision_lock, updated_at)`：维护标准族当前生效词典版本与单调乐观锁版本号。
- `lexicon_versions(version_id, family, version_tag, effective_from, effective_to, author, status, conflict_flag, content_hash, revision_lock, created_at)`：记录全部已发布、已归档与因区间重叠被拒绝的词典修订版。
- `lexicon_entries(entry_id, version_tag, alias_token, canonical_token, standard, category)`：存储按版本隔离的 ISO/DIN/JIS/GB 型号及后缀映射条目。
- `bearing_skus(...)`：工业轴承目录，包含基本代号、内径/外径/宽度、动静额定载荷 `Cr/C0r`、最高工作温度、精度等级、密封、游隙、保持架及历史点击曝光位置。
- `banned_swap_rules(...)` 与 `banned_swap_conflicts(...)`：存储仲裁后的禁代规则及重复业务键取值冲突审计记录；规则行带 `status`、半开生效窗口 `[effective_from, effective_to)`、`evidence_ref` 与撤回列，支持按时间点重建裁决状态。
- `swap_rule_events(...)`：禁代裁决追加式事件账本（`ISSUED` / `WITHDRAWN` / `QUARANTINED`），一旦写入不可变更新；已发裁决只能由 `WITHDRAWN` 事件退役，补证冲突进入隔离区而非覆盖。
- `swap_rule_batches(...)`：规则导入批次幂等账本，以 `(batch_id, payload_hash)` 记录批次结果；同批次重试直接回放结果，不重复入账任何已记裁决。
- `swap_rule_quarantine(...)`：存放与已发裁决冲突的后补证据（`PENDING`/`RELEASED`），不参与现行门禁判定，经独立复核路径再裁决。
- `query_trace_records(...)`：持久化每次采购检索的生效词典版本、词典内容哈希、配置指纹、批准与阻断候选列表，以及冻结当时结论的逐候选裁决依据 `gate_decisions` 与评估时点 `evaluated_as_of`。

## 2. 状态传播主干

1. 词典版本通过 `SynonymLedgerService.publish_version` 或 `update_entry_optimistic` 写入 SQLite 并更新 `content_hash` 与 `revision_lock`。
2. `SuffixRewriterService.rewrite` 读取当前生效版本并核对 `(code_version, config_hash, lexicon_content_hash)`；任一摘要变化立即清空旧缓存并重新执行无环改写。
3. `BearingInvertedService` 以改写后词元集合与规格参数执行倒排召回和掩码批不变向量计算，输出候选与空安全指标。
4. `LoadCompatScorerService` 使用分位数与 RRF 融合排序并叠加 IPS 位置纠偏。
5. `BannedSwapGateService` 按场景策略与显式禁代规则分流批准/阻断候选；撤回生效后的规则不再被现行结论引用，每个候选在 `gate_decisions` 中附带裁决依据（显式规则/场景策略/撤回后放行/通用资格），历史检索的依据冻结在追溯账本中。
6. `QueryTraceAuditService` 将全链结果连同生效词典哈希持久化，并支持通过临时文件 + `os.replace` 原子导出 JSON 快照。

### 2.1 禁代裁决生命周期语义

1. **晚到撤回（TRAP-61）**：撤回记录携带 `effective_at`，写入追加式 `WITHDRAWN` 事件并把规则行窗口截断为半开区间 `[effective_from, effective_at)`。评估时点 `as_of >= effective_at` 时该规则不再作为阻断依据，放行结论显式引用撤回通知，并保留原禁代理由于审计；`as_of < effective_at` 的时间点查询仍按当时状态阻断。
2. **中断重试幂等（TRAP-62）**：`import_rules` 必须带稳定 `batch_id`；批次账本按确定性 `payload_hash` 去重，重试返回 `idempotent_replay=true` 与缓存结果，事件表 `UNIQUE(batch_id, rule_key, event_type, evidence_ref)` 兜底防重；同一 `batch_id` 提交不同载荷抛出 `BATCH_PAYLOAD_MISMATCH`。
3. **补证不可覆盖（TRAP-63）**：已 `ISSUED` 裁决不可变；同业务键后到且取值冲突的证据写入 `swap_rule_quarantine`（原因码 `EVIDENCE_QUARANTINED`），原规则的决定、标准与证据引用保持不变；同批次内部的重复键冲突仍按 TRAP-14 确定性仲裁，落选意见隔离码为 `INTRA_BATCH_ARBITRATION`。
4. **部分批次放行**：同批次中具有独立业务键与独立依据的规则正常入账，冲突项隔离不影响其余替代件，避免整批搁置。
5. **隔离复核**：`release_quarantined` 复用同一条不可变裁决导入路径；若现行阻断仍成立则证据继续保留 `PENDING`，撤回或冲突消除后才允许 `RELEASED`。

## 3. 错误码与状态语义

- `OK`：正常命中至少 1 条候选轴承。
- `EMPTY_MATCH_SET`：当前查询在目录中无任何匹配项，指标安全归零不抛除零异常。
- `OVERLAP_CONFLICT`：新提交词典生效窗口与既有活跃/排期版本相交，HTTP 接口返回 `409 Conflict`。
- `STALE_REVISION_REJECTED`：乐观锁版本号落后于持久化版本，拒绝覆盖，HTTP 接口返回 `409 Conflict`。
- `REWRITE_GRAPH_CYCLE_DETECTED`：改写规则包含有向环路，返回完整环路径并拒绝执行。
- `RULING_WITHDRAWN`：禁代裁决已被撤回且撤回在评估时点生效，候选按撤回通知放行，作废依据不得再被现行结论引用。
- `EVIDENCE_QUARANTINED`：后补证据与已发裁决冲突且无法覆盖原结论，转入隔离区等待人工复核。
- `BATCH_REPLAY_DEDUPED`：相同 `batch_id` 与载荷的重试批次被幂等账本识别，已记裁决不重复入账。
- `BATCH_PAYLOAD_MISMATCH`：同一 `batch_id` 复用但规则载荷哈希不同，拒绝写入并要求使用新批次号，HTTP 接口返回 `409 Conflict`。
