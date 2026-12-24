# Legado #303 自动更新候选（本地实现，禁止直接上线）

本候选延续已确认的自动更新方案，在现有全量验证、默认 86 条清单、发现和复查工具之上补齐调度、发布隔离与试跑入口。所有改动仅在原审批目录本地提交，未推送、未合并、未发布、未触发远端、未访问真实书源、未运行本机 Android。

## 调度（单一 03:17 北京时间入口）

`legado-automation.yml` 只保留一个 UTC cron `17 19 * * *`。该时刻对应北京时间**次日** 03:17，因此由 `tools/legado_automation.py plan` 先换算到 `Asia/Shanghai`（UTC+8，无夏令时），再按北京日历日生成任务并合并去重：

| 任务 | 触发条件（北京日历日） | 工作 | 权限 |
| --- | --- | --- | --- |
| `full` | 每天 | 调用可复用 `legado-full.yml`，对在用完整版 `dist/refresh-20261220/legado-free-text-sources.json` 执行官方引擎全量验证（10 批，双 APK 精确缓存，分批隔离/脱敏/严格门禁） | `contents: read` |
| `weekly_incremental` | 北京周六 | 多渠道增量搜索：GitHub 发现（`discover.py --refresh`）、公开合集与喵公子（`web_sources.py`，严格筛选与实测后仅合入合格候选） | `contents: read` |
| `monthly_history` | 北京每月 1 日 | 历史候选与失效源复查：`retry_sources.py` + `review_retry.py` 预检与执行入口；**当前历史冻结数据缺失时明确标记 blocked** | `contents: read` |

- 同一天（例如周六且为 1 日）只执行一个 plan，三个任务在同一 run 中各执行一次；`merge_due_tasks` 负责去重和稳定排序。
- 现有 `sources.yml` 移除独立 cron，仅保留 push/PR 校验和手动 `workflow_dispatch`，保留默认 86 条清单入口及独立刷新行为；周六只有 `legado-automation.yml` 做增量发现，避免重复发现与并发覆盖。
- `legado-pilot.yml` 的普通 0 外部 / 外部 3 例入口保持原样。

## 验证与发布隔离

- 所有验证 job（plan、full-validation、weekly-incremental、monthly-history）顶层和 job 级均为 `contents: read`，`persist-credentials: false`，不使用 secrets。
- 全量验证 job 复用 `legado-full.yml`（新增 `workflow_call`，原 `ci/md3-pilot-full` 推送和 `workflow_dispatch` 行为保留），只上传脱敏的 `full-results.json`/`full-gate.json` 等制品，不上传本地导入 JSON、规则或原始摘要。
- 独立 `publish` job 仅在北京时间定时、`refs/heads/main`、且 full-validation 成功、weekly 成功或跳过时运行；`permissions: contents: write` 只授予该 job，并绑定 `environment: legado-automation-publish` 供经理配置保护规则。
- 发布前在独立步骤重新从固定快照 + 脱敏 `full-results.json` 计算合并结果（`publish-prepare`），校验 `full-gate.json` 必须 `ok=true`、结果完整覆盖全部索引、base SHA 与校验和一致、无重复自动网络标签、非分组字段不变、报告脱敏。
- 发布白名单固定为：
  - `dist/refresh-20261220/legado-free-text-sources.json`
  - `dist/refresh-20261220/SHA256SUMS.txt`
  - `dist/refresh-20261220/README.md`
  - `reports/legado-full-report.json`
  - `reports/legado-full-report.md`
  - 周六默认清单只允许既有发布文件：`dist/legado-free-text-sources.json`、`dist/legado-free-text-sources.meta.json`、`SITES.md`、`reports/verified_sources.json`、`reports/verification_report.md`、`reports/export_validation.json`、`reports/public_feeds.json`
- `publish-guard` 强制：仅默认分支；`origin/main` 的远端 SHA 必须等于触发验证时的 base SHA，版本冲突立即失败并**保留上次有效订阅**；改动必须完整属于固定白名单；全量发布必须完整包含 5 个全量文件；不允许 force push。缺失批次/门禁失败/测试失败时 publish job 被跳过或失败，不产生提交。
- 完整版路径不变，发布时同步更新 `SHA256SUMS.txt`、`README.md` 自动状态段（幂等替换标记段）和脱敏报告 `reports/legado-full-report.{json,md}`；默认 86 条入口文件与全量完整版互不改写。

## 多渠道增量与新增门槛

- 周六复用现有工具：`discover.py --refresh`（GitHub 搜索、起始仓库 seeds、仓库树/tarball 提取）→ `build.py --refresh` → `prepare_release.py`（原有女频/非文字筛选、同站择优、阅读实测证据）→ `web_sources.py`（公开合集 + 喵公子采集与验证）。
- `tools/legado_automation.py web-candidates` 对 `cache/web/review.json` 重新套用 `publication.select`、`excluded`、`apply_filter`、单站 endpoint、早期+靠后章节双样本、不同正文摘要和不同正文 URL 等严格门槛，仅把合格候选 ID 交给现有 `web_sources.py --merge`；任何不满足条件的候选保留在拒绝列表。
- 全量完整版中的新增书源如要进入自动发布，仍应先补一轮真实 Android 阅读实测后的候选用例；本轮候选只自动更新现有完整版的网络分组和默认 86 条独立增量，不擅自把未经 Android 全量实测的新源写入完整版；该缺口在交付中标明为未验项。

## 每月历史复查与数据缺口

- `history-status` 检查 `retry_sources.py --prepare` / `review_retry.py` 所需的冻结数据：`reports/verification_results.json`、`cache/probe/*.bin`、`cache/discovery/extracted_sources.json`、`cache/retry-jobs-v3.json`、`cache/retry-results-v3.jsonl`、`cache/retry-home-v3.json`。
- 当前公开仓库只有聚合统计 `reports/retry_summary.json`、`reports/retry_expanded.json`、默认 86 条精简 `reports/verified_sources.json` 和 211 条快照，缺少上述逐候选冻结数据；`history-status` 因此输出 `status=blocked`、`blocked_reason=HISTORY_FROZEN_DATA_UNAVAILABLE`、`safe_to_mutate_subscription=false`，不伪造月度复查结果，也不改动订阅。
- 失效/在用源每天的全量验证已覆盖（网络异常标签与阅读状态分开，原 211 条异常全部保留供复核）；待经理提供冻结历史数据后，`monthly-history` job 才会执行现有复查工具，合并前仍需复核/发布门禁。

## 试验分支一次性只验证不发布

- 专用分支 `ci/md3-automation-trial` 推送或手动触发 `.github/workflows/legado-automation-trial.yml`：计划 → 复用只读 `legado-full.yml` 端到端全量验证 → 在私有临时目录执行 `publish-prepare` 和 `publish-guard --trial`（`publish_allowed=false`、`DRY_RUN_TRIAL_ONLY`）→ 仅上传脱敏计划和发布演练报告。
- 试验工作流无 `contents: write`、无 `git push`、无 `github.token`、无 `secrets.`、无 `publish-apply`，不会写入仓库或发布订阅；正式上线由经理另行核验保护规则、远端真实试跑与合并/推送。

## 本地离线验证

```sh
python -B -X utf8 -m unittest tests.test_legado_automation tests.test_legado_full -v
python -B -X utf8 tools/check_output.py
python -B -X utf8 tools/legado_automation.py plan --now-utc 2026-12-25T19:17:00Z --output /tmp/plan.json
```
