# MD3 Android 隔离小样（第一阶段）

本小样只用于 `#303` 自动更新的第一阶段可执行候选验证，独立于现有
`Verify and refresh sources` 工作流。`sources.yml` 未改动，定时发布和发布写权限保持原样。

## 运行方式

- 触发一：临时分支 push，分支只允许 `ci/md3-pilot`，此时只跑自建用例（抽样数为 `0`）。
- 触发二：手动运行 `MD3 Android pilot (isolated)`，`sample_count` 可选 `0`–`3`，默认 `1`。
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
  --count 3 --seed 20261224 --output /tmp/md3-pilot-samples.json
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

- 静态用例走 `AnalyzeRule` 的 Jsoup 规则解析。
- JS 用例在 URL 模板、搜索条目、详情名称、目录章节名和正文中都使用 `@js:`/模板表达式，由
  Rhino 执行；本地测试服务只接受由 JS 计算出的 `token=7`。测试内容不依赖静态 HTTP 回退。
- WebView 用例给发现 URL 加 `{"webView":true}`，走 `BackstageWebView`。服务端原始 HTML
  只有空容器和脚本；搜索条目标题、作者、链接由页面脚本在 WebView 中创建，再经
  `document.documentElement.outerHTML` 交给原生规则解析。原始 HTTP 响应不包含可用列表。
- 自建静态/JS 用例分别有 7/5 个目录，正文校验靠前、中间、靠后三个位置；WebView 用例
  有 5 个目录并校验三个位置。每个位置只断言摘要标记是否存在，不输出正文。
- 负例：正文选择器为空必须被分类为 `CONTENT_EMPTY`；搜索页无结果必须被分类为
  `SEARCH_EMPTY`。负例以“预期拒绝”计为通过，不把异常当正例通过。
- 异常分类包含 `TIMEOUT`、`DNS_ERROR`、`TLS_ERROR`、`CONNECT_ERROR`、`CONTENT_EMPTY`、
  `TOC_EMPTY`、`CANCELLED`、`RULE_ERROR`、`ASSERTION_MISMATCH` 等；每个设备用例 60 秒，
  设备执行另有 30 分钟外层超时，job 120 分钟。

## 受控抽样与隔离

- 快照只读使用 `dist/refresh-20261220/legado-free-text-sources.json`，不会修改或写回。
- `tools/md3_pilot.py select` 过滤非文字、未启用、非 HTTP(S)、本机/私网/链路本地字面量地址，
  按静态/JS/WebView 分层，用固定种子 `20261224` 稳定选取最多 3 条；选择计划只在本地
  临时目录和运行器日志中保留摘要 `{ids,modes,entries}`，完整选择文件不上传制品。
- 抽样正文只取非空与三位置完整性，不记录正文、URL 或规则。外部站点失败是观测结果，
  按分类计入 `sample_failed`；5 个自建用例是硬门禁，任一失败或缺失即工作流失败。
- 测试进程内只启动 `127.0.0.1` 的假服务（随机端口），不启动第三方书源脚本，不访问真实站点
  的自建用例；抽样时才允许访问快照中的公开来源。
- 模拟器为 root 的 `google_apis` 调试镜像：`iptables` 只放行 loopback 与 DNS
  `10.0.2.3:53`，拒绝 RFC1918、链路本地、CGNAT、回环保留段、组播/保留段；
  `ip6tables` 拒绝 ULA/链路本地，缺失时禁用 IPv6。策略规则会随制品留存。

## 证据与未验项

工作流上传到 `md3-pilot-<run_id>-<attempt>` 的仅为摘要类文件：

- `pilot-summary.json`：设备、SDK/WebView 版本、用例状态、分类、三位置标记计数、耗时；
  不包含章节正文、书源规则正文或完整选择文件。
- `gate.json`：`tools/md3_pilot.py verify-summary` 的硬门禁与抽样统计，并扫描正文/内容键。
- `sample-plan.json`、`instrumentation.txt`、`emulator-network-policy.txt`、
  `upstream-submodules.txt`。

本机只验证了离线 Python 单测、导出校验、工作流静态契约和采样逻辑；Android 构建、
模拟器、WebView、Rhino、真实书源抽样均未在本机运行。远端首跑若暴露编译或环境问题，
应保留失败日志中的摘要/分类并沿原任务返修。
