# MD3 Android 隔离小样（第一阶段）

本小样只用于 `#303` 自动更新的第一阶段可执行候选验证，独立于现有
`Verify and refresh sources` 工作流。`sources.yml` 未改动，定时发布和发布写权限保持原样。

## 运行方式

- 触发一：临时分支 push，分支只允许 `ci/md3-pilot`。
- 触发二：手动运行 `MD3 Android pilot (isolated)`；不再提供抽样数输入。
- 外部抽样本阶段明确锁定 `SAMPLE_COUNT=0`；`tools/md3_pilot.py select` 仅生成空计划，
  抽样选择/门禁测试保留作后续适配，工作流不会访问快照来源。
- 上游固定为 `HapeLee/legado-with-MD3` 的完整提交
  `b63553c9c59436c1eb95900814c019776f830f12`；工作流会核对实际 HEAD。
- 工作流只用 `ubuntu-latest`（标准免费运行器）、KVM、`system-images;android-35;google_apis;x86_64`。
- 顶部和 job 权限均为 `contents: read`，两个 checkout 均 `persist-credentials: false`，
  不使用任何 secrets 或写凭据。

本机没有安装 Android SDK、模拟器或真机，不能在本机执行 Android 用例；本机验证命令：

```sh
python -B -m unittest discover -s tests -v
python -B tools/check_output.py
python -B tools/md3_pilot.py select \
  --snapshot dist/refresh-20261220/legado-free-text-sources.json \
  --count 0 --seed 20261224 --output /tmp/md3-pilot-samples.json
```

## 原生调用链

测试源码在 `ci/md3-pilot/Md3PilotInstrumentedTest.kt`，由工作流复制到上游
`app/src/androidTest/java/io/legado/app/` 后编译成 instrumentation APK，实际运行入口为：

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
- 静态用例走 `AnalyzeRule` 的 Jsoup 规则解析。
- JS 用例在 URL 模板、搜索条目、详情名称、目录章节名和正文中都使用 `@js:`/模板表达式，由
  Rhino 执行；本地测试服务只接受由 JS 计算出的 `token=7`。测试内容不依赖静态 HTTP 回退。
- WebView 用例给发现 URL 加 `{"webView":true}`，走 `BackstageWebView`。服务端原始 HTML
  只有空容器和脚本；搜索条目标题、作者、链接由页面脚本在 WebView 中创建，再经
  `document.documentElement.outerHTML` 交给原生规则解析。原始 HTTP 响应不包含可用列表。
- 自建静态/JS 用例严格匹配 7/5 个目录（WebView 发现为 5 个），并严格校验靠前、中间、
  靠后三个位置各自的固定摘要标记；标记缺失、目录数不等或标记数不足即失败，不回退成“非空”。
- 负例：正文选择器为空必须实际命中搜索、详情、目录和首章 `/static/chapter/1` 后，在
  `content` 阶段以 `CONTENT_EMPTY` 拒绝；空搜索必须实际命中 `/neg/search` 后在 `search`
  阶段以 `SEARCH_EMPTY` 拒绝。摘要记录预期/实际阶段和请求命中证明，门禁同时校验四项。
- 异常分类包含 `TIMEOUT`、`DNS_ERROR`、`TLS_ERROR`、`CONNECT_ERROR`、`CONTENT_EMPTY`、
  `TOC_EMPTY`、`CANCELLED`、`RULE_ERROR`、`ASSERTION_MISMATCH` 等；每个设备用例 60 秒，
  设备执行另有 30 分钟外层超时，job 120 分钟。

## 受控抽样与隔离

- 快照只读使用 `dist/refresh-20261220/legado-free-text-sources.json`，不会修改或写回。
- `tools/md3_pilot.py select` 过滤非文字、未启用、非 HTTP(S)、本机/私网/链路本地字面量地址，
  按静态/JS/WebView 分层，用固定种子 `20261224` 稳定选取最多 3 条；该能力仅为后续适配保留，
  当前工作流固定生成 0 条。选择计划摘要为 `{ids,modes,entries}`，完整选择文件不上传制品。
- 测试进程内只启动 `127.0.0.1` 的假服务（随机端口），不启动第三方书源脚本，不访问真实站点
  或外部抽样来源。
- 模拟器为 root 的 `google_apis` 调试镜像：安装目标 APK 后解析应用 UID，只把该 UID 的
  `OUTPUT` 流量导入专用 `iptables` 链，仅放行 `-o lo -d 127.0.0.1/32`（本地测试服务），
  其余 IPv4 拒绝；`ip6tables` 对同一 UID 一律拒绝，缺失时禁用 IPv6。不修改其他 UID 的
  规则、INPUT 或模拟器控制面，因此 adb/模拟器控制不受影响。策略规则会随制品留存。

## 证据与未验项

工作流上传到 `md3-pilot-<run_id>-<attempt>` 的仅为摘要类文件：

- `pilot-summary.json`：设备、SDK/WebView 版本、用例状态、分类、预期/实际阶段、请求命中
  证明、目录数、三位置标记计数、耗时；不包含章节正文、书源规则正文或完整选择文件。
- `gate.json`：`tools/md3_pilot.py verify-summary` 的硬门禁与抽样统计，并扫描正文/内容键；
  若构建或 instrumentation 未产出已验证摘要，工作流只写一个通用的脱敏失败门禁，不复制原始日志。
- `sample-plan.json`、`emulator-network-policy.txt`、`upstream-submodules.txt`。

原始 `am instrument` 输出可能含上游 `Debug.log` 正文：脚本将其重定向到 `$RUNNER_TEMP`
私有文件，取得退出码后立即删除，不打印、不上传到制品。

本机只验证了离线 Python 单测、导出校验、工作流静态契约和采样逻辑；Android 构建、
模拟器、WebView、Rhino 均未在本机运行，外部抽样在本阶段禁用。远端首跑若暴露编译或环境问题，
应只保留脱敏摘要/分类并沿原任务返修。
