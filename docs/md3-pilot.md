# Legado Android 隔离小样（新引擎：LegadoTeam/legado，普通分支仅自建、外部试验分支 3 例）

本小样只用于 `#303` 自动更新的分阶段可执行候选验证，独立于现有
`Verify and refresh sources` 工作流。`sources.yml`、`main`、订阅、定时发布及发布写权限均未修改。
本轮引擎由原 `HapeLee/legado-with-MD3` 切换为 **`LegadoTeam/legado`**，旧引擎的构建/运行结果
不再作为新引擎的实测依据，仅保留旧交付证据用于审计。

## 新引擎版本依据与构建核对

- 上游固定为 `LegadoTeam/legado` 的 master 提交
  `8cd66ced42bb8452ae811859b49bcd8c62be4049`（已用 `git ls-remote` 核对 master HEAD 与锁定值一致）。
- 构建入口：JDK 21、Gradle wrapper 8.14.4、任务 `:app:assembleAppDebug` 与
  `:app:assembleAppDebugAndroidTest`（见上游 `app/build.gradle` 与
  `.github/workflows/source-browser-test.yml`）。工作流按上游同一调试构建方式传入
  `--init-script .github/scripts/source-browser-test.init.gradle`：固定上游的该脚本只为
  debug 变体把 minSdk 提到 26（未压缩 HtmlUnit 含 `java.lang.invoke.MethodHandle` 调用，
  默认 minSdk 23 的 D8 不兼容），不修改上游源码或生产 `minSdk=23` 配置。
- Android 配置：`compileSdk=36`、`targetSdk=36`、`minSdk=23`、AGP 8.13.2、Kotlin 2.4.21；
  flavor 维度 `mode` 下仅 `app`，调试变体为 `app` + `debug`。
- 包名/命名空间：`namespace=io.legado.app`，`applicationId=com.legado.app`，debug 后缀
  `.debug`，实际目标包名为 **`com.legado.app.debug`**；设备摘要目录为
  `/sdcard/Android/data/com.legado.app.debug/files`。
- 测试框架：JUnit 4 + `AndroidJUnit4`，instrumentation runner 为
  `androidx.test.runner.AndroidJUnitRunner`（测试 APK 由 `assembleAppDebugAndroidTest` 产出）。
- 已移除旧 MD3 fork 专属适配：`scripts/prepare-ui-forks.py`、`settings.gradle` 的
  `maven.aliyun.com` 清理、递归 submodule 检查/`upstream-submodules.txt`、`appCore` 变体及
  `io.legato.kazusa.debug` 包名；观测补丁仅针对新引擎 `8cd66ced...` 的真实文件路径重放。
- 调试 APK 成对缓存（在现有 Gradle 缓存之外）：
  - 缓存键为 `md3-apk-pair-v1-<sha256>`，只由固定上游完整提交、`upstream-observation.patch`、
    `LegadoPilotInstrumentedTest.kt`、固定提交内全部 `.gradle`/`gradle.properties`/
    `gradle/libs.versions.toml`/wrapper 配置/`app/google-services.json` 的摘要，以及 JDK 21、
    android-36、build-tools 36.0.0、Gradle 任务与参数精确计算；**不读取** `dist/`、`SITES.md`
    或书源清单，书源变化不会使缓存失效。
  - 仅使用精确 `key` 恢复两个固定路径 `pilot-apk-cache/app-debug.apk` 与
    `pilot-apk-cache/app-debug-androidTest.apk`，不配置 `restore-keys`，不做宽泛回退；恢复步骤
    异常不阻断后续重建。
  - 恢复后校验两包均存在、非空、ZIP 完整、含 `AndroidManifest.xml` 与 `.dex`，全部有效才把固定
    文件名副本放回上游调试输出目录并跳过 Gradle 编译；未命中、缺失、损坏、解压异常或校验失败
    一律清理临时目录并重新编译。
  - 编译成功后仅当主 APK 与测试 APK 各恰好一个且均校验通过，才复制这两个文件到缓存目录并由
    精确同键保存；保存步骤仅在本次确实重建且此前步骤成功时执行，保存异常不阻断本轮模拟器验证。
    缓存目录不接收日志、密钥、书源、计划或 `pilot-output` 制品；每轮仍由既有模拟器脚本安装两包
    并执行零外部自建 5 例与观测门禁，不因命中而跳过设备验证。
- 外部抽样严格按分支区分：工作流只监听 push 到普通分支 `ci/md3-pilot` 与专用临时分支
  `ci/md3-pilot-external`；`SAMPLE_COUNT` 仅由
  `github.ref == 'refs/heads/ci/md3-pilot-external'` 决定。普通分支固定为 `0`，只运行自建样例；
  外部试验分支固定为 `3`，即现有脚本允许的 `0..3` 上限、按 static/JS/WebView 分层优先选取的
  3 条受控样本（固定种子 `20261224` 保留原 `sample_1`，新增 `sample_2`、`sample_3`）。
  不使用 `workflow_dispatch`、输入参数或 secrets；脚本中原有外部抽样代码的门禁保持
  fail-closed，未到外部分支前不可达。

## 触发与启用方式

- 推送到 `ci/md3-pilot`：普通临时分支自测触发，固定 `SAMPLE_COUNT=0`，运行 5 个原版自建用例
  和 1 个路径观测回归用例，**不访问任何外部书源**。观测回归必须在设备上实际执行且通过，
  其结果写入自建摘要的 `observation_guard` 门禁；缺失、未执行或失败时 `verify-self` 直接拒绝。
- 推送到 `ci/md3-pilot-external`：仅用于独立审查通过后的外部试验，同一完整提交、同一工作流，
  固定 `SAMPLE_COUNT=3`；仍先通过同一自建 5 例与 `observation_guard`，再在外部隔离、代理清理、
  canary 与脱敏门禁全部通过后执行 3 条受控真实书源抽样。普通分支始终仍为 0 外部。
- 工作流只监听上述两个分支的 `push`，不监听 `main`、PR 或定时触发；顶部和 job 权限均为
  `contents: read`，checkout 均 `persist-credentials: false`，不使用 secrets 或写凭据。
- 工作流核对实际 `HEAD` 为 pinned 提交后，应用 `ci/md3-pilot/upstream-observation.patch`
  （仅测试观测点），再复制 `ci/md3-pilot/LegadoPilotInstrumentedTest.kt`；补丁不改变固定上游
  提交，每次 CI 可审计地重放。运行器为标准 `ubuntu-latest` + KVM + Android 16
  `android-36;google_apis;x86_64` 模拟器（与上游 source-browser-test 环境一致）。

本机没有安装 Android SDK、模拟器或真机，不能在本机执行 Android 用例；本机离线验证命令：

```sh
python -B -m unittest discover -s tests -v
python -B tools/check_output.py
python -B tools/md3_pilot.py select \
  --snapshot dist/refresh-20261220/legado-free-text-sources.json \
  --count 0 --seed 20261224 --output /tmp/md3-pilot-samples.json
```

## 全量验证专用入口（固定快照 211 条）

普通入口 `legado-pilot.yml` 的 `ci/md3-pilot`（0 外部）与 `ci/md3-pilot-external`（3 外部）
保持不变；全量候选使用独立工作流 `.github/workflows/legado-full.yml`，只监听
`push` 到专用临时分支 `ci/md3-pilot-full`，并可在该分支上用 `workflow_dispatch` 的可选
`batch_ids`（严格 `batch_001` 形式、逗号分隔、逐项校验属于计划）补跑中断批次。工作流只保留
`contents: read`，不使用 secrets、写权限、PR 或定时触发；`SAMPLE_COUNT=0`、
`FULL_VALIDATION=1`，仍运行原有自建 6 例（5 原版 + observation_guard）门禁，再切到外部
隔离策略执行全量批次。全量专用入口不复用 `LegadoPilotSampleInstrumentedTest` 的 1..3 限制，
而是新增 `LegadoPilotFullBatchInstrumentedTest`，要求 `md3Mode=full`、`md3BatchId=batch_NNN`、
`md3ExpectedSamples` 在 `1..50` 内，并继续执行同样的代理/canary/权限策略检查。

- **计划与快照绑定**：`tools/legado_full.py plan` 只读固定快照
  `dist/refresh-20261220/legado-free-text-sources.json`（211 条，SHA-256
  `44fa72a52cea5e3a0fce7751111b6e117510afdddccb8936bb0a6a3d8093b78e`），按快照原顺序
  对 195 条合格源确定分批，默认每批 20 条，共 10 批（末批 15 条）；每批 `sample_1..n`
  绑定唯一 `snapshot_index`，批超时按 `90 * n + 120` 秒计算（单源仍为 90 秒上限）。
  计划制品 `full-plan.json` 只含快照哈希、索引、入口/模式、批次 ID、超时与非敏感拒绝原因码，
  不含 URL/名称/规则/凭据；`verify-plan` 从快照重建并逐字比对，计划被篡改或快照变化即失败。
- **官方默认 CookieJar 兼容（仅设备计划副本）**：固定上游 `BookSource.kt:57`
  `enabledCookieJar` 字段默认值为 `true`，快照中 13 条合格源缺省该字段（索引
  2/23/30/46/47/49/94/121/134/154/169/197/207，分布在 8 个批次，首批索引 2），若原样推入
  设备会被 `hasCredentialConfig` 误拒。`batch_samples_for` 仅在**设备计划深拷贝**中对缺省字段
  显式写入 `enabledCookieJar=false`；显式 `true` 仍由资格门禁以 `CREDENTIALS_COOKIE_JAR`
  拒绝，显式 `false` 保留，原快照对象/文件与本地合并导入 JSON 均不新增或改写该字段，设备
  副本逐批覆盖全部 195 条且原数据未变。
- **资格核实（195 合格 / 16 拒绝）**：211 条中 195 条符合现有白名单、启用/文字类型、入口
  可解析且模式无歧义规则；16 条被拒绝且逐条给出非敏感原因码：14 条凭据类
  （`CREDENTIALS_HEADER_UNPARSEABLE` ×9、`CREDENTIALS_LOGIN_UI` ×2、
  `CREDENTIALS_LOGIN_JS` ×1、`CREDENTIALS_LOGIN_CHECK_JS` ×2，索引 6/21/26/36/63/112/140/
  141/149/155/156/162/164/178）、1 条入口 URL 选项畸形
  （索引 15 `ENTRY_URL_OPTIONS_MALFORMED`）、1 条规则歧义
  （索引 118 `AMBIGUOUS_RULE_TOC`）。拒绝源不运行、不追加网络分组，不放松任何安全限制。
- **一次构建、一次模拟器内分批执行**：全量工作流复用与普通入口相同的精确 APK 缓存键
  （补丁/测试源码在摘要内，无 `restore-keys`），只构建/恢复一次 APK 对、启动一次模拟器。
  模拟器脚本在外部隔离策略、代理清空、调试日志抑制和 canary 正对照全部通过后，先将所选批次
  ID 一次性预读入 Bash 数组再遍历（`local -a full_batch_ids=()` + `for`），避免循环内
  `adb shell` 继承 stdin 吞掉 here-string 中后续批号；随后按计划逐批：
  `batch-plan` 生成脱敏批次计划到私有临时目录，`batch-samples` 直接从快照生成仅当前批次的
  设备计划到 `$RUNNER_TEMP/.../private`，立即 push 并由设备端 `loadSamples()` 读取后删除；
  每批运行前重新校验代理、日志属性、iptables/ip6tables 规则、canary 存活与命中基线，运行后
  再次校验 canary 命中恰好等于基线，任何非法命中/回退/监听器异常立即失败关闭；批次命令
  超时由计划中的 `90*n+120` 秒控制（job 上限 360 分钟）。普通入口的 0/3 路径与阶段顺序不变。
- **脱敏摘要与批次绑定**：每个批次设备摘要仍经 `verify-batch` 完整白名单校验后按白名单重建，
  新增顶层 `batch_id` 与可信批次计划、`sample_1..n`、入口/模式逐项绑定；原始设备摘要只进入
  私有临时目录，验证失败、内容/凭据字段泄漏、批次串换、缺失或 instrumentation 非零退出均不
  安装该批脱敏摘要，也不进入上传目录。每批通过后在 `pilot-output/full-batches/` 保存脱敏摘要
  （`full-batch-batch_NNN.json` 与 `.gate.json`），并更新脱敏 `full-progress.json`（已完成/
  缺失/无效批次、下一批、当前/失败批次、剩余索引）；`full-progress.json` 不含书源或内容。
- **聚合与本地合并入口**：脚本仅在所有选中批次均验证通过后运行 `legado_full.py aggregate`，
  严格校验每批 `batch_id`、计划绑定、索引唯一且覆盖 0..210、拒绝原因与快照一致，缺失/无效
  批次直接失败且不产出 `full-results.json`。随后在私有临时目录生成一次本地导入 JSON 并立即
  删除，只把不含书源/URL/规则的 `full-report.json`/`full-report.md` 放进上传目录。本地合并命令：
  ```sh
  python -B tools/legado_full.py merge \
    --snapshot dist/refresh-20261220/legado-free-text-sources.json \
    --results full-results.json \
    --import-output local/legado-free-text-sources.merged.json \
    --report-json local/full-report.json \
    --report-md local/full-report.md
  ```
  `merge` 保留 211 条全部原字段与已有 `bookSourceGroup`，仅对有明确网络证据的已运行源追加：
  成功阅读 `READING_OK` / `CONTENT_QUALITY_LOW` → `网络可达`；真实 2xx 空搜索或真实 2xx
  结果后阅读失败（含 `SEARCH_EMPTY_AFTER_RETRY`、`CONTENT_EMPTY`、`TOC_TOO_SHORT`、
  `RULE_ERROR` 等）→ `网络可达`（报告单列阅读失败数，不改写阅读状态字段）；403/其它明确
  非 2xx（`SEARCH_HTTP_ERROR`）、拦截（`SEARCH_INTERCEPTED` 含 ACCESS_DENIED 403）、
  限流（`SEARCH_RATE_LIMITED`）、明确网络错误（`TIMEOUT`/`DNS_ERROR`/`TLS_ERROR`/
  `CONNECT_ERROR`/`NETWORK_ERROR` 或 `NO_RESPONSE` 的明确网络 `error_kind`）→ `网络异常`。
  未测/环境失败/状态未知/诊断缺失或复测不完整（`PATH_UNVERIFIED`、`CANCELLED`、
  `ENGINE_ERROR_*`、`SEARCH_DIAGNOSTIC_MISSING/INCOMPLETE`、`SEARCH_STATUS_UNKNOWN`、
  状态未知的 `RESULTS`、explore 无诊断失败等）不推定，`network_verdict=null` 并在报告按
  索引和原因码单列；规则拒绝的 16 条不参与网络分组且原文完全不变。导入 JSON 含完整书源
  规则，只保留在本机，不进入 CI 制品或日志。
- **中断补跑**：计划、批次 ID、`batch_001..batch_010` 与 `full-progress.json` 给出中断定位；
  本地/模拟器脚本支持 `FULL_BATCHES=batch_007`（或逗号分隔）只生成并执行指定批次，工作流
  专用入口的可选 `batch_ids` 同样只运行指定批次。补跑批次产出仍为脱敏 `full-batch-*.json`；
  本地将各次运行/工件中的脱敏批次摘要汇总到同一目录后再次 `aggregate`，缺失批次未补齐前
  `aggregate` 保持失败关闭，不使用未验证摘要拼装最终结果。
- **默认分支无 `workflow_dispatch` 时的补跑预案**：若仓库默认分支未包含
  `legado-full.yml` 而导致临时分支上的 `workflow_dispatch` 不可用，**不合并到 `main`、
  不改发布工作流、不使用 secrets/写权限**；预案是不依赖 dispatch 的两条路径：
  1. 下载上次运行制品，按 `full-progress.json` 的 `failed_batch_id`/`next_batch_id`/
     `missing_batches`/`missing_snapshot_indices` 定位中断批次，保留已通过门禁的脱敏
     `full-batches/full-batch-*.json`；在专用分支 `ci/md3-pilot-full` 重新 push 同一完整提交，
     由确定性计划重跑全部 10 批（结果仍经逐批白名单门禁与 canary/隔离校验，不影响发布）。
  2. 需单批补跑时，由维护者在批准的 KVM/模拟器执行环境直接运行同一完整提交的
     `ci/md3-pilot/run-emulator-pilot.sh`（同一 `full-plan.json`、`FULL_VALIDATION=1`、
     `FULL_BATCHES=batch_NNN`），把产出的脱敏批次摘要与上次制品汇总后本地 `aggregate`/`merge`。
  补跑沿用同一隔离、canary、90 秒单源超时、失败关闭与脱敏门禁；未补齐全部批次前不生成最终
  `full-results.json` 与本地导入 JSON。

## 受控书源选择与计划绑定

- 快照只读使用 `dist/refresh-20261220/legado-free-text-sources.json`（211 条，只读不写回），
  按静态/JS/WebView 分层、固定种子 `20261224` 稳定选取最多 3 条，优先每层各一条；普通分支
  固定 `--count 0 --strict`，不加载任何外部样本；外部试验分支固定 `--count 3 --strict`，
  从 195 条合格源中选中 3 条：`sample_1`（`static`/`search`）、`sample_2`（`js`/`search`）、
  `sample_3`（`webview`/`search`），`sample-plan.json` 仅含这 3 例；固定种子保留原 `sample_1`。
  含规则的设备计划 `pilot-samples.json` 仅用于推入模拟器，普通分支不产生也不推送。
- 仅接受启用、文字类型、HTTP(S)、`bookSourceUrl`/入口 URL/规则 URL 均为公开字面量地址的
  书源；拒绝 localhost、`.local/.internal/.home.arpa/.lan/.corp/.intranet/.test/.invalid/
  .example/.onion`、私网、回环、链路本地、CGNAT、保留/组播及其他非全局 IP 字面量。
- 拒绝含凭据或代理配置的书源：`loginUrl`/`loginUi`/`loginJs`/`loginCheckJs` 非空、
  `enabledCookieJar=true`、请求头 JSON 含 `Authorization`/`Cookie`/`Proxy-Authorization`/
  `X-Api-Key`/`Token`/`Proxy` 等敏感键；模拟器为全新环境且系统代理被清空并校验。
- 计划按实际入口绑定：`search`（有效 `searchUrl` + `ruleSearch.bookList`）或 `explore`
  （首个非空发现菜单 URL + `ruleExplore`/`ruleSearch.bookList`）。**计划模式**由书源入口
  与下游阶段配置特征判定：有效 JSON URL 选项 `webView=true` 为 `webview`；规则含
  `@js:`/`<js>`/JS 专用字段或非简单模板表达式为 `js`；否则 `static`。`{{key}}`/`{{page}}`/
  `{{chapter.title}}` 等普通 Legado 占位符按参数替换处理，不单独计作 JS 规则路径；优先级
  `webview > js > static`。无法证明或 URL 选项损坏的书源不进入计划。
- 设备端完整计划 `pilot-output/pilot-samples.json` 含书源规则，**仅用于推送到模拟器**；
  推入后立即从 runner 工作区删除，外部运行结束后从设备删除；上传制品中的
  `sample-plan.json` 只含 `schema_version/selected/seed/snapshot_sha256` 与
  `[{id, mode, entry}]`，不含 URL、名称或规则正文。
- 计划只是预期；**实际执行证据**只来自固定上游真实代码路径上的最小观测点（见下节）。
  设备端记录 `planned_entry/planned_mode`、实际调用入口、实际观察到的模式
  `observed_modes`、`verification/path_verified` 与阶段。实际入口、实际模式必须与计划一致，
  且计划模式必须来自本样本实际观察到的模式；未观察到、分支未执行、提前失败、模式不一致或
  其他样本的迟到事件串入，均标为 `UNVERIFIED`（成功但未验证时分类 `PATH_UNVERIFIED`），
  不得把配置猜测当成已验证执行路径。

## 原生调用链、实际执行观测与正文质量

测试源码在 `ci/md3-pilot/LegadoPilotInstrumentedTest.kt`，包含两个独立类：

- `LegadoPilotInstrumentedTest`：5 个原版自建用例（静态/JS/WebView 正例 + 空正文/空搜索负例）
  加 1 个路径观测回归用例（配置有 JS 但分支未执行、提前失败、上一示例事件串入、
  有效 token 观察与无活动样本时的惰性）。回归用例用 `try/catch` 记录自身是否实际执行、是否通过，
  在摘要顶层写入 `observation_guard: {executed, passed}`；它不增加、也不替代原版 5 例，
  `verify-self` 仍严格校验 5 个自建用例并要求该 guard 两个值都为 true，缺失/失败/非布尔伪造
  均阻断抽样。只使用进程内 `127.0.0.1` 假服务，不加载抽样计划。
- `LegadoPilotSampleInstrumentedTest`：仅外部受控抽样，必须收到 `md3Mode=external`、
  `md3NetworkPolicyVerified=true`、预期抽样数和宿主 canary 参数才启动，不启动本地假服务。
  普通分支 `SAMPLE_COUNT=0` 不进入该路径；外部试验分支 `SAMPLE_COUNT=3` 才在自建门禁通过后
  执行 3 例。

实际执行入口保持新引擎原生调用链：

```text
WebBook.searchBookAwait / WebBook.exploreBookAwait
  → 搜索/发现列表解析
  → WebBook.getBookInfoAwait（详情）
  → WebBook.getChapterListAwait（目录）
  → WebBook.getContentAwait(needSave = false)（正文）
```

### 固定上游的最小可审计观测点

`ci/md3-pilot/upstream-observation.patch` 针对 `8cd66ced...` 只新增 `PilotProbe.kt`、可选
`pilotSource` 入参、简单占位符判定，并在新引擎实际执行调用点插入最小观测调用：

- JS 求值：`AnalyzeRule.evalJS` 的 `script.eval(scope, coroutineContext)` 成功后、
  `AnalyzeUrl.evalJS` 的 `RhinoScriptEngine.eval(jsStr, scope, coroutineContext)` 成功后、
  `BaseSource.evalJS` 的 `RhinoScriptEngine.eval(jsStr, scope)` 成功后记录 `js`。编译失败或
  求值抛异常时不记录；JS 对象在构造时按 source 对象身份捕获当前样本 token。`{{key}}`/
  `{{page}}`/`{{chapter.title}}` 等普通占位符在上游也会经过 JS 引擎做变量替换，但对应调用点
  传入 `fromTemplate = true` 且简单占位符不记作 JS 规则路径；显式 `@js:`/`<js>`、非简单模板
  表达式、URL 选项 `js`/`bodyJs` 与 JS 规则字段仍正常记录。
- WebView 执行：`BackstageWebView` 在真实 `view.evaluateJavascript(...)`（`result` 初始化）、
  `webView.evaluateJavascript(jsStr)`（`EvalJsRunnable`）或
  `webView.loadUrl("javascript:...")`（`SnifferWebClient.LoadJsRunnable`）调用返回后记录
  `webview`；`AnalyzeRule`、`AnalyzeUrl` 与 `JsExtensions` 在构造 `BackstageWebView` 时传入
  `pilotSource`。仅创建/开始加载 WebView 不足以证明，必须进入上述实际 JS 执行调用点。
- `PilotProbe` 只接收不透明 `Long` 样本 token 与模式名；**不接受也不记录脚本、URL、正文、
  响应内容或求值结果**。每个样本 `beginSample` 生成唯一 token 并封存旧 token，
  `finishSample` 只返回该 token 观察到的模式；观测对象按样本的 source 对象身份绑定，
  旧样本的异步 WebView/JS 回调即使迟到，也携带旧 source 对象/旧 token 而被丢弃，不会串入新样本。
  无活动样本时所有观测点均为惰性 no-op。
- `PathTracker` 不再从阶段配置或 URL 特征推断模式：有实际执行阶段但无 JS/WebView 观测时为
  `static`；计划为 `js`/`webview` 但未观察到对应钩子时路径不通过；实际模式优先级仍为
  `webview > js > static`。失败样本保留失败分类便于诊断，但无实际执行证明时
  `verification=UNVERIFIED`、`path_verified=false`，不计为已验证成功。

### 官方搜索响应诊断与限次复测

- 观测补丁在固定上游 `WebBook.searchBookAwait` 实际取得 `StrResponse` 的位置调用
  `PilotProbe.recordSearchResponse(pilotToken, if (res.pilotStatusKnown) res.code() else null,
  res.body)`；响应获取抛异常时在两条 `throw throwable` 路径调用
  `PilotProbe.recordSearchFailure(pilotToken, throwable)` 后原样抛出。`pilotToken` 按活动样本的
  source 对象身份捕获，无活动样本或迟到事件为惰性 no-op。
- 真实 HTTP 状态来源可审计：`StrResponse.pilotStatusKnown` 默认 `false`；只有 OkHttp 真实响应
  `newCallStrResponse` 标记 `true`，`AnalyzeUrl` 从中派生的 XML/`bodyJs` 响应保留该标记；由
  `BackstageWebView.buildStrResponse`（含其合成的 302/200 重定向对）或 `StrResponse(url, body)`
  合成 200 的响应明确标记 `false`。因此 WebView/POST/合成响应不会被当作真实 2xx，`http_status`
  为 `null` 且 `http_status_known=false`（状态未知），不会误报 HTTP 错误，也不会阻止已正常解析
  出的结果继续阅读（`RESULTS`）。
- `PilotProbe` 仅在内存中瞬时计算并记录：`http_status_known` 与 `http_status`（仅真实响应为
  HTTP 状态码，状态未知或无响应时均为 `null`/`false`）；`response_length_bytes`
  （解码后响应正文的 UTF-8 字节数，单位由同字段 `response_length_unit: "utf8_bytes"` 明示）；
  以及疑似拦截页面的有限枚举 `interception`：`NONE`、`RATE_LIMITED`、`CAPTCHA_CHALLENGE`、
  `WAF_CHALLENGE`、`ACCESS_DENIED`、`LOGIN_REQUIRED`。枚举来自 429/401/403 状态及有限标记
  集合（如 `captcha`/`验证码`/`人机验证`/`安全验证`/`滑块验证`/`请完成验证`、
  `rate limit`/`too many requests`/`请求过于频繁`/`访问过于频繁`/`操作过于频繁`/`请稍后再试`、
  `just a moment`/`checking your browser`/`cf-challenge`/`challenge-platform`/`attention required`/
  `__cf_chl`/`web应用防火墙`/`访问被拦截`、`请先登录`/`登录后查看`/`login required`），只是
  “疑似”粗分类，不据此绕过或放宽任何限制。**不保留或输出正文、URL、请求头、关键词或敏感值**；
  无响应时 `response_obtained=false`、`http_status_known=false`、`http_status`/
  `response_length_bytes` 均为 `null`、`interception=NONE`，`error_kind` 记录 `TIMEOUT`/
  `DNS_ERROR`/`TLS_ERROR`/`CONNECT_ERROR`/`IO_ERROR`/`OTHER` 之一，从证据上区分“未获得响应/
  网络异常”和“拿到了响应但没有结果”。
- 设备端每次搜索尝试输出 `outcome`：`RESULTS`、`EMPTY_RESULT`、`NO_RESPONSE`、`HTTP_ERROR`、
  `INTERCEPTED`、`RATE_LIMITED`、`STATUS_UNKNOWN` 或 `RESULT_UNKNOWN`（拿到响应后在确定结果前
  抛错）。**只有真实 2xx、`interception=NONE` 且结果为空**（`EMPTY_RESULT`）才使用另一个不同的
  常见书名限次复测 1 次（优先 `斗破苍穹`；若原关键词已是该词则用 `凡人修仙传`），保留首轮与
  复测两轮证据并把 `retry` 记为 `DIFFERENT_KEYWORD`；摘要仍不记录任何关键词。状态未知且空结果
  记 `STATUS_UNKNOWN`/`SEARCH_STATUS_UNKNOWN`，禁止换词且不误报 `HTTP_ERROR`；状态未知但已有
  正常解析结果记 `RESULTS` 并继续阅读。首轮为拦截、限流或 HTTP 错误时**不重试、不绕过**；
  网络异常不重试；官方观测缺失记 `SEARCH_DIAGNOSTIC_MISSING`；复测请求已在途但在产生第二次
  观测前抛错时，保留首轮 `EMPTY_RESULT` 证据、`retry=DIFFERENT_KEYWORD`，记
  `SEARCH_DIAGNOSTIC_INCOMPLETE`，**不虚构第二次响应**。已有拦截/限流/HTTP 错误/状态未知诊断
  时解析异常优先采用明确诊断分类；复测仍为空记 `SEARCH_EMPTY_AFTER_RETRY`（保留两轮
  `EMPTY_RESULT`）；拦截、限流、HTTP 错误分别记 `SEARCH_INTERCEPTED`、`SEARCH_RATE_LIMITED`、
  `SEARCH_HTTP_ERROR`；普通 I/O 异常记 `NETWORK_ERROR`。单样本预期失败只记该样本 `FAIL`/`UNVERIFIED`
  并留在同一脱敏摘要，不会丢整批结果，也不判定书源失效。
- 外部摘要白名单新增每个 `search` 样本必填的 `search_diagnostics`：
  `{attempts: [{attempt, outcome, response_obtained, http_status_known, http_status,
  response_length_bytes, response_length_unit, interception, error_kind}], retry}`，最多 2 轮，
  `explore` 样本禁止携带。门禁严格校验键集合、枚举、布尔/整数类型、`http_status_known` 与
  `http_status` 的一致性（真实响应/未知/无响应三态）、`utf8_bytes` 单位、状态/拦截/结果和分类
  的一致性、`EMPTY_RESULT` 必须有一次复测、仅首轮空结果才允许第二轮、重试不得紧跟在拦截之后、
  状态未知不得记为 `HTTP_ERROR` 或触发换词、`PASS` 的最终观测必须为 `RESULTS`（允许状态未知但
  结果已正常解析）、缺失诊断仅对应 `SEARCH_DIAGNOSTIC_MISSING`、仅首轮证据的不完整诊断仅对应
  `SEARCH_DIAGNOSTIC_INCOMPLETE`；未知字段（包括 `keyword`/`query`/`url`/`headers`/`body` 等）
  直接拒绝，脱敏摘要只按白名单重建这些字段。补丁与测试源码都在 APK 缓存键摘要内，本轮改动会
  自动使旧缓存键失效，无需放宽键或增加 `restore-keys`。

### 质量与失败分类

- 自建正例严格匹配 7/5/5 个目录与前/中/后三位置固定摘要标记；负例必须验证实际请求命中、
  失败阶段和分类，且 `needSave=false` 不落盘正文。
- 真实抽样只保存前/中/后正文质量判断，不保存正文、摘要哈希或规则：裁剪后长度 `<100` 为
  `SHORT`，不同字符 `<20` 为 `LOW_VARIETY`，空为 `EMPTY`，否则 `GOOD`。`PASS` 要求三位置
  均为 `GOOD` 且路径绑定为 `VERIFIED`；否则按 `CONTENT_QUALITY_LOW`、`TOC_TOO_SHORT`、
  `CONTENT_EMPTY`、`TIMEOUT`、`DNS_ERROR`、`TLS_ERROR`、`CONNECT_ERROR`、`NETWORK_ERROR`、
  `RULE_ERROR`、`SEARCH_INTERCEPTED`、`SEARCH_RATE_LIMITED`、`SEARCH_HTTP_ERROR`、
  `SEARCH_EMPTY_AFTER_RETRY`、`SEARCH_DIAGNOSTIC_MISSING`、`SEARCH_DIAGNOSTIC_INCOMPLETE`、
  `SEARCH_STATUS_UNKNOWN` 等分类记 `FAIL` 或 `UNVERIFIED`。
  每例抽样超时 90 秒，外层 instrumentation 30 分钟，job 120 分钟。

### 书源问题与环境错误的区分

- 书源/内容问题：`TIMEOUT`、`DNS_ERROR`、`TLS_ERROR`、`CONNECT_ERROR`、`NETWORK_ERROR`、
  `RULE_ERROR`、`SEARCH_INTERCEPTED`、`SEARCH_RATE_LIMITED`、`SEARCH_HTTP_ERROR`、
  `SEARCH_EMPTY_AFTER_RETRY`、`SEARCH_DIAGNOSTIC_MISSING`、`SEARCH_DIAGNOSTIC_INCOMPLETE`、
  `SEARCH_STATUS_UNKNOWN`、`SEARCH_EMPTY`、`EXPLORE_EMPTY`、
  `TOC_EMPTY`、`TOC_TOO_SHORT`、`CONTENT_EMPTY`、`CONTENT_QUALITY_LOW` 等只记入该样本的
  `FAIL`/`UNVERIFIED` 分类；隔离、计划和摘要白名单门禁均通过后，`verify-samples` 仍返回
  `ok=true`，在 `sample-summary.json`/`sample-gate.json` 中保留 `sample_failed` 与分类计数，
  工作流据此交付脱敏结果。失败样本不会被计为 `PASS`；搜索样本的 `search_diagnostics` 证据
  随脱敏摘要一并保留，用于区分拦截/限流、网络无响应、真实空结果复测、状态未知和诊断缺失/不完整。
- 环境/隔离/配置错误：`ISOLATION_MODE_MISMATCH`、`SYSTEM_PROXY_ACTIVE`、
  `NETWORK_POLICY_UNVERIFIED`、`ISOLATION_CANARY_*`、`ISOLATION_HOST_REACHABLE`、
  `SAMPLE_COUNT_INVALID`、`SAMPLE_PLAN_COUNT_MISMATCH`、canary 正对照/监听器/命中计数异常、
  代理/iptables/日志属性读回失败及外部 instrumentation 非零退出，均由脚本在推送计划前或在
  `CANARY_VERIFY`/`EXTERNAL_RESULT_CHECK` 等阶段失败关闭；不安装 `sample-summary.json`/
  `sample-gate.json`，由工作流回退写通用 `ok=false` 的 `sample-gate.json`。环境错误不会伪装成
  书源失败摘要。
- `ENGINE_ERROR_*` 作为单独的引擎异常分类保留在样本 `FAIL` 中，不与上述书源分类或环境隔离错误
  混同。

## 隔离、重定向与失败关闭

- 自建阶段：仅对目标应用 UID 通过专用 `MD3_PILOT_OUT` 链放行
  `-o lo -d 127.0.0.1/32`，其余 IPv4 拒绝，IPv6 拒绝（不支持则禁用）；不修改其他 UID。
- 外部阶段（仅 `ci/md3-pilot-external` 且 `SAMPLE_COUNT=3`，普通分支不执行）：先移除自建链，
  再对目标应用 UID、应用 UID 段
  `10000-19999` 与隔离 UID 段 `90000-99999`（覆盖 WebView/Chromium 隔离进程）挂接
  `MD3_EXT_GUARD`：仅放行到模拟器虚拟 DNS `10.0.2.3` 的 UDP/TCP 53，拒绝 `0.0.0.0/8`、
  `10.0.0.0/8`（因此阻断宿主 `10.0.2.2` 与 `10.0.2.3` 非 DNS 端口）、`100.64.0.0/10`（含云元数据）、
  `127.0.0.0/8`、`169.254.0.0/16`（含云元数据）、`172.16.0.0/12`、`192.0.0.0/24`、
  `192.0.2.0/24`、`192.88.99.0/24`、`192.168.0.0/16`、`198.18.0.0/15`、
  `198.51.100.0/24`、`203.0.113.0/24`、`224.0.0.0/4`、`240.0.0.0/4`，其余公网 IPv4 放行；
  同一 UID 段的 IPv6 全部拒绝。不修改全局 `OUTPUT`/`INPUT` 默认策略或其他 UID 规则，保留
  adb/emulator 控制。
- 每次连接（含 HTTP(S) 重定向到的新主机、DNS 解析出的私网地址、WebView 子资源与 JS 网络
  出口）都经过上述目的地址过滤；私网/元数据/宿主/回环目标在任何阶段均不可达。脚本不跟随、
  不记录、不导出重定向 URL 或响应正文。
- 外部阶段前：清空 Android 全局代理及 PAC/排除列表等设置（`http_proxy :0` 后删除该键并删除各代理字段）
  并校验为空/`null`/`:0`；设备端再检查 `ProxySelector` 对 `https://example.org` 只返回 `DIRECT`，
  否则拒绝抽样。runner 启动只监听 `127.0.0.1` 的计数 canary（不读 payload）。先由模拟器 shell 侧
  （不受目标应用 UID 防火墙限制）对同一宿主目标 `10.0.2.2:<canary>` 做可达正对照，要求命中恰好
  达到基线 1；正对照前后都校验监听器存活，之后才推送计划并运行外部抽样。设备端探针只把预期的
  `ConnectException` 当作防火墙拒绝；连接成功、超时、非法参数、其他 `Throwable` 或探针异常
  全部抛出拒绝分类并停止抽样。运行后再次校验监听器存活与命中计数：命中数必须等于正对照基线，
  多出的命中才判为应用非法命中并拒绝，监听器退出、计数缺失/非法或回退同样拒绝。脚本用
  `iptables -C`/`ip6tables -C` 逐条校验规则、校验代理、调试日志抑制和 canary，任一未生效立即
  退出，**在推送计划和启动抽样前失败关闭**。
- 关闭正文/敏感调试输出：测试自身不 `print`/`Log.d`；脚本严格设置并读回当前运行的
  `log.tag.sourceDebug=ERROR`（liblog 对此标签实际生效的运行时过滤），运行时 `setprop` 失败或
  `getprop` 读回不是 `ERROR` 仍立即阻断。`persist.log.tag.sourceDebug` 仅用于重启持久化，在部分
  Android 镜像上可能被属性策略拒绝或不可读，因此其 `setprop` 仍尽力尝试；随后**独立读回**
  `persist.log.tag.sourceDebug`，只有读取命令成功且值为空或 `ERROR` 才可继续：读取失败、或读回
  其他值（例如持久写入失败后残留 `DEBUG`）均立即阻断，避免重启后恢复不安全的调试日志级别。
  两类读回错误只输出通用提示，不记录实际属性值。清空/限制 logcat 显式使用 `-b default` 覆盖
  main/system/crash 用户态缓冲区，以规避 Android 默认 buffer 集合可能包含 kernel 等无关缓冲
  导致 `-G`/`-c` 不兼容的风险；`logcat -b default -G 256K` 与 `logcat -b default -c` 均为严格
  失败，不再用 `|| true` 放行。由于公开 job 日志不可读，以上保留为通用兼容性修正，不宣称已确认
  旧 run `51509000047` 的根因。脚本从不读取/导出 logcat；`am instrument` 原始输出重定向到
  `$RUNNER_TEMP` 私有文件，取退出码后立即删除，不打印、不上传。
- 包名/测试 runner 解析使用单趟 `awk` 收集唯一匹配，避免 `set -o pipefail` 下 `grep | head`
  提前关闭管道产生兼容性失败；解析为空或命令失败仍阻断并记录阶段。

### 可信脱敏运行诊断

- 工作流在模拟器脚本**执行前**写入 `pilot-output/pilot-diagnostic.json`（`stage=PRE_SCRIPT`,
  `result=running`, `exit_code=null`）；若模拟器 action 在启动脚本前就失败，制品仍能显示最后步骤
  停在脚本前。
- 脚本使用固定枚举 `DIAGNOSTIC_STAGE_ENUM` 覆盖启动/校验、设备 root/等待/启动检查、APK 查找与
  安装、APP UID 与 runner 解析、代理清理与校验、日志运行时属性/持久属性尝试、logcat 限制/清空、
  调试日志读回、自建/外部策略应用与校验、canary、摘要拉取/门禁/安装等步骤。每个步骤开始时写入当前
  `stage` 与 `result=running`；正常结束写 `COMPLETE/ok/exit_code=0`，任意失败由 `EXIT`
  trap 写当前 `stage`、`result=failed` 和真实退出码（`TERM`/`INT` 分别转换为 143/130 后落盘）。
- 诊断文件键固定为 `schema_version/kind/stage/result/exit_code`，所有字段来自脚本常量或整数退出码；
  **不记录命令参数、stdout/stderr、原始 instrumentation/logcat、URL、脚本或正文**。诊断文件与摘要
  一起按白名单上传。

## 制品隔离与可信脱敏摘要

- 自建与真实的**设备未验摘要**都先 `adb pull` 到 `$RUNNER_TEMP/md3-pilot-raw/private` 私有
  临时目录，绝不直接拉入 `pilot-output`。`verify-self`/`verify-samples` 先完整校验原始摘要、
  计划绑定、隔离标志、模式一致性和字段白名单；`verify-samples` 对 PASS/FAIL/UNVERIFIED 所有状态
  都要求 `planned_entry`/`planned_mode` 与可信计划逐字一致，实际 `entry` 只能等于计划入口或
  `unverified`，实际 `mode`/`observed_modes`、阶段、分类、章节计数/位置、质量、耗时等复制字段
  都必须落在与设备代码一致的等值白名单内；PASS 还必须处于 `content` 阶段。仅在门禁通过后，由
  Python `sanitize_self`/`sanitize_samples` 按白名单**重新生成**一份摘要：计划字段直接取自可信
  计划，其余字段只复制已验证值并重算汇总，再 `install` 到 `pilot-output`。非法值在门禁即拒绝，
  不会被静默丢弃或带入上传摘要。校验失败、隔离失败、canary 命中、原始 instrumentation 失败
  或 JSON/白名单异常时，不生成/不覆盖上传目录摘要；临时目录由 trap 清理，工作流回退步骤只写
  通用脱敏 `gate.json`/`sample-gate.json`。门禁验证的详细输出也被丢弃在日志之外，失败只打印
  不含原始摘要内容的通用错误。
- 上传制品白名单：`pilot-diagnostic.json`（固定枚举阶段/退出码脱敏诊断）、
  `pilot-summary.json`（重新生成的自建摘要）、`gate.json`、`sample-plan.json`（脱敏计划）、
  `sample-summary.json`（重新生成的外部摘要）、`sample-gate.json`、
  `emulator-network-policy.txt`。
- 原始 instrumentation 输出、logcat、完整书源规则计划、内容、完整响应 URL、未验原始摘要和
  临时文件均不属于制品。`tests.test_md3_pilot` 包含用假 adb 运行真实脚本的自测：自建或外部
  设备摘要携带额外正文字段时，`pilot-output` 中不会出现对应摘要/门禁，也不会出现正文内容。

## 证据与未验项

全量专用入口上传到 `legado-full-<run_id>-<attempt>` 的仅为脱敏摘要类文件：
`pilot-diagnostic.json`、`pilot-summary.json`、`gate.json`、`full-plan.json`（仅索引/模式/
非敏感原因码）、`full-progress.json`、`full-batches/full-batch-batch_NNN.json` 及 `.gate.json`
（每批白名单重建摘要，含 `batch_id`）、`full-results.json`、`full-gate.json`、
`full-report.json`、`full-report.md` 与 `emulator-network-policy.txt`。全量完整设备计划、
本地合并导入 JSON、原始设备摘要、raw instrumentation 日志、logcat、APK 缓存和快照规则体
均不进入上传目录；批次计划仅存在 `$RUNNER_TEMP` 私有目录并在推送后立即删除。聚合失败时
只留下脱敏 `full-gate.json`（列出缺失/无效批次）与进度，不安装 `full-results.json`。

工作流上传到 `legado-pilot-<run_id>-<attempt>` 的仅为摘要类文件：

- `pilot-summary.json`：自建 5 例摘要（schema 2、phase `self`、状态、分类、阶段、命中证明、
  标记/目录计数）以及独立 `observation_guard` 执行/通过门禁；`gate.json`：`verify-self` 硬门禁。
- `sample-summary.json`：外部抽样摘要（schema 2、phase `external`、隔离四个布尔证明、每例
  计划/实际入口与模式、`observed_modes`、`verification`、失败分类、前/中/后质量、耗时，以及
  `search` 样本的有界 `search_diagnostics` 响应诊断与限次复测证据）；普通分支 `SAMPLE_COUNT=0`
  不产生该文件，外部试验分支固定产生 3 例的已验证摘要。
  `sample-gate.json`：`verify-samples` 依据 `sample-plan.json` 校验计划数量/绑定（3 例）、
  隔离标志、模式与观察证据一致性、诊断一致性与白名单、质量和允许字段，并统计通过/失败/
  未验证；`sample-plan.json` 为脱敏计划。外部环境/隔离/canary/instrumentation 失败时不安装
  上述外部摘要，由工作流回退写通用 `ok=false` 的 `sample-gate.json`。
- `pilot-diagnostic.json`：固定枚举阶段、状态（`running/failed/ok`）与退出码；不含命令参数或
  原始日志，用于在失败时仍从制品定位最后步骤（含模拟器脚本执行前的 `PRE_SCRIPT`）。
- `emulator-network-policy.txt`。

本机只验证了离线 Python 单测、选择/门禁/脱敏逻辑、全量计划/分批聚合/进度定位/本地合并与分组映射、工作流静态契约、脚本语法、假 adb 的分批全量成功/敏感泄漏失败关闭/canary 拦截/进度定位、原普通与 3 例外部路径的异常制品拦截、阶段/退出码诊断与 canary 计数行为；新引擎 Android 构建、Android 16 模拟器、新引擎观测补丁在实际源码上的编译、`LegadoPilotFullBatchInstrumentedTest` 的实际执行、全量 195 源真实耗时与 job 360 分钟预算、WebView/Rhino/搜索/发现/详情/目录/正文调用链、iptables 实机规则和真实书源站点均未在本机运行。旧 MD3 fork 的运行结果不能替代上述新引擎实测。普通分支 `ci/md3-pilot` 仍固定 `0` 外部，专用临时分支 `ci/md3-pilot-external` 仅固定 `3` 例；全量使用独立分支 `ci/md3-pilot-full` 与独立工作流 `.github/workflows/legado-full.yml`，均须经独立审查通过后由维护者推送同一完整提交触发；未通过的样本/批次不会被当作已验证成功。真实书源返回的响应状态、长度、拦截页类型、全量实际墙钟耗时与中断补跑流程也须待独立审查后远端试跑实测，本机不以真实站点验证。
