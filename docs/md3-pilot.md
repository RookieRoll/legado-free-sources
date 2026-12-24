# MD3 Android 隔离小样（第二阶段：受控真实抽样候选）

本小样只用于 `#303` 自动更新的分阶段可执行候选验证，独立于现有
`Verify and refresh sources` 工作流。`sources.yml`、`main`、订阅、定时发布及发布写权限均未修改。

## 触发与启用方式

- 推送到 `ci/md3-pilot`：临时分支自测触发，固定 `SAMPLE_COUNT=0`，只运行 5 个自建用例，
  **默认不访问任何外部书源**。
- 独立审查通过后：由维护者把**已审查的同一完整提交 SHA** 推到专用临时分支
  `ci/md3-pilot-external`，push 事件触发同工作流，固定 `SAMPLE_COUNT=3`，先跑完自建用例，
  再切换隔离策略运行真实抽样。不需要、也不依赖尚未合入默认分支的 `workflow_dispatch` 手动入口。
- 工作流只监听上述两个临时分支的 `push`，不监听 `main`、PR 或定时触发；顶部和 job 权限均为
  `contents: read`，checkout 均 `persist-credentials: false`，不使用 secrets 或写凭据。
- 上游固定为 `HapeLee/legado-with-MD3` 完整提交
  `b63553c9c59436c1eb95900814c019776f830f12`，工作流会核对实际 HEAD；运行器为标准
  `ubuntu-latest` + KVM + `android-35;google_apis;x86_64` 模拟器。

本机没有安装 Android SDK、模拟器或真机，不能在本机执行 Android 用例；本机离线验证命令：

```sh
python -B -m unittest discover -s tests -v
python -B tools/check_output.py
python -B tools/md3_pilot.py select \
  --snapshot dist/refresh-20261220/legado-free-text-sources.json \
  --count 0 --seed 20261224 --output /tmp/md3-pilot-samples.json
```

## 受控书源选择与计划绑定

- 快照只读使用 `dist/refresh-20261220/legado-free-text-sources.json`（211 条，只读不写回），
  按静态/JS/WebView 分层、固定种子 `20261224` 稳定选取最多 3 条，优先每层各一条；工作流
  使用 `--strict`，不足 3 条时拒绝生成外部计划。
- 仅接受启用、文字类型、HTTP(S)、`bookSourceUrl`/入口 URL/规则 URL 均为公开字面量地址的
  书源；拒绝 localhost、`.local/.internal/.home.arpa/.lan/.corp/.intranet/.test/.invalid/
  .example/.onion`、私网、回环、链路本地、CGNAT、保留/组播及其他非全局 IP 字面量。
- 拒绝含凭据或代理配置的书源：`loginUrl`/`loginUi`/`loginJs`/`loginCheckJs` 非空、
  `enabledCookieJar=true`、请求头 JSON 含 `Authorization`/`Cookie`/`Proxy-Authorization`/
  `X-Api-Key`/`Token`/`Proxy` 等敏感键；模拟器为全新环境且系统代理被清空并校验。
- 计划按实际入口绑定：`search`（有效 `searchUrl` + `ruleSearch.bookList`）或 `explore`
  （首个非空发现菜单 URL + `ruleExplore`/`ruleSearch.bookList`）。模式按实际将执行的入口与
  下游阶段特征判定：有效 JSON URL 选项 `webView=true` 为 `webview`；规则含 `@js:`/`<js>`/
  JS 专用字段或非简单模板表达式为 `js`；否则 `static`。`{{key}}`/`{{page}}`/`{{chapter.title}}`
  等普通 Legado 占位符按参数替换处理，不单独计作 JS 规则路径；优先级 `webview > js > static`。
  无法证明或 URL 选项损坏的书源不进入计划。
- 设备端完整计划 `pilot-output/pilot-samples.json` 含书源规则，**仅用于推送到模拟器**；
  推入后立即从 runner 工作区删除，外部运行结束后从设备删除。上传制品中的
  `sample-plan.json` 只含 `schema_version/selected/seed/snapshot_sha256` 与
  `[{id, mode, entry}]`，不含 URL、名称或规则正文。
- 设备端同时记录 `planned_entry/planned_mode`、实际调用入口、实际观察到的模式
  `observed_modes`、`verification/path_verified` 与阶段；入口/模式必须与计划一致，且计划模式
  必须在已开始阶段的特征中出现，否则结果标为 `UNVERIFIED`（分类 `PATH_UNVERIFIED`），
  不会把计划猜测当成已验证执行路径。

## 原生调用链与正文质量

测试源码在 `ci/md3-pilot/Md3PilotInstrumentedTest.kt`，包含两个独立类：

- `Md3PilotInstrumentedTest`：仅 5 个自建用例（静态/JS/WebView 正例 + 空正文/空搜索负例），
  只使用进程内 `127.0.0.1` 假服务，不加载抽样计划。
- `Md3PilotSampleInstrumentedTest`：仅外部受控抽样，必须收到 `md3Mode=external`、
  `md3NetworkPolicyVerified=true`、预期抽样数和宿主 canary 参数才启动，不启动本地假服务。

实际执行入口保持上游原生调用链：

```text
WebBook.searchBookAwait / WebBook.exploreBookAwait
  → BookList.analyzeBookList（搜索/发现列表）
  → WebBook.getBookInfoAwait → BookInfo.analyzeBookInfo（详情）
  → WebBook.getChapterListAwait → BookChapterList.analyzeChapterList（目录）
  → WebBook.getContentAwait(needSave = false)
      → AnalyzeUrl.getStrResponseAwait
      → BookContent.analyzeContent（正文）
```

- 测试类使用 `AndroidJUnit4`，由上游固定的 `testInstrumentationRunner`
  `androidx.test.runner.AndroidJUnitRunner` 执行；`androidx.test.ext:junit`、
  `androidx.test:runner` 与 Espresso 均来自上游 `androidTest` 依赖 bundle。
- 自建正例严格匹配 7/5/5 个目录与前/中/后三位置固定摘要标记；负例必须验证实际请求命中、
  失败阶段和分类，且 `needSave=false` 不落盘正文。
- 真实抽样只保存前/中/后正文质量判断，不保存正文、摘要哈希或规则：裁剪后长度 `<100` 为
  `SHORT`，不同字符 `<20` 为 `LOW_VARIETY`，空为 `EMPTY`，否则 `GOOD`。`PASS` 要求三位置
  均为 `GOOD` 且路径绑定为 `VERIFIED`；否则按 `CONTENT_QUALITY_LOW`、`TOC_TOO_SHORT`、
  `CONTENT_EMPTY`、`TIMEOUT`、`DNS_ERROR`、`TLS_ERROR`、`CONNECT_ERROR`、`RULE_ERROR`
  等分类记 `FAIL`。每例抽样超时 90 秒，外层 instrumentation 30 分钟，job 120 分钟。

## 隔离、重定向与失败关闭

- 自建阶段：仅对目标应用 UID 通过专用 `MD3_PILOT_OUT` 链放行
  `-o lo -d 127.0.0.1/32`，其余 IPv4 拒绝，IPv6 拒绝（不支持则禁用）；不修改其他 UID。
- 外部阶段：先移除自建链，再对目标应用 UID、应用 UID 段 `10000-19999` 与隔离 UID 段
  `90000-99999`（覆盖 WebView/Chromium 隔离进程）挂接 `MD3_EXT_GUARD`：
  仅放行到模拟器虚拟 DNS `10.0.2.3` 的 UDP/TCP 53，拒绝 `0.0.0.0/8`、`10.0.0.0/8`
  （因此阻断宿主 `10.0.2.2` 与 `10.0.2.3` 非 DNS 端口）、`100.64.0.0/10`（含云元数据）、
  `127.0.0.0/8`、`169.254.0.0/16`（含云元数据）、`172.16.0.0/12`、`192.0.0.0/24`、
  `192.0.2.0/24`、`192.88.99.0/24`、`192.168.0.0/16`、`198.18.0.0/15`、
  `198.51.100.0/24`、`203.0.113.0/24`、`224.0.0.0/4`、`240.0.0.0/4`，其余公网 IPv4 放行；
  同一 UID 段的 IPv6 全部拒绝。不修改全局 `OUTPUT`/`INPUT` 默认策略或其他 UID 规则，保留
  adb/emulator 控制。
- 每次连接（含 HTTP(S) 重定向到的新主机、DNS 解析出的私网地址、WebView 子资源与 JS 网络
  出口）都经过上述目的地址过滤；私网/元数据/宿主/回环目标在任何阶段均不可达。脚本不跟随、
  不记录、不导出重定向 URL 或响应正文。
- 外部阶段前：清空 Android 全局代理及 PAC/排除列表等设置并校验为空或 `:0`；设备端再检查
  `ProxySelector` 对 `https://example.org` 只返回 `DIRECT`，否则拒绝抽样。runner 启动只监听
  `127.0.0.1` 的计数 canary（不读 payload），设备端先尝试连接宿主网关 `10.0.2.2:<canary>`
  并必须失败，运行后宿主 canary 命中数必须仍为 0。脚本用 `iptables -C`/`ip6tables -C` 逐条
  校验规则、校验代理与 canary，任一未生效立即退出，**在推送计划和启动抽样前失败关闭**。
- 关闭正文/敏感调试输出：测试自身不 `print`/`Log.d`；脚本设置 `log.tag.sourceDebug=ERROR`、
  缩小并清空 logcat，且从不读取/导出 logcat；`am instrument` 原始输出重定向到
  `$RUNNER_TEMP` 私有文件，取退出码后立即删除，不打印、不上传。摘要字段采用严格白名单，
  拒绝正文/规则/URL/脚本类键或字符串值。

## 证据与未验项

工作流上传到 `md3-pilot-<run_id>-<attempt>` 的仅为摘要类文件：

- `pilot-summary.json`：自建 5 例摘要（schema 2、phase `self`、状态、分类、阶段、命中证明与
  标记/目录计数）；`gate.json`：`verify-self` 硬门禁。
- `sample-summary.json`：外部抽样摘要（schema 2、phase `external`、隔离四个布尔证明、每例
  计划/实际入口与模式、`observed_modes`、`verification`、失败分类、前/中/后质量、耗时）。
- `sample-gate.json`：`verify-samples` 依据 `sample-plan.json` 校验计划数量/绑定、隔离标志、
  质量与允许字段，并统计通过/失败/未验证；`sample-plan.json` 为脱敏计划。
- `emulator-network-policy.txt`、`upstream-submodules.txt`。
- 原始 instrumentation 输出、logcat、完整书源规则计划、内容、完整响应 URL 均不属于制品；
  若构建或外部阶段未产出已验证摘要，回退步骤只写通用脱敏 `gate.json`/`sample-gate.json`。

本机只验证了离线 Python 单测、选择/门禁逻辑、工作流静态契约、脚本语法和 canary 计数行为；
Android 构建、模拟器、WebView、Rhino、iptables 实机规则和真实书源站点均未在本机运行。
外部抽样是否成功及具体失败分类须由独立审查后的外部临时分支实跑观察；未通过的样本不会被
当作已验证成功。
