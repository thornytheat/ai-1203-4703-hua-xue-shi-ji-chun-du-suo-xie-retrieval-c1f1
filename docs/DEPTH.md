# 深度登记 · 化学试剂纯度缩写检索服务

- 领域：AI/ML - 搜索与推荐
- 规模：精简
- 核心机制：面向高校测试中心耗材申领场景，串联字符级 Offset 对齐与前导零 CAS 归一、SQLite WAL 乐观锁词典版本库、带环检测与版本摘要缓存失效的多跳同义图谱、批不变多路目录匹配、危化品分级审批门禁、尺度不变 RRF/分位数融合与温度缩放 OOD 校准、仓储复核样本驱动的版本化作用域校准，以及申领追溯账本。
- 使用者与场景：高校测试中心耗材管理员管理俗名/缩写与纯度词典版本，在保证危化合规和可追溯的前提下快速生成试剂申领候选单。

## 功能模块

| 模块 | 使用者动作 | 入口 | 核心文件 | 测试 |
|---|---|---|---|---|
| M1 化学词项与前导零归一 | 归一化学下标与全半角并保形提取前导零 CAS/货号及原文 Offset | `POST /api/v1/aliases/expand` | `src/lab_reagent_synonym/cas_token_normalizer/contracts.py` `src/lab_reagent_synonym/cas_token_normalizer/service.py` | `tests/test_cas_token_normalizer.py` |
| M2 试剂词典版本库 | 在 SQLite WAL 中发布与查询纯度/俗名缩写词典并校验乐观锁 | `POST /api/v1/lexicon/publish` | `src/lab_reagent_synonym/reagent_lexicon/contracts.py` `src/lab_reagent_synonym/reagent_lexicon/service.py` | `tests/test_reagent_lexicon.py` |
| M3 多级同义展开图谱 | 执行多跳俗名到 CAS 展开、检测依赖环并在版本/配置变化时失效缓存 | `POST /api/v1/aliases/expand` | `src/lab_reagent_synonym/purity_alias_graph/contracts.py` `src/lab_reagent_synonym/purity_alias_graph/service.py` | `tests/test_purity_alias_graph.py` |
| M4 目录多路批不变匹配 | 计算 BM25、CAS 精确与纯度兼容三路分数并保持单条与拼批一致 | `POST /api/v1/requisitions/batch` | `src/lab_reagent_synonym/catalog_matcher/contracts.py` `src/lab_reagent_synonym/catalog_matcher/service.py` | `tests/test_catalog_matcher.py` |
| M5 危化管制策略过滤 | 按易制毒/易制爆/剧毒等级、角色资质与申领量上限执行准入拦截 | `POST /api/v1/requisitions/search` | `src/lab_reagent_synonym/hazmat_policy_filter/contracts.py` `src/lab_reagent_synonym/hazmat_policy_filter/service.py` | `tests/test_hazmat_policy_filter.py` |
| M6 纯度融合与置信度校准 | 执行 RRF/分位数融合、IPS 位置纠偏、温度缩放降低 ECE 与 OOD 拒识 | `POST /api/v1/requisitions/search` | `src/lab_reagent_synonym/grade_calibrator/contracts.py` `src/lab_reagent_synonym/grade_calibrator/service.py` | `tests/test_grade_calibrator.py` |
| M7 申领追溯账本与快照 | 绑定生效词典版本与策略哈希持久化申领记录并原子导出 JSON 快照 | `POST /api/v1/requisitions/snapshot` | `src/lab_reagent_synonym/requisition_journal/contracts.py` `src/lab_reagent_synonym/requisition_journal/service.py` | `tests/test_requisition_journal.py` |
| M8 复核样本与作用域校准 | 用仓储复核结论校准置信度：同结论重试去重、撤回与并发拟合隔离、按剩余样本适用范围裁定新查询作用域 | `POST /api/v1/reviews` `POST /api/v1/calibration/fit` | `src/lab_reagent_synonym/review_calibration/contracts.py` `src/lab_reagent_synonym/review_calibration/service.py` | `tests/test_review_calibration.py` |

## 陷阱登记

| TRAP | 现象 | 朴素实现会怎样 | 本项目处理 | 处理位置 | 测试 |
|---|---|---|---|---|---|
| TRAP-45 | 查询混含 Emoji、全角字母、化学下标（`Ｈ₂ＳＯ₄`）与组合重音 | 直接 NFKC 替换后丢失原串字符边界导致高亮/切片错位 | 按组合字符簇建立逐字符 `[start, end)` 映射表并精确反查原切片 | `src/lab_reagent_synonym/cas_token_normalizer/service.py:120` | `tests/test_cas_token_normalizer.py::TestCasTokenNormalizer::test_trap45_mixed_cjk_emoji_fullwidth_subscript_offsets` |
| TRAP-08 | CAS 号（`00064-17-5`）与库房货号（`000304`）含前导零 | 误转整型丢弃前导零，导致目录匹配与对账失败 | 全链路按字符串保形提取、校验和验证并原样落库 | `src/lab_reagent_synonym/cas_token_normalizer/service.py:64` | `tests/test_cas_token_normalizer.py::TestCasTokenNormalizer::test_trap08_cas_and_sku_leading_zeros_preserved` |
| TRAP-26 | 多管理员并发提交词典修订，旧版本晚到覆盖新词典 | 后写无条件覆写覆盖掉已生效的新词典修订 | `BEGIN IMMEDIATE` 事务校验 `expected_version` 乐观锁，陈旧提交抛出冲突错误 | `src/lab_reagent_synonym/reagent_lexicon/service.py:57` | `tests/test_reagent_lexicon.py::TestReagentLexicon::test_trap26_optimistic_lock_rejects_stale_commit` |
| TRAP-20 | 俗名同义词配置出现环路（`A -> B -> C -> A`）或自引用 | 递归或广度展开死循环/爆栈 | 编译图谱前执行三色 DFS 环检测并抛出含闭合 `cycle_path` 的异常 | `src/lab_reagent_synonym/purity_alias_graph/service.py:25` | `tests/test_purity_alias_graph.py::TestPurityAliasGraph::test_trap20_cycle_detection_returns_explicit_cycle_path` |
| TRAP-54 | 词典升级或展开跳数/衰减参数修改后仍命中旧展开缓存 | 线上持续返回陈旧同义词映射，与生效版本脱节 | 以版本、边集摘要、策略哈希与超参组合生成缓存键，变动即清空旧缓存 | `src/lab_reagent_synonym/purity_alias_graph/service.py:110` | `tests/test_purity_alias_graph.py::TestPurityAliasGraph::test_trap54_cache_invalidation_on_lexicon_version_change` |
| TRAP-53 | 短查询与长噪声查询拼批执行后得分发生漂移 | 批内共享统计量或跨样本归一导致单条与拼批排序不一致 | 语料统计量初始化冻结，批量匹配逐条隔离计算零跨样本泄漏 | `src/lab_reagent_synonym/catalog_matcher/service.py:202` | `tests/test_catalog_matcher.py::TestCatalogMatcher::test_trap53_batch1_equals_mixed_length_batch8_invariance` |
| TRAP-50 | 无界 BM25 与 `[0, 1]` 纯度/CAS 分直接相加且忽视历史曝光偏置 | 量纲大的一路垄断排序，低曝光高质试剂长期沉底 | RRF 秩融合结合分位数归一保证常数缩放不变，并叠加 IPS 位置纠偏 | `src/lab_reagent_synonym/grade_calibrator/service.py:120` | `tests/test_grade_calibrator.py::TestGradeCalibrator::test_trap50_channel_constant_scaling_invariance` |
| TRAP-44 | 未校准 Logits 直接当概率放行且对非试剂 OOD 查询给出高置信 | 置信度虚高（高 ECE），食堂/办公等无关查询被错误放行 | 验证集温度缩放优化降低 ECE，并按覆盖度与域内能量门限执行 OOD 拒识 | `src/lab_reagent_synonym/grade_calibrator/service.py:77` | `tests/test_grade_calibrator.py::TestGradeCalibrator::test_trap44_temperature_scaling_reduces_ece_on_overconfident_logits` |
| TRAP-61 | 仓储复核重试或网络重发导致同一候选被重复记账 | 同一条复核被计成多份样本，校准样本量虚增、温度被重复证据拉偏 | 以 `(journal_id, sku_code)` 幂等去重，同结论返回原样本、异结论抛冲突 | `src/lab_reagent_synonym/review_calibration/service.py:record_review` | `tests/test_review_calibration.py::TestReviewCalibration::test_retried_review_counts_once` |
| TRAP-62 | 复核撤回瞬间恰有拟合在途，未完成版本把撤回样本带回线上 | 撤回后的样本仍被在途拟合写入生效版本，线上继续用错误证据校准 | 拟合按样本修订号快照，发布时在 IMMEDIATE 事务内复核修订号与版本号，不等即拒；撤回同时置版本 `superseded` 阻断新查询 | `src/lab_reagent_synonym/review_calibration/service.py:publish_fit` `src/lab_reagent_synonym/reagent_store.py:withdraw_review_sample` | `tests/test_review_calibration.py::TestReviewCalibration::test_stale_fit_cannot_publish_after_withdrawal` |
| TRAP-63 | 稀有试剂复核撤回后自身样本不足，借用常见试剂复核又高估置信度 | 要么稀有试剂无校准结果，要么套用常见试剂温度给出虚高置信 | 按 `sku>cas>hazmat_tier>global` 裁定作用域：仅当目标 CAS 在借用层占比达阈值才借用并压低置信上限，否则标注未校准 | `src/lab_reagent_synonym/review_calibration/service.py:adjudicate_scope` | `tests/test_review_calibration.py::TestReviewCalibration::test_rare_reagent_withdraw_leaves_bare_sku_and_borrows_common_scope` |
| TRAP-64 | 回查历史查询时已重新拟合/升级，分数与校准版本被改写 | 对账时按当前配置重算，历史置信度与原记录不一致 | 回查直接读取账本不可变的 `ranked_candidates` 与 `calibration_version`，不重算 | `src/lab_reagent_synonym/pipeline.py:replay_journaled_query` | `tests/test_e2e_workflow.py::TestReviewCalibrationEndToEnd::test_replay_preserves_scores_and_calibration_version` |

## 对账与不变量规则

- 字符边界不变量：任意输入经 M1 归一后，所有 Token 均满足 `original_text[start_offset:end_offset] == raw_slice`。
- 批不变性：`match_single` 与 `match_batch` 混长短拼批得分最大绝对误差 `< 1e-9`，排序完全一致。
- 融合尺度不变性：将任意单路原始分乘以 `1000.0` 后，融合后的 RRF 分、分位数分与候选排序保持逐项一致。
- 乐观锁与持久化：服务重启后词典版本号与申领账本可完整回读，原子快照导出不残留 `.tmp` 临时文件。
- 复核不变量：同一 `(journal_id, sku_code)` 至多一条 `ACTIVE` 样本；样本账本修订号随每次复核/撤回单调递增；任一 `ACTIVE` 样本撤回后，新查询不得使用含该样本的校准版本。
- 作用域不变量：`sku` 层可用即优先 `sku`，否则仅当更宽层留存目标 CAS 占比达阈值才借用且置信度不超过 `borrowed_confidence_cap`；无可用层时 `calibration_version=0` 且候选标注 `UNCALIBRATED_FALLBACK`。

## 已知不覆盖

- 当前版本不包含分子式 SMILES 子结构图同构检索与跨院区多仓库实时物流库存同步。
