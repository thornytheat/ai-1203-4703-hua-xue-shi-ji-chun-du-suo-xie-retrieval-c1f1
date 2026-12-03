# 契约与算法规格说明 (`lab_reagent_synonym`)

## 1. 输入规范与标识符保形

1. **字符级 Offset 对齐**：归一化阶段按基础字符+后续组合标记簇（combining cluster）逐项映射，输出 `char_spans[k] = (orig_start, orig_end)`。所有归一化 Token 满足 `original_text[start_offset:end_offset] == raw_slice`。
2. **前导零字符串保形**：
   - CAS 编号正则：`(?<![0-9])(\d{2,7}-\d{2}-\d)(?![0-9])`，并按标准模 10 校验和验证末位；
   - 试剂库房货号正则：6 位前导零数字串（如 `000108`、`000304`）；
   - 两类标识符在归一化、词典边、SQLite 目录表及 JSON 输出中均以 `str` 存储，严禁转为整数。
3. **容积与纯度归一**：支持 `mL`/`L` 自动折算为整型毫升数，纯度层级顺序为 `LC-MS (6) > HPLC (5) > GR/ACS (4) > AR (3) > CP (2) > LR (1) > TECH (0)`。

## 2. 词典版本控制与同义图谱约束

1. **乐观锁更新协议**：发布词典修订版时必须显式提交 `expected_version`，SQLite 在 `BEGIN IMMEDIATE` 事务内校验 `MAX(version) == expected_version`；不一致立即拒绝并抛出 `StaleLexiconRevisionError`（HTTP `409 Conflict`）。
2. **有向无环图校验**：加载任意版本词典边前执行迭代三色 DFS 环检测；命中自环（`A -> A`）或闭合环（`A -> B -> C -> A`）时中止发布或展开，返回完整闭合环路径 `cycle_path`（HTTP `422 Unprocessable Entity`）。
3. **版本与配置绑定缓存键**：
   `cache_key = sha256(f"v{version}|{entries_digest}|{policy_hash}|hops={max_hops}|decay={hop_decay_base:.4f}|cfg={config_digest}")[:24]`
   任意词典升级或参数调整均会改变 `cache_key`，清空旧展开缓存并递增失效计数。

## 3. 检索、危化门禁与校准融合公式

1. **批不变多路匹配**：语料倒排词频、文档长度与 `avg_doc_len` 在目录初始化时冻结；单条检索与批量检索对每条查询独立计算三路信号：
   - 词项 BM25：`lexical_bm25`（无界非负）
   - CAS/货号精确匹配：`cas_exact_score ∈ {0.0, 1.0}`
   - 纯度兼容性：`purity_compat_score ∈ [0.05, 1.0]`（同级 1.0，高代低轻衰减，低代高重惩罚）
2. **危化管制准入**：对易制毒（二/三类）、易制爆、剧毒按角色安全等级（`L1..L4`）、单次申领量上限、安全培训有效期及库存判定；未登记危化等级默认拒绝（fail-closed）。
3. **尺度不变融合与位置纠偏**：
   - 各通道分别计算并列感知 1-based 秩 `r_c` 与 `[0, 1]` 秩分位数 `q_c`；
   - `rrf_total = (Σ w_c / (k + r_c)) * (k + 1)`，`quant_total = Σ w_c * q_c`；
   - 位置逆倾向系数：`ips(pos) = 1 + 0.14 * ln(1 / max(0.35, decay^(pos - 1)))`；
   - 放大任一原始通道分数任意正倍数 `c > 0` 不改变秩与分位数，从而保持排序严格不变。
4. **温度缩放与 OOD 拒识**：
   - `calibrated_confidence = sigmoid(raw_logit / T)`，验证集上可通过 `fit_temperature_scalar` 最小化二元 NLL 寻找最优温度 `T` 以降低 ECE；
   - 域内能量 `ood_energy = min(1, 0.50 * max_coverage + 0.30 * max_cas_exact + 0.20 * min(1, top_blended))`；无 CAS 精确命中且能量或覆盖度低于阈值时返回 `ood_rejected = True` 与明确原因码。

## 4. 仓储复核样本与校准版本

1. **复核样本绑定原始评分**：仓储对候选货号给出 `CONFIRMED`/`REJECTED` 复核结论时，样本从申领账本中已落盘的 `raw_logit` 取值，而非事后重算，保证复核所看到的分数与拟合所用样本一致。
2. **幂等去重**：同一 `(journal_id, sku_code)` 的重试复核，若结论相同则返回原样本（`duplicate=true`）且样本账本修订号只递增一次；结论不同则拒绝并抛出 `ReviewConflictError`（HTTP `409`），必须先撤回再用新结论复议。
3. **撤回与并发拟合隔离**：
   - 撤回将样本置为 `WITHDRAWN` 并递增 `sample_revision`，之后任何拟合只使用 `ACTIVE` 样本；
   - 拟合分两步：`compute_pending_fit` 以 `(sample_revision, active_version)` 快照计算候选温度，`publish_fit` 在同一 `BEGIN IMMEDIATE` 事务内复核二者；样本账本已变动抛 `ConcurrentCalibrationError`，已有新校准版本先发布抛 `CalibrationVersionConflictError`（均 HTTP `409`）；
   - 撤回同时把此前已发布的校准版本标记 `superseded`，**新查询**不再使用含撤回样本的版本，**但该版本仍可按版本号读取**用于回查。
4. **作用域裁定（按剩余样本的适用范围）**：校准版本按 `sku > cas > hazmat_tier > global` 分层拟合温度，并记录每层样本数、正/负例数、CAS 与危化等级构成。新查询按由窄到宽逐层裁定：
   - 某层样本数 ≥ `min_scope_samples` 且正、负例均不少于 1 且（借用更宽层时）目标 CAS 在该层样本占比 ≥ `domain_support_floor`，才采用该层温度；
   - 借用更宽层（`cas` 及以上）会把置信度上限设为 `borrowed_confidence_cap`，避免用常见试剂的复核高估稀有试剂的置信度；
   - 无任何可用层时返回 `calibrated=false` 与原因码（如 `SCOPE_UNDERSAMPLED:sku`、`BORROWED_DOMAIN_UNSUPPORTED`），检索结果保留原始置信度并以 `UNCALIBRATED_FALLBACK` 明确标注，绝不冒充已校准概率。

## 5. 持久化与原子导出

- SQLite 启用 `PRAGMA journal_mode=WAL` 与外键约束；
- 申领账本记录绑定 `lexicon_version`、`policy_hash`、`config_digest`、`cache_key` 与 `calibration_version`；
- JSON 快照通过同目录临时文件 `flush + fsync + os.replace` 原子替换，并附带 `checksum_sha256`；
- **回查可复现**：`replay` 直接读取申领账本中不可变的 `ranked_candidates` 与 `calibration_version`，不重新计算，故后续词典或校准升级不会改写历史分数；若历史版本已不存在，显式标记 `calibration_version_available=false`。
