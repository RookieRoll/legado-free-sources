# Legado #303 周刷新与日全量分片并行（离线架构说明）

本文件说明在冻结前案提交 `e4e86e5` 之上的两组独立增量：
`f12f724`（周任务有界并发/定向预检/离线基准）与后续分片提交。

## 1. 回退开关（单任务）

- 全量模拟器分片：仓库变量 `LEGADO_SHARDING_ENABLED=0` 时只运行
  `.github/workflows/legado-full.yml` 中原有 `android-full` 单任务（单批串行/
  原缓存/原上传行为保留）；未设置或其它值时运行 `shard-plan → apk-prepare →
  android-shard × ≤5 → aggregate`。
- 周任务六片：仓库变量 `LEGADO_WEEKLY_SHARDS=1` 时 `--web-shards 1
  --verify-shards 1` 回退到单通道 `collect_all`/原站点线程模型；未设置时默认 6。
- 日存量/候选拆分：存量基线始终在 `plan` 后立即进入 base 全量验证，不再等待
  周/月准备；候选仅经合并去重后测试新增。若需临时恢复前案整条流水线，可将
  分支指回前案提交 `e4e86e5` 或 `LEGADO_SHARDING_ENABLED=0` 并保持周/月任务不
  产出候选制品；发布仍只走唯一 `publish` 作业与原有严格门槛。

## 2. 每日 03:17 冻结与拆分验证

- `legado_automation.py plan` 继续按北京时间每日一次生成 `run_key`；`legado-full.yml`
  的 `shard-plan` 生成 `full-plan.json`（`--balanced --history` 可选，缺历史按
  数量均衡）、`full-freeze-context.json`（kind `legado-full-freeze-context`，
  绑定 collection/git_commit/upstream_commit/snapshot_sha256/plan_sha256/
  run_id/run_attempt/frozen_at/batch_ids）与 `full-shards.json`。
- `legado_candidates.py prepare-snapshot --candidates-only` 让周/月合并候选以
  独立批次和局部全局索引 `0..M-1` 冻结，manifest 记录 `snapshot_mode=
  candidates_only` 与 `global_snapshot_index`；零新增 `candidate_count=0` 时
  工作流跳过候选验证，发布只合并已验证存量。
- `legado_candidates.validate_candidate_package` 按 `snapshot_mode` 重算独立候选
  快照、校验结果/门禁哈希；`legado_automation.prepare_publish_candidate` 在
  存量结果/门禁与候选包都存在时调用 `combine_candidate_results`：仅追加阅读
  PASS/OK/path_verified 且 network_verdict=网络可达 的新增候选，并按站点去重，
  保留全部存量条目（含旧异常）。
- 发布门禁额外核验 `gate.shards`（`legado_full.shard_gate_errors`）以及
  `gate.context` 的 snapshot/upstream/git_commit/run_id/run_attempt 绑定；缺片、
  错片、重复片、超时、隔离失败、APK 未验证均 `FULL_GATE_SHARDS_FAILED` 阻断，
  保留既有发布拒绝原因与默认保护。

## 3. 批次均衡、分片归属与单一 APK 对

- `legado_full.build_full_plan(..., batch_mode="balanced", duration_history=...)`
  用历史时长做 LPT 贪心均衡；缺历史回退单位计数；仍保持每批 ≤ batch_size、
  批次数与固定规划一致、批内按 `snapshot_index` 排序，`verify_plan_against_snapshot`
  对均衡计划做资格/拒绝覆盖与绑定校验。
- `build_shards(plan, max_shards=5)` 按批次超时从大到小分配到当前总耗时最少的
  分片，保证每一批恰好属于一个分片。`validate_shard_documents` 严格核验
  分片文档 schema/状态/超时/隔离/APK 摘要/plan/context/run 绑定/批次归属，
  任何缺失、重复或错归属拒绝汇总；`aggregate_full_results` 在 `shards+context`
  模式下仅在全部通过后产出 `full-results.json` 与带 `gate.shards` 的
  `full-gate.json`，集中一次 merge/report。
- `md3_apk_cache.py stage --manifest --key --upstream-commit` 生成
  `apk-pair-manifest.json`（两 APK SHA-256/大小/签名条目/apksigner 可用性与
  校验/构建来源 key 与上游提交）；`verify-pair` 在每个分片下载后核对 key、
  upstream commit、摘要、大小、签名并物化到 upstream，任何不符阻断该分片。
  `apk-prepare` 只构建/校验一次并上传单份 APK 对；`android-shard` 不再编译。
- `run-emulator-pilot.sh` 在 `FULL_SHARD_MODE=1` 时必须显式给出 `FULL_SHARD_ID`、
  `FULL_BATCHES` 以及 plan/context/apk-manifest 三个 SHA-256；只执行所属批次，
  保留原有隔离自检、canary 正/负控制、私有原始输出清理与脱敏证据；结束时只写
  脱敏 `full-shard.json`，不运行跨片 aggregate/merge，由 `aggregate` 作业在
  下载全部分片并核验后集中执行。

## 4. 周刷新：定向预检、六片采集与六片预筛

- 工作流前置改为定向离线测试（discover/weekly/public-feeds/export-check），
  刷新完成后只运行一次完整离线测试套件与 `check_output.py`；全量验证与发布
  仍各自保留独立离线/制品检查。
- 发现阶段按仓库小规模有界并发（默认 3，`--scan-workers` 可调 1 串行），每个
  仓库使用线程私有提取映射，主线程按原顺序提交缓存，共享每主机
  `HostRateLimiter`/`HostCircuitBreaker`；外层并发时内层 raw 并发降为 1，避免
  嵌套放大；单仓库异常隔离为显式 failed disposition，不丢覆盖。
- 采集阶段 `collect_all_sharded` 只解析一次 Miao 动态目录，将 Web/Miao feed
  按原顺序分片（周任务 6 片），共享有界信号量与每主机限速/熔断；分片间只保留
  `relay_payload` 脱敏审计/计数，记录与原始规则仅在本机合并后写入统一缓存，
  分片临时原始副本在合并后删除；合并按原始 feed 顺序校验不重不漏。
- 预筛阶段 `verify_new(..., shard_count=6)` 与
  `pipeline.build_outputs(..., verify_shards=6)` 按含别名的站点组做确定性分片，
  同站只在同一分片内去重/选择；共享 `HttpClient` 限速/熔断；完成后集中校验
  并以原子方式去重保存 `cache/verification/results.json` 与
  `cache/web/attempts.jsonl`（`legado_sharding.consolidate_*`）：脱敏、去掉
  临时失败/超期/重复行，命中不续期（`verified_at_epoch` 不更新）。
- 跨周仍只恢复两个脱敏预筛文件；搜索/目录每次刷新；规则、配置、schema 版本与
  192h 有效期不匹配、临时失败均重验。

## 5. 离线基准与限制

`tools/legado_weekly_benchmark.py` 用确定性本地假传输比较串行与有界并发发现/
采集、冷预筛与仅恢复两文件模拟 168h 热预筛；输出耗时、请求量、顺序、覆盖、
筛选结果一致性与缓存不续期检查。结果为小样本离线合成延迟测量，只用于验证
并发/缓存语义与相对趋势，不声称线上 GitHub Actions 目标已达标；线上效果需
经理另行实测。
