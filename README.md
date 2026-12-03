> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 化学试剂纯度缩写检索服务 (`lab_reagent_synonym`)

面向高校测试中心耗材管理员的纯 Python 3.11 标准库后端服务，用于处理化学试剂俗名缩写、纯度等级（`AR`/`GR`/`CP`/`HPLC`/`LC-MS`）查询改写与词典版本生效，输出附带危化管制过滤与多级同义展开追溯的试剂申领候选单。

## 核心能力

- **字符级 Offset 对齐与前导零保形**：统一化学下标、全半角、组合字符与破折号变体，同时保持每个归约 Token 切回原始查询串的精确 `[start, end)` 字符区间，CAS 号（如 `00064-17-5`）与 6 位库房货号（如 `000304`）全程按字符串保存。
- **词典版本化与乐观锁**：SQLite WAL 持久化纯度与俗名词典修订版，写入时校验 `expected_version` 防止陈旧提交覆盖新版本。
- **同义图谱环检测与缓存失效**：多跳展开前执行三色 DFS 环检测并输出闭合环路径；缓存键绑定词典版本、边集摘要、策略哈希与展开超参，变更后自动失效旧缓存。
- **批不变多路匹配与危化管制门禁**：基于冻结语料统计量独立计算单条查询得分，确保 `batch=1` 与混长短拼批输出一致；按易制毒、易制爆、剧毒与申领人资质等级及申领量上限执行准入过滤。
- **异构融合、温度校准与 OOD 拒识**：采用 RRF 与秩分位数融合消除通道量纲失衡，叠加位置逆倾向纠偏（IPS）、温度缩放置信度校准（降低 ECE）以及低能量域外查询拒识。
- **申领追溯账本与原子快照**：每次查询落盘词典版本、管制策略哈希、展开路径与拦截明细，支持临时文件 `os.replace` 原子导出 JSON 快照。
- **仓储复核驱动的作用域校准**：仓储对候选货号的复核结论落成校准样本（同结论重试幂等去重、异结论冲突），撤回与并发拟合通过样本修订号快照隔离；校准版本按 `sku>cas>hazmat_tier>global` 分层拟合温度，新查询按剩余样本的适用范围裁定是否可校准，稀有试剂借用常见试剂复核时压低置信上限，回查历史查询仍可复现当时的分数与校准版本。

## 快速启动

### 本地运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### CLI 常用命令

```bash
# 单条正常检索
PYTHONPATH=src python3 -m lab_reagent_synonym.cli search --query "申领 酒精（分析纯） 00064-17-5 500mL" --role L2_LAB_STAFF

# 批量检索（与单条一致）
PYTHONPATH=src python3 -m lab_reagent_synonym.cli batch-search --input-file sample_data/normal_requisition_queries.json

# 脏数据与边界防护演示（全半角下标、前导零、同义环、乐观锁、越权危化与 OOD）
PYTHONPATH=src python3 -m lab_reagent_synonym.cli demo-dirty

# 回读持久化申领账本并导出原子 JSON 快照
PYTHONPATH=src python3 -m lab_reagent_synonym.cli inspect-journal --limit 10 --export-snapshot

# 仓储复核 -> 校准闭环演示（复核幂等、撤回、拟合发布、回查复现）
PYTHONPATH=src python3 -m lab_reagent_synonym.cli record-review --journal-id JRN-XXXX --sku-code 000412 --verdict CONFIRMED --reviewer warehouse
PYTHONPATH=src python3 -m lab_reagent_synonym.cli withdraw-review --review-id RVW-XXXX --reason "错拿货号"
PYTHONPATH=src python3 -m lab_reagent_synonym.cli fit-calibration --preview-only
PYTHONPATH=src python3 -m lab_reagent_synonym.cli fit-calibration --author qa
PYTHONPATH=src python3 -m lab_reagent_synonym.cli replay-journal --journal-id JRN-XXXX

# 启动 HTTP API 服务（默认端口 18322）
PYTHONPATH=src python3 -m lab_reagent_synonym.cli serve --host 0.0.0.0 --port 18322
```

### Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18322/healthz
curl -s http://127.0.0.1:18322/routes
```

## 目录结构

- `configs/`：`lexicon_policy.json`（纯度层级与危化管控规则）、`calibration_rules.json`（融合与温度校准参数）
- `docs/`：`SPEC.md`（数据契约与公式规格）、`DEPTH.md`（模块与陷阱登记）
- `sample_data/`：试剂目录种子、v1 词典基线、正常申领样例与脏边界样例
- `src/lab_reagent_synonym/`：7 个物理隔离业务子包与顶层 SQLite WAL 存储/编排/API/CLI
- `tests/`：7 个模块独立单测文件与 1 个端到端工作流测试文件
