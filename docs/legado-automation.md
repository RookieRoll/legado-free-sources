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
- 当前本地仓库为 shallow checkout（仅 `7546437...` 一个基础提交，且当前快照/默认清单与该提交一致），因此实际扫描到的非当前历史规则为 **0**；工具在完整历史仓库或后续提交中可恢复旧版非当前规则，并有完整历史临时 git 仓库与独立 `git clone --depth 1` 浅克隆夹具分别证明：完整历史可恢复 1 条旧规则并经同一过滤进入候选，浅克隆明确报告 `LOCAL_SHALLOW_HISTORY_NO_EARLIER_TRACKED_RULE_VERSIONS` 且不伪造历史。实际仓库断言只校验与本地历史的自身一致性，不假定本机一定浅克隆或恢复一定为 0。覆盖报告仍明确 `status=partial`、`partial_coverage=true`、`reference_history_metadata_total=110624`、`repo_reproducible_unique_rules`、`repo_recoverable_candidates`、`preserved_anomalies`、`actual_scope`、`tracked_history_recovery` 及缺失原因 `FROZEN_HISTORY_RULES_AND_CACHE_NOT_IN_REPOSITORY`（仓库外 110,624 条元数据对应的冻结逐候选规则与原始缓存未入库）；缺失项不伪造，`history-status` 保留为冻结数据诊断。

## 动态清单增长兼容

- `legado-full.yml` 的 plan 不再硬编码 `--expect-total 211 / --expect-eligible 195 / --expect-rejected 16`，按当前快照动态计算批次与拒绝。
- 测试固定回归使用 `tests/fixtures/legado-211-baseline.json`（原交付 211 快照副本）与 `tests/fixtures/legado-86-*`（默认清单副本）；当前仓库清单测试改为动态派生计数。`tests/test_legado_candidates.py` 覆盖“round1 211→249 单次实测发布 + round2 增长到 249 后零候选仍正常跑存量/发布/check_output 通过”的两轮增长回归及默认清单逐字节不变。
- 发布 `_report_markdown` 的拒绝数改为动态值；`check_output.py` 快照校验动态计数。

## 发布隔离、白名单与失败保护

- 所有验证 job 只读（`contents: read`、`persist-credentials: false`、无 secrets）；只有 `publish` job 拥有 `contents: write` 且仅 `main` + `schedule` + 全部准备/验证成功/正常跳过时运行，绑定 `environment: legado-automation-publish`。
- 发布前重新从固定快照 + 脱敏单次 results 计算合并结果；校验 gate/results 绑定、候选 manifest 重算绑定、无重复自动网络标签、非分组字段不变、报告脱敏；下载或校验缺失任一 `full-results.json / full-gate.json / candidate-manifest.json / export.json / meta.json` 立即 `PUBLISH_EXPECTED_ARTIFACT_MISSING` 拒绝更新，缺批导致 `full-results.json/full-gate.json` 缺失或失败时不会发布。
- base 绑定与 Git 版本冲突分离：主发布与 trial dry-run 均通过 `legado_automation.py snapshot-sha --base-dir .` 从受信任基线提交的原完整版快照计算文件 SHA256 并核对 `SHA256SUMS.txt`，将该文件摘要传给 `publish-prepare --expected-base-sha`；错误摘要（含误传 40 位 Git SHA）与篡改校验单均拒绝。Git commit SHA 单独作为 `publish-guard --base-sha` / `--remote-sha` 检查并发版本冲突。
- 默认 86 条产物齐全性：`legado_candidates.py verify-default-artifacts` 要求固定 7 个文件全部存在且 export/meta/sha/validation 一致，缺任何文件立即 `DEFAULT_ARTIFACT_SET_INCOMPLETE` 拒绝部分覆盖。完整发布产物集由 `legado_automation.py verify-full-artifacts` 独立校验 5 个文件齐全、快照校验和、报告非空脱敏与 README 标记，缺文件仍拒绝。
- `.gitignore` 仅放行 `reports/legado-full-report.json` 与 `reports/legado-full-report.md`（其余 `/reports/*` 继续忽略）。`publish-guard` 只校验 `git status --porcelain=v1 -uall` 得到的实际变更白名单：允许仅部分发布文件内容变化、首次未跟踪报告、零变化 `NO_CHANGES`；任何非白名单路径、重复项、错误分支或版本冲突仍拒绝。临时 git 仓库测试实际 `git status` 与提交选择（首次提交、仅报告部分变化提交、零变化跳过）。
- `publish-guard` 强制默认分支、远端 main SHA == base SHA（版本冲突/验证失败保留上次有效订阅）、固定文件白名单；工作流仅在非空 `CHANGED` 数组时写 `changed-files.txt`，避免空数组 `printf` 产生空行误触发；提交前再检查空数组/空首行。
- 写权限阶段只运行白名单拷贝、`publish-prepare/apply`、默认/完整产物校验、`check_output.py` 和离线单测；不调用 `discover/build/web_sources/run-emulator/retry/legado_full merge`，不执行任何外来书源规则。

## 试验分支只读真实候选路径（不发布、不使用合成结果）

- `ci/md3-automation-trial` 推送/手动触发 `.github/workflows/legado-automation-trial.yml`：只读权限，无 write/push/token/secrets/publish-apply。不再调用 `trial-simulate`，不使用合成结果替代真实路径。
- `plan` 默认以真实北京周六且 1 日（2027-05-01 03:17 Asia/Shanghai）生成含 `full/weekly_incremental/monthly_history` 的去重计划；该 5 分钟级 job 只执行 plan 与 `ScheduleTests` 调度检查，不再重复运行全套 `unittest discover`/`check_output.py`，全套离线测试与导出检查只在 `legado-full.yml` 执行一次。
- `prepare-candidates` 用仓库真实默认清单与 `recover-history` 产出周/月真实来源，经同一个 `merge-sources` + `prepare-snapshot --kind daily` 得到含来源记录的候选源制品 `legado-trial-candidates-...`；`full-validation` 仅一次调用同一个 `legado-full.yml` 官方引擎工作流（`-trial` 制品）实测存量 + 真实候选。
- `dry-run-publish` 下载真实引擎产物 `/trial` 与候选来源制品，执行同一 `publish-prepare`（单次实测分离存量/新增、仅 PASS 新增保留老异常）、`verify-default-artifacts` 默认 86 条齐全性校验、`verify-full-artifacts` 完整产物校验及 `publish-guard --trial`，确认 `publish_allowed=false / DRY_RUN_TRIAL_ONLY`；仅在临时目录生成并上传脱敏演练报告。

## 360 分钟预算与同提交同快照缺批补跑

- `legado-full.yml` 保持 `timeout-minutes: 360`（21,600 秒），在 job 起始记录 `FULL_JOB_STARTED_EPOCH`，由 `run-emulator-pilot.sh` 每批启动前按 `已耗时 + 该批最大超时 + 收尾预留` 计算剩余预算（预留默认 900 秒用于 canary 校验、聚合、报告与上传）；不足时不再启动新批，已通过的脱敏批次与 `full-progress.json`（含 `completed_batches` 与 `missing_batches`）仍通过 `if: always()` 上传，缺批不会生成完整的 `full-results.json/full-gate.json`，发布步骤据此拒绝。
- 同一工作流 `workflow_dispatch` / `workflow_call` 支持 `resume_run_id` + `resume_artifact`：下载前一次中断运行的 `legado-full` 脱敏制品，`legado_full.py resume-batches --expected-git-commit "$GITHUB_SHA"` 校验同一完整计划、同一快照 SHA256、同一 Git commit、同一 upstream commit 及每个批次的 `batch_id`/gate 归属；仅复用已验脱敏批次，缺失批次在新运行中继续执行，不重复整轮已验批次。伪造/错提交/错快照/错批次摘要、额外字段、错批文件均拒绝；批次门禁按新鲜 `verify_samples` 结果白名单重建，不原样转存旧门禁。`full-validation-context.json`、`full-resume.json`、`full-resume-metadata.json` 随制品保存。
- trial 与正式调用层的 `workflow_dispatch` 均新增只读 `resume_run_id` / `resume_artifact`（默认空；首次和原定时行为不变）：两项必须同为空白（首次/定时）或同时提供；最早 `plan` 步骤与被调 `legado-full.yml` 首个步骤在任何采集、制品下载、GitHub 元数据请求及重任务之前校验成对性、正十进制 run id 与按模式匹配的 `legado-full-<run_id>-<attempt>(-trial|-daily)` 制品名，缺一/空白/非法直接失败且被调下游 `always()` 步骤受校验成功约束。续跑时先只读查询 GitHub 运行/制品元数据并校验仓库、来源仓库、工作流路径、事件、分支、提交、运行及尝试、制品名称/归属与过期状态，隔离 trial（`legado-automation-trial.yml` / `ci/md3-automation-trial` / trial 制品名）、正式（`legado-automation.yml` / `main` / daily 制品名），拒绝 PR/fork/错来源/过期/错 commit 或错隔离制品；通过后仅下载前次可信候选来源，由 `legado_resume.py reuse-candidate` 校验 export/meta/source manifest/候选 manifest 摘要并重建完全相同的扩展快照与 manifest，不再调用 `recover-history`/`merge-sources`。手动续跑不能发布（publish 仍仅 `github.event_name == 'schedule'`）。

## 周任务增量与失败隔离优化

- 周任务主步骤改为 `tools/legado_weekly.py run`，不再把发现/build/web 混在同一段 shell：阶段为 `discover → build → release` 与独立的 `web_collect`，合并后执行 `web_verify → web_gate_merge`。脱敏进度写入 `automation-output/weekly-progress.json`（`status/started_at/finished_at/current_stage/active_stages/failed_stage/error_code/elapsed_sec/stages[].started_at/elapsed_sec/counts/summary`），任何阶段异常（含全部 GitHub 搜索查询失败 `SEARCH_QUERIES_FAILED`、任一必需清单通道整体失败 `WEB_CHANNEL_FAILED`）均保留进度/脱敏计数与错误码并失败；`legado-weekly-progress-<run>-<attempt>` 制品 `if: always()` 上传，失败也可定位到阶段，且失败周任务不生成候选制品、不进入合并/发布。
- `weekly-incremental` 与 `web_collect` 为两个有界并行通道（线程数受 `channel_workers` 限制）；`web`/`miao` 独立合集也按 `channel_workers` 有界并行。共享 `HostRateLimiter` 保证同一主机请求串行/最小间隔；`HostCircuitBreaker` 在连续 3 次网络异常后暂缓该主机 60 秒，冷却后放行半开探测，成功复位、再次失败重开，其他主机不受影响。
- 增量发现：按仓库上游版本（`pushed_at/updated_at/size/default_branch` 摘要）+ 192 小时有效期 + 完整提取内容复用近期仓库扫描；带 `failures` 或 `partial_reasons` 的扫描结果即使在 168h/192h TTL 内也拒绝复用并重扫，版本变化、过期或扫描缺失同样重验。完整重扫（`sources_found`/`no_sources_found`）删除旧仓库规则后即使 `files_ok=0` 也会原子落盘 `extracted_sources.json`，下游 build 不会读到已删除旧规则。**跨运行仅持久化脱敏规则级预筛结果**（`cache/verification/results.json`、`cache/web/attempts.jsonl`）；原始 `extracted_sources.json`、`repo_scans`、`tree_cache.json`、`github_search.json` 不进入跨运行白名单，恢复后缺少安全可复用数据时自动回退真实重扫。
- build/web 规则级预筛结果按规则摘要（忽略书源显示名/分组等外观字段）+ 验证配置摘要（超时、重试、同站间隔、内容门槛、熔断参数等）+ 192 小时有效期复用；过期、规则变化、配置变化、缓存缺失或解析异常均重验。**清单采集与规则预筛分离**：每周 `web_collect` 都重新请求 `web` 两组公开列表及 `miao` 动态目录（`web/miao-feeds.json` 与 `*-records.json` 仅为本轮中间产物，绝不从上周缓存直接复用；未实现条件请求，故每周均发出完整 GET），因此同一 URL 下新增/变化规则、动态目录增删链接都会在下一次周六进入本轮清单。公开合集候选 ID 绑定合集 URL、行号及源身份（bookSourceUrl/bookSourceName），同一行换站生成独立稳定 ID，已验证入库的旧格式 `web_` ID 原样保留，同站来源仍去重，规则级 attempts 缓存的候选 ID 相互隔离；重复候选 ID 在 `check_output` 与 `verify-default-artifacts` 中均拒绝。清单结果明确区分有效空数组（`outcome=empty`，计为成功）与请求失败/截断/解码失败/解析失败/非法结构（`request_failed/truncated/decode_error/parse_error/invalid_shape`）；单条 feed 失败只计数并保留其他成功 feed 的结果，下次运行必定重试，**任一必需通道整体失败**（`miao` 动态目录失败、或该通道所有已尝试 feed 均失败）时 `web_collect` 抛出 `WEB_CHANNEL_FAILED` 使周任务明确失败、禁止 `web_verify/web_gate_merge` 合并与候选制品上传；规则级预筛 attempts 仅对未变规则复用（168 小时仍可在 192 小时 TTL 内命中）；**暂时性网络/HTTP 失败、超时与 `host_deferred` 熔断延后结果不写入或复用预筛缓存**，下次运行必定重试，成功后再恢复规则级缓存。
- 缓存脱敏与顺序：验证结果缓存（`cache/verification/results.json`、`cache/web/attempts.jsonl`）仅保存白名单字段与脱敏预筛结果，剥离 `text/body/content/html/header(s)/cookie/loginUrl/login/凭据` 等原始规则/页面/凭据载荷，并去除 `bookSourceUrl/source_url` 顶层字段及证据/步骤 URL 中的用户名密码、查询参数和 fragment（保留原始章节 URL 的不可逆摘要用于章节去重检查）；读取旧缓存时重新脱敏，`attempts.jsonl` 复用时会重写清洗旧行；动态 feed/miao URL 不打印到日志（`web_sources.py` 仅打印序号/结果计数）。允许清单仅含 `cache/verification/results.json` 与 `cache/web/attempts.jsonl`，排除 `cache/discovery/*` 原始规则/扫描树/搜索元数据、`cache/probe`、`reports/`、`cache/web/review.json`、`*-feeds.json`、`*-records.json`、`*-cache-meta.json`、请求日志和原始页面。跨运行缓存 key 使用 `legado-weekly-safe-v2` 并绑定 `main` 定时任务（`github.ref == 'refs/heads/main'`）的 `github.ref_name`、工作流/工具文件 `hashFiles` 与本次 `run_id/run_attempt`；restore 仅用同分支、同 hash 前缀的 `restore-keys`，不跨分支且不恢复旧 v1 宽缓存；每次成功周任务仅在最终校验与候选制品上传成功后保存新的不可变 key，失败/半成品不保存缓存且不合并候选。缓存只复用离线预筛结果，不替代官方阅读实测，不降低任何筛选/发布标准。
- 周搜索超时/失败或 `web_collect` 必需通道整体失败不再跳过每日存量验证：`prepare-daily-candidates` 在 `plan` 成功时允许 `weekly-incremental`/`monthly-history` 为 `success|failure|skipped`，但只下载 `result == 'success'` 的完整制品；缺失或失败时按零候选合并为基线快照继续走同一 `full-validation`（单次官方引擎实测），半成品周制品不会进入候选。`weekly` 成功才保存/上传候选制品与缓存；发布仍仅 `schedule`，原 `publish` 门禁、默认 86 条独立保护、全量存量/网络分组、同日周月候选去重和 `legado-full.yml` 单一验证调用保持不变。缓存只复用离线预筛结果，不替代官方阅读实测，不降低任何筛选/发布标准。

## 本地离线验证

```sh
python -B -X utf8 -m unittest tests.test_legado_automation tests.test_legado_candidates tests.test_legado_full tests.test_legado_weekly -v
python -B -X utf8 tools/check_output.py
python -B -X utf8 tools/legado_candidates.py recover-history --base-dir . --base-snapshot dist/refresh-20261220/legado-free-text-sources.json --default-export dist/legado-free-text-sources.json --default-meta dist/legado-free-text-sources.meta.json --output-dir /tmp/legado-history-source --report /tmp/legado-history-recovery.json
```

## 无引擎轻量验证（现行生产标准，2026-12-25 业主确认）

> 本节记录业主 18:54-55 确认后的现行生产标准。上文关于官方阅读引擎、APK/模拟器分片、双样本“早期+晚期”（early+late）证据和 `legado-full.yml` 调用链的说明，以及仓库中已有的旧标准制品与证据，全部保留作为历史对照与审计依据；它们不再由生产日/周/月自动化自动触发。

- **生产自动化范围**：`.github/workflows/legado-automation.yml` 仍保持北京时间 03:17 单一入口、周六采集、每月 1 日历史复查、同来源合并去重与失败发布保护；每日验证改由 `tools/legado_light.py validate` 执行，全程仅用 Python 标准库 HTTP 与仓库既有声明式规则求值器，不依赖阅读引擎、APK、模拟器、JS 运行时或 LegadoParser，不执行任何不可信规则代码，也不再维护新旧两套生产双跑。`full-validation` 只验证基线存量、与周/月采集并行；`prepare-daily-candidates` 先去重，之后 `daily-candidates-validation --candidates-only` 只验证去重后的新增候选，避免重复实测。生产工作流移除全套离线慢测与旧 Shell/模拟器慢测，仅保留快速契约、输出与发布校验；任一存量/候选/必要制品缺失或失败均阻断发布。`.github/workflows/legado-full.yml` 与官方引擎试验流程只保留为历史对照，移除自动 push 触发，仅手动/历史调用。
- **抽检标准（取代首/中/末多章）**：对每个符合静态资格的源依次检查 **真实搜索（不接受发现页替代；缺 `searchUrl`/`ruleSearch.bookList` 能力的源显式为待复核，不记为通过）、必要详情、必要目录、随机一章有效正文**。随机章由计划日期派生的可信 `run_key=YYYYMMDD` 与源身份规则摘要确定性计算 `sha256(seed|source_key_sha256) mod chapter_count` 得到并写入证据，同一快照与种子可复现、不随运行漂移；正文只保存字数/哈希/分类等脱敏摘要，不保存正文。发布 `publish-prepare` 会按源身份/规则加本轮可信种子重新计算随机索引，校验抽样摘要与质量证据，拒绝同批索引调换或伪造通过；生产发布仅接受轻量结果。**抽样种子口径**：周预筛固定种子 `20261224` 仅用于候选入队元数据；当日/当轮执行使用计划日期种子，报告 `sampling_seed` 记录本轮实际执行种子，`prefilter_sampling_seed=20261224` 单独标明周预筛种子，两者不混用。**快照序列化口径**：快照写入、重算摘要、`SHA256SUMS.txt` 与发布清单统一使用带末尾换行 `\n` 的规范 JSON；发布保留原始文件字节/SHA-256 完整性校验与规范格式校验，可直接把实际发布输出及清单作为次日输入连续运行，无需手工修补换行或摘要。
- **候选入队与历史双样本边界**：入队预筛、候选验证和发布重建统一使用同一个 `prepare-snapshot` 预筛（不再分叉“只收新模式”参数）；合法历史“早期+晚期两章”证据仅允许进入候选队列，不得替代本轮轻量验证。所有历史独有、混合或当前格式候选都会在本轮重新执行轻量验证，只有本轮真实通过且网络可达才可发布；旧证据本身不产生通过结论，缺结果/漏验会被计数与索引校验拒绝。
- **动态/不可验证源**：含 JS、webView 或声明式求值器不支持规则的源**不执行不可信代码**；先做一次独立网络连通探测，抽检状态显式记为 `pending_review`（待复核），在网络可达/异常字段之外单独统计。待复核源保留在快照与结果明细中，不误记为通过、不直接删除；作为新增候选时本次不追加到完整版，但在丢弃明细与候选源制品中保留记录供人工复核。
- **网络与抽检分开**：结果分为 `network`（reachable/unreachable/unknown 与 网络可达/网络异常/未判定）和 `verification`（passed/failed/pending_review/not_run）两组字段；网络传输问题单列保留在网络异常/未判定，抽检失败不覆盖网络字段，网络可达也不等于抽检通过。规则拒绝（不符合静态资格的原 16 条）仍原样保留供复核，不参与网络标签。
- **边界与发布保护**：有界并发（默认 8 workers）、共享同站限速与熔断、快速超时（4s）与少量重试（最多 1 次）；单个源失败保留其他结果，内部异常显式标记 `internal_exception`，含内部异常的异常批次不得发布；验证器内部捕获返回的 `verifier_error`（包括搜索阶段错误被后续关键词/步骤掩盖的情况）同样标记为 `internal_exception` 并阻断发布，不覆盖其他源结果；DOM 遍历、文本提取与 HTML 序列化使用显式栈，深层 HTML 不触发递归上限；标准库解析器真正抛出解析断言（无法解析）且明确归因输入时记为 `unsupported/input_parse_error` 待复核，可容错解析的畸形标记仍走正常抽检流程（不通过按正常失败处理），真正内部异常仍显式标记 `internal_exception` 并阻断发布；`unknown`/未判定不得清除源原有自动网络分组，熔断 `host_deferred` 未实际发请求时只记网络未判定，不推断为网络异常。计划/结果/门禁绑定快照 SHA-256、计划的 SHA-256、git 提交、run id/attempt 与时间；缺结果、重复/缺失索引、错误批次归属、空或异常批次、门禁失败、错误 run/commit 绑定均 fail-closed 拒绝发布，写权限阶段仍只执行白名单拷贝、发布准备/应用与离线校验。周任务默认 86 条清单覆盖前按源身份核对原存量，缩水、等量替换、异常与待复核丢失均拒绝写入，原过滤规则不变；周发布准备对当轮预筛未通过/待复核/异常的原存量保留在默认清单中，但当前结果显式记为非通过并标记 `retained_existing`，不冒充当轮通过，也不进入当日新增候选队列；新增源必须有当轮通过证据，默认清单校验优先使用与导出绑定的 `reports/verified_sources.json`，缺失结果仍拦截；`prepare_release` 在调用 `select` 和构建结果字典前校验 `reports/verification_results.json` 的 candidate_id 唯一性，重复（无论顺序或状态）明确失败且不写出可发布产物（正常 build 输出按 candidate 字典生成，ID 唯一）；`verified_sources.json` 记录原基线身份摘要，保留项须命中基线且 meta/记录 ID、状态一致，发布入口 `verify-default-artifacts` 另以基线导出逐条核对，新增项不得冒标 `retained_existing`，旧标记不得放行已恢复通过项。日 1～3 分钟为网络实测目标，本机离线验证不代表联网耗时。
- **失败恢复边界**：旧的 `resume_run_id`/`resume_artifact` 生产续跑参数、元数据查询和前次制品下载已从 `legado-automation.yml` 显式停用，轻量失败制品不兼容旧官方引擎人工恢复；历史流程 `legado-full.yml`/`legado-automation-trial.yml` 保留原逻辑作对照。
- **脱敏**：轻量结果/报告只包含计数、原因码、抽样索引与不可逆摘要，不记录正文、原始规则、请求头/Cookie/Token 或带凭据/查询串的 URL；候选证据仍经既有 `sanitize_*` 与 artifact safety 检查。
- **离线定向验证入口**：`python -B -m unittest tests.test_legado_light -v`（211 条快照覆盖、真实求值器正反例与异常注入、日/周/月组合与生产命令契约、发布重算/防调换、默认存量身份保护、输出检查与旧标准历史预筛兼容），并配合 `tools/check_output.py` 与旧标准测试。
