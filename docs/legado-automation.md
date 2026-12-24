# Legado #303 自动更新候选（本地实现，禁止直接上线）

本候选在已确认自动更新方案之上补齐：周六新增候选经同版官方引擎实测后才可增入完整版、月度真实可复现历史复查、动态增长清单兼容、发布前默认产物完整性与写权限隔离。所有改动仅在原审批目录本地提交，未推送、未合并、未发布、未触发远端、未访问真实书源、未运行本机 Android。

## 调度（单一 03:17 北京时间入口）

`legado-automation.yml` 只保留一个 UTC cron `17 19 * * *`（北京时间次日 03:17）；`tools/legado_automation.py plan` 按 `Asia/Shanghai`（UTC+8）日历日生成并去重任务：

| 任务 | 触发条件 | 工作 | 权限 |
| --- | --- | --- | --- |
| `full` | 每天 | 复用 `legado-full.yml` 对在用完整版执行官方引擎全量验证（动态批次/清单长度，不硬编码 211/195） | `contents: read` |
| `weekly_incremental` | 北京周六 | GitHub 发现 + 公开合集/喵公子采集验证；默认 86 条清单独立更新；同时产出 `candidate-source/export.json,meta.json` | `contents: read` |
| `monthly_history` | 北京每月 1 日 | 以仓库可复现规则（完整版 + 默认清单）与保留异常建立实际复查队列，产出候选来源与部分覆盖报告 | `contents: read` |

同一天（如周六且为 1 日）只生成一份 plan、各任务同一 run 各执行一次。`sources.yml` 保持手动 `workflow_dispatch`、push/PR 校验及默认清单独立刷新/发布，不再保留独立 cron；`legado-pilot.yml` 未改。

## 周六新增候选 → 官方引擎隔离实测 → 完整版增入

- `weekly-incremental` 成功后，`weekly-candidate-validation` 复用 `legado-full.yml`（`workflow_call` 输入 `candidate_artifact / candidate_kind / artifact_suffix`）。
- `tools/legado_candidates.py prepare-snapshot` 从完整版快照与默认清单候选来源生成候选扩展快照：复用 `publication.select` 女频/非文字过滤、旧排除规则、同站择优，再加 `md3_pilot._eligible` 公共地址/文字入口/无凭据检查、已有完整站去重、双样本阅读证据门槛。清单不含凭据。
- 候选扩展快照经与日常完整版完全相同的官方引擎、双 APK 精确缓存、分批隔离/脱敏、canary 和严格门禁验证；制品名以 `-weekly` 后缀区分，仅上传脱敏结果/门禁/候选 manifest（不额外上传候选完整规则）。
- 发布时 `publish-prepare` 重算并绑定 manifest/候选快照哈希/results/gate；只有状态 `RAN`、`status=PASS`、`classification=OK`、`path_verified=true` 的新候选才被追加到完整版；未通过阅读候选明确记入 `READING_NOT_PASS` 等 dropout，不写入完整版；原完整版源全部保留（含 16 条规则拒绝与旧异常），非分组字段不变。

## 月度历史复查（实际入口 + 部分覆盖说明）

- 原 `D:\Study\legado-free-sources\reports\verification_results.json` 仅只读确认 110,624 条元数据（状态计数写入 `reports/history_metadata_baseline.json` 聚合基线），不复制/上传原始历史，不在工具中引用该本机路径。
- `monthly-history` 实际运行 `legado_candidates.py prepare-snapshot --kind history`：以仓库快照 + 默认 86 条中可复现规则为队列，保留异常计数，经与周候选相同的过滤/同站/无凭据/阅读证据门槛后，产出候选来源、脱敏 manifest 和 `monthly-history-status.json`。
- `monthly-history-validation` 复用同版官方引擎隔离验证扩展候选；只有阅读 PASS 才可增入完整版，失败/缺失项不伪造。
- 覆盖报告明确 `status=partial`、`partial_coverage=true`、`reference_history_metadata_total=110624`、`repo_reproducible_unique_rules`、`repo_recoverable_candidates`、`preserved_anomalies` 及缺失原因 `FROZEN_HISTORY_RULES_AND_CACHE_NOT_IN_REPOSITORY`（仓库外冻结逐候选规则与原始缓存未入库）；`history-status` 仍保留作为本机冻结数据诊断，但月度不再只输出该状态。

## 动态清单增长兼容

- `legado-full.yml` 的 plan 不再硬编码 `--expect-total 211 / --expect-eligible 195 / --expect-rejected 16`，按当前快照动态计算批次与拒绝。
- 测试固定回归使用 `tests/fixtures/legado-211-baseline.json`（原交付 211 快照副本）与 `tests/fixtures/legado-86-*`（默认清单副本）；当前仓库清单测试改为动态派生计数。`tests/test_legado_candidates.py` 覆盖“round1 211→248/249 增入 + round2 增长后 plan/发布/check_output 仍通过”的两轮增长回归及默认清单不变。
- 发布 `_report_markdown` 的拒绝数改为动态值；`check_output.py` 快照校验动态计数。

## 发布隔离、白名单与失败保护

- 所有验证 job 只读（`contents: read`、`persist-credentials: false`、无 secrets）；只有 `publish` job 拥有 `contents: write` 且仅 `main` + `schedule` + 全部验证成功/正常跳过时运行，绑定 `environment: legado-automation-publish`。
- 发布前重新从固定快照 + 脱敏 results 计算合并结果；校验 gate/results 绑定、候选 manifest 重算绑定、base SHA/校验和、无重复自动网络标签、非分组字段不变、报告脱敏。
- 默认 86 条产物齐全性：`legado_candidates.py verify-default-artifacts` 要求固定 7 个文件全部存在且 export/meta/sha/validation 一致，缺任何文件立即 `DEFAULT_ARTIFACT_SET_INCOMPLETE` 拒绝部分覆盖。
- `publish-guard` 强制默认分支、远端 main SHA == base SHA（版本冲突/缺批/验证失败保留上次有效订阅）、固定文件白名单、全量 5 文件完整；无变化返回 `NO_CHANGES` 正常跳过。工作流仅在非空 `CHANGED` 数组时写 `changed-files.txt`，避免空数组 `printf` 产生空行误触发；提交前再检查空数组/空首行。
- 写权限阶段只运行白名单拷贝、`publish-prepare/apply`、默认产物校验、`check_output.py` 和离线单测；不调用 `discover/build/web_sources/run-emulator/retry/legado_full merge`，不执行任何外来书源规则。

## 试验分支一次性只验证不发布

- `ci/md3-automation-trial` 推送/手动触发 `.github/workflows/legado-automation-trial.yml`：只读权限，无 write/push/token/secrets/publish-apply。
- 覆盖：① `plan` 合并调度 + `trial-simulate`（真实周六且 1 日同日去重、候选过滤→模拟官方引擎结果→仅 PASS 增入/失败丢弃→原异常保留→模拟发布准备→`publish-guard --trial` 只读不发布）；② 复用 `legado-full.yml` 端到端全量验证；③ `dry-run-publish` 私有临时目录实际 `publish-prepare` + `publish-guard --trial`。仅上传脱敏演练报告。

## 本地离线验证

```sh
python -B -X utf8 -m unittest tests.test_legado_automation tests.test_legado_candidates tests.test_legado_full -v
python -B -X utf8 tools/check_output.py
python -B -X utf8 tools/legado_automation.py trial-simulate --base-dir . --output /tmp/trial-simulation.json
```
