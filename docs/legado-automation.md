# Legado #303 自动更新候选（本地实现，禁止直接上线）

本候选在已确认自动更新方案之上补齐：同日周/月候选先合并去重后仅做一次官方引擎实测、只将阅读 PASS 的新候选增入完整版、月度可复现历史规则（含本地已跟踪 git 历史可恢复的非当前规则）复查、动态增长清单兼容、默认 86 条独立产物保护与只读真实试验路径。所有改动仅在原审批目录本地提交，未推送、未合并、未发布、未触发远端、未访问真实书源、未运行本机 Android。

## 调度（单一 03:17 北京时间入口）

`legado-automation.yml` 只保留一个 UTC cron `17 19 * * *`（北京时间次日 03:17）；`tools/legado_automation.py plan` 按 `Asia/Shanghai`（UTC+8）日历日生成并去重任务：

| 任务 | 触发条件 | 工作 | 权限 |
| --- | --- | --- | --- |
| `full` | 每天 | 每日一次官方引擎实测（存量 + 当日去重后的入选候选；零候选也正常跑存量） | `contents: read` |
| `weekly_incremental` | 北京周六 | GitHub 发现 + 公开合集/喵公子采集验证；默认 86 条清单独立更新；产出 `candidate-source/export.json,meta.json` | `contents: read` |
| `monthly_history` | 北京每月 1 日 | 恢复仓库已跟踪历史版本中的非当前规则并合入可复现队列，产出候选来源、恢复报告与部分覆盖报告 | `contents: read` |

同一天（如周六且为 1 日）只生成一份 plan、各任务同一 run 各执行一次。`sources.yml` 保持手动 `workflow_dispatch`、push/PR 校验及默认清单独立刷新/发布，不再保留独立 cron；`legado-pilot.yml` 未改。

## 同日周/月候选合并 → 单次官方引擎实测 → 发布分离存量与新增

- `legado-automation.yml` 不再有周/月两个独立 `legado-full.yml` 调用。新增 `prepare-daily-candidates`：按当日计划收集 `weekly` 与 `history` 候选来源，调用 `legado_candidates.py merge-sources` 合并；完全相同的规则行折叠并保留 `candidate_origins`（周/月来源，历史恢复另带 commit/path），同站不同规则保留给 `publication.select` 同站择优；输出一份 `legado-daily-candidates-<run>-<attempt>` 制品（`export.json/meta.json` + 脱敏来源摘要/预览 manifest）。
- 仅有 `full-validation` 一次调用 `legado-full.yml`（`candidate_kind: daily`, `artifact_suffix: -daily`）。`legado_candidates.py prepare-snapshot` 在完整版快照后追加筛选后的候选：复用 `publication.select` 女频/非文字过滤、旧排除规则、同站择优，再加 `md3_pilot._eligible` 公共地址/文字入口/无凭据检查、已有完整站去重、双样本阅读证据门槛。清单不含凭据；同一候选行只保留一次，存量与入选候选在同一次快照/同一次引擎调用中各实测一次。
- 零候选（普通日、候选全部已在存量、或候选全部被过滤）：`merge-sources` 输出空来源或 `prepare-snapshot` 得到 `candidate_count=0`，扩展快照等同完整版；仍照常执行一次存量官方引擎验证与发布流程，不因零候选跳过。
- 候选扩展快照经与日常完整版完全相同的官方引擎、双 APK 精确缓存、分批隔离/脱敏、canary 和严格门禁验证；仅上传脱敏结果/门禁/候选 manifest（不额外上传候选完整规则）。
- 发布时 `publish-prepare` 读取同一次 `-daily` 结果/门禁/manifest 与合并来源 `export.json/meta.json`，重算并绑定 manifest/候选快照哈希/results/gate；`validate_candidate_package` 校验门禁通过、索引完整（缺任一存量或候选结果立即拒绝更新）、manifest 来源记录一致。随后从同一次实测结果中分离：
  - 存量 0..base_len-1 条全部保留（含 16 条规则拒绝与旧异常），使用该次实测的存量结果；
  - 仅 `state=RAN,status=PASS,classification=OK,path_verified=true` 且网络可达的新候选按序追加；其余写入 `READING_NOT_PASS` 等 dropout，不进入完整版；
  - 输出 `tested_existing_count / tested_candidate_count / candidate_accepted_total / dropped_total` 与候选 `origins`，README 自动段记录本次实测存量/候选数；原完整版非分组字段不变，默认 86 条产物独立更新、不丢失。

## 月度历史复查（实际入口、git 历史恢复 + 部分覆盖说明）

- 原 `D:\Study\legado-free-sources\reports\verification_results.json` 仅只读确认 110,624 条元数据（状态计数写入 `reports/history_metadata_baseline.json` 聚合基线），不复制/上传原始历史，不在工具中引用该本机路径。
- `monthly-history` 新增 `legado_candidates.py recover-history`：使用本地 `git rev-list/show` 检查仓库已跟踪默认 `dist/legado-free-text-sources.json` + `.meta.json` 的历史版本，仅提取不在当前完整版/当前默认清单中的非当前规则（带 commit/path 来源），与当前默认规则合并后写入候选来源；不联网 fetch、不读取任何仓库外私有历史。
- 随后实际运行 `prepare-snapshot --kind history --history-recovery ...`：以完整版快照 + 当前默认 86 条 + 仓库可恢复历史规则为队列，保留异常计数，经与周候选相同的过滤/同站/无凭据/阅读证据门槛，产出候选来源、脱敏 manifest、恢复报告与 `monthly-history-status.json`；月度候选与周候选在当日同一 `prepare-daily-candidates` 合并去重，仅一次官方引擎实测。
- 当前本地仓库为 shallow checkout（仅 `7546437...` 一个基础提交，且当前快照/默认清单与该提交一致），因此实际扫描到的非当前历史规则为 **0**；工具在完整历史仓库或后续提交中可恢复旧版非当前规则，并有临时 git 仓库回归证明 1 条旧规则可经同一过滤进入候选。覆盖报告仍明确 `status=partial`、`partial_coverage=true`、`reference_history_metadata_total=110624`、`repo_reproducible_unique_rules`、`repo_recoverable_candidates`、`preserved_anomalies`、`actual_scope`、`tracked_history_recovery` 及缺失原因 `FROZEN_HISTORY_RULES_AND_CACHE_NOT_IN_REPOSITORY`（仓库外 110,624 条元数据对应的冻结逐候选规则与原始缓存未入库）；缺失项不伪造，`history-status` 保留为冻结数据诊断。

## 动态清单增长兼容

- `legado-full.yml` 的 plan 不再硬编码 `--expect-total 211 / --expect-eligible 195 / --expect-rejected 16`，按当前快照动态计算批次与拒绝。
- 测试固定回归使用 `tests/fixtures/legado-211-baseline.json`（原交付 211 快照副本）与 `tests/fixtures/legado-86-*`（默认清单副本）；当前仓库清单测试改为动态派生计数。`tests/test_legado_candidates.py` 覆盖“round1 211→249 单次实测发布 + round2 增长到 249 后零候选仍正常跑存量/发布/check_output 通过”的两轮增长回归及默认清单逐字节不变。
- 发布 `_report_markdown` 的拒绝数改为动态值；`check_output.py` 快照校验动态计数。

## 发布隔离、白名单与失败保护

- 所有验证 job 只读（`contents: read`、`persist-credentials: false`、无 secrets）；只有 `publish` job 拥有 `contents: write` 且仅 `main` + `schedule` + 全部准备/验证成功/正常跳过时运行，绑定 `environment: legado-automation-publish`。
- 发布前重新从固定快照 + 脱敏单次 results 计算合并结果；校验 gate/results 绑定、候选 manifest 重算绑定、base SHA/校验和、无重复自动网络标签、非分组字段不变、报告脱敏；下载或校验缺失任一 `full-results.json / full-gate.json / candidate-manifest.json / export.json / meta.json` 立即 `PUBLISH_EXPECTED_ARTIFACT_MISSING` 拒绝更新。
- 默认 86 条产物齐全性：`legado_candidates.py verify-default-artifacts` 要求固定 7 个文件全部存在且 export/meta/sha/validation 一致，缺任何文件立即 `DEFAULT_ARTIFACT_SET_INCOMPLETE` 拒绝部分覆盖。
- `publish-guard` 强制默认分支、远端 main SHA == base SHA（版本冲突/缺批/验证失败保留上次有效订阅）、固定文件白名单、全量 5 文件完整；无变化返回 `NO_CHANGES` 正常跳过。工作流仅在非空 `CHANGED` 数组时写 `changed-files.txt`，避免空数组 `printf` 产生空行误触发；提交前再检查空数组/空首行。
- 写权限阶段只运行白名单拷贝、`publish-prepare/apply`、默认产物校验、`check_output.py` 和离线单测；不调用 `discover/build/web_sources/run-emulator/retry/legado_full merge`，不执行任何外来书源规则。

## 试验分支只读真实候选路径（不发布、不使用合成结果）

- `ci/md3-automation-trial` 推送/手动触发 `.github/workflows/legado-automation-trial.yml`：只读权限，无 write/push/token/secrets/publish-apply。不再调用 `trial-simulate`，不使用合成结果替代真实路径。
- `plan` 默认以真实北京周六且 1 日（2027-05-01 03:17 Asia/Shanghai）生成含 `full/weekly_incremental/monthly_history` 的去重计划。
- `prepare-candidates` 用仓库真实默认清单与 `recover-history` 产出周/月真实来源，经同一个 `merge-sources` + `prepare-snapshot --kind daily` 得到含来源记录的候选源制品 `legado-trial-candidates-...`；`full-validation` 仅一次调用同一个 `legado-full.yml` 官方引擎工作流（`-trial` 制品）实测存量 + 真实候选。
- `dry-run-publish` 下载真实引擎产物 `/trial` 与候选来源制品，执行同一 `publish-prepare`（单次实测分离存量/新增、仅 PASS 新增保留老异常）、`verify-default-artifacts` 默认 86 条齐全性校验及 `publish-guard --trial`，确认 `publish_allowed=false / DRY_RUN_TRIAL_ONLY`；仅在临时目录生成并上传脱敏演练报告。

## 本地离线验证

```sh
python -B -X utf8 -m unittest tests.test_legado_automation tests.test_legado_candidates tests.test_legado_full -v
python -B -X utf8 tools/check_output.py
python -B -X utf8 tools/legado_candidates.py recover-history --base-dir . --base-snapshot dist/refresh-20261220/legado-free-text-sources.json --default-export dist/legado-free-text-sources.json --default-meta dist/legado-free-text-sources.meta.json --output-dir /tmp/legado-history-source --report /tmp/legado-history-recovery.json
```
