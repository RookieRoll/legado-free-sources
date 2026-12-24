# 阅读 · 免费文字书源

在阅读（Legado）中打开 **我的 → 书源管理 → 右上角菜单 → 网络导入**，粘贴下面的地址，预览后选择要导入的书源。

```text
https://raw.githubusercontent.com/RookieRoll/legado-free-sources/main/dist/legado-free-text-sources.json
```

[网站清单](SITES.md) 列出每条书源的配置入口、正文域名和验证路径。例如，「速读谷520」已配置为直接访问 `www.sudugu520.com`。入口和正文域名可能随网站改版而变化。

## 复验旧版未支持的规则

本次对照 2026-12-17 的冻结批次，以原候选 ID 找回 29,745 条规则。查看[首轮统计](reports/retry_summary.json)、[第二轮统计](reports/retry_expanded.json)和[新增站点的验证记录](dist/legado-free-text-sources.meta.json)。新增记录的 ID 前缀是 `retry_`，后面保留原始 ID。每周更新时会把已收录的适配规则重新加入验证队列。

本次增加详情页作用域、组合规则、部分 XPath 条件及静态字段替换。遇到无关的登录、封面或未使用入口的脚本，可以生成只含声明式规则的候选。仅有 WebView 开关的请求会尝试普通 HTTP 版本。仍需动态签名、浏览器交互或脚本解码的路径不予放行。程序未执行外来书源脚本，也未保存章节正文。

第二轮共新增 5 站，其中 3 站来自新适配规则，2 站来自旧规则复测。阅读清单从 69 站增至 74 站，1 站通过搜索验证，另 4 站通过发现验证。香色闺阁文件独立维护。

第二轮增加了局部变量简化、单次选择器读取、分页链接筛选和书籍 ID 网址模板。复验时改用完整书名搜索。同站优先尝试新适配规则和上轮没有单独验证的备选，搜索结果为空时继续尝试其他规则。仅在同站已有成功样本或相同入口网络请求失败时跳过后续同类请求。确认能读到至少两个不同章节后，还要核对题材、首页和实际正文站点。

报告里的 `expanded` 指上轮未进入验证队列、本轮可以验证的规则，`alternate` 指上轮在队列中但未单独验证的规则，`retest` 指上轮已经尝试过、此次再度排队的规则。按站点去重，每站保留一条。缺少上轮队列记录时，新队列标为 `fresh`。

在有原验证数据的独立发布副本中运行以下命令。第一步参数应指向包含原始 `reports/verification_results.json` 和完整 `cache` 的冻结项目。公开仓库不含原始大缓存。中断后仅在同一批次、同一规则和配置下续跑第二步。新批次使用新的工作副本。

```sh
python -B tools/retry_sources.py --prepare /path/to/frozen-project
python -B tools/retry_sources.py --verify --workers 36 --timeout 7
python -B tools/review_retry.py
```

初审会按正文域名及同名站路径去重，再核首页、题材和两份正文摘要。确认清单后运行 `python -B tools/review_retry.py --merge`，再运行 `python -B tools/check_output.py --write` 与 `python -B -m unittest discover -s tests`。若网络异常或首页无法确认，该站会暂缓收录。抽查只覆盖指定时刻和样本，不能保证全站内容及后续更新。

## 香色闺阁

在站点管理的导入入口粘贴 XBS 直链，也可以先下载文件再导入。

```text
https://raw.githubusercontent.com/RookieRoll/legado-free-sources/main/dist/xiangse-text.xbs
```

按上一批阅读 56 站制作，覆盖其中的 **49 站**，其中 27 站走搜索，22 站走发现。见[逐站入口和未收录原因](reports/xiangse_coverage.md)。原生站点快照只收录通过搜索或分类发现、详情、目录和两次章节抽样的 XPath 模板。速读谷520 和速读谷·双U 可用搜索，速读谷·CC 和 88 小说网请从发现页的玄幻分类进入。抽查中至少一次取靠后的章节。已做打包回读，未在 iOS 真机测试。具体来源及抽查结果见 [香色闺阁报告](reports/xiangse.json)。每周工作流更新阅读 JSON，XBS 需单独重新采样打包。

### 复现 XBS

使用 Python 3.12 和 lxml。把 [固定版本的 XBS 格式转换器](https://github.com/cloudmantou/xiangseSkill/blob/d9d4c7a9da58f633b2e5e239ab1bf2c69c3f05ac/tools/scripts/decode_xbs.py) 的原始文件下载到本地，以原始字节保存为 `codec.log`。脚本加载前会校验文件的 SHA-256。规则字段参考 [香色闺阁书源规则](https://github.com/urzeye/shuyuan-lab/blob/main/香色闺阁书源规则.md)。

```sh
python -B tools/xiangse.py --codec codec.log
```

## 如何筛选

- 仅收录文字书源。匿名请求按规则走通搜索或发现、详情、目录和至少两个章节，包含靠后的章节。仅保留检测摘要，不发布章节正文。
- 默认清单及自动更新沿用原有发布限制（旧域名黑名单与成人/BL 等题材标记检查），并叠加女频筛选；2026-12-20 独立快照未套用该旧黑名单或旧标记，只按女频/言情/耽美专站、域名别名或专用入口证据筛选，并清理其发现菜单中的女频分类。专站示例：四月天、豆花文学、52书库、福书网、PO18、海棠、御书屋、耽美小说、腐文/言情小说等；综合通用站（包括次元姬、格格党、思兔阅读、溜达小说、甜梦文库、疯情书库等）不因一般分组、单本样本或混合菜单被整站删除。综合站的全部书目和后续内容变化无法逐本审核。
- 保留男频和综合通用站；综合站纠正单独的女频分组标签，清除 `exploreUrl` 中的女频、言情、耽美等分类及对应链接（含明确的女频分区），保留搜索、详情、目录、正文及无关分类；种田、年代、民国、反攻、zhainan、恋爱、总裁、豪门、快穿、成人等非女频独有或成人词不单独作为删除依据。对无法安全拆分的纯动态混合菜单：若搜索可用则停用发现并保留搜索路径，否则不收录，避免破坏唯一发现路径。
- 先按规则和入口归一，再比对实测详情、目录及正文域名。多个入口访问同一站时优先保留稳定性评分高的规则，同分优先直达入口。
- 校验器仅支持部分声明式规则，不执行站点脚本。结果反映检测时的网络环境，未在 Android 真机逐条导入，也不能保证全站章节一直免费或可访问。

[验证统计](reports/verification_report.md) · [上游来源和抽样证据](dist/legado-free-text-sources.meta.json) · [导出校验](reports/export_validation.json)

## 站外公开合集

本轮额外核对了[喵公子](https://yuedu.miaogongzi.net/gx.html)、[源仓库](https://www.yck2026.fun/yuedu/shuyuans/index.html)、[XIU2](https://yuedu.xiu2.xyz/)、Bitbucket 和其他公开分享地址。[采集明细](reports/public_feeds.json) 记录各入口、响应和合并结果。书源分享地址会失效，内容也会变化。第三方原始合集未经本项目过滤，请使用上面的导入地址。

在工作副本手动运行 `python -B tools/web_sources.py` 获取公开合集并验证新站。先排除非文字、已知站点、被排除的域名、含登录或不支持脚本的候选，再做规则去重。每站找到可用规则后跳过其余备选。核对 `cache/web/review.json` 的站点、分类和抽查结果后，使用 `python -B tools/web_sources.py --merge 候选ID` 选择合入的站点，再运行导出校验与测试。中断后可加 `--reuse-cache` 继续同一轮。原始合集和过程缓存仅在本地保存。

## 自动更新

每次向 main 推送或提交拉取请求时，GitHub Actions 执行离线单测和导出校验。阅读的周更会重新验证已采纳的站外规则，新的站外合集由人工确认后合入。每周六北京时间 03:17 计划重新采集，也可在 **Actions → Verify and refresh sources → Run workflow** 选择 main 手动运行。

更新任务只提交书源、网站清单和精简报告。发布前通过 `prepare_release.py` 复用默认清单原有题材/域名限制并叠加 `genre_filter` 女频筛选，自动刷新不会重新引入被排除的专站或女频发现分类；默认清单与 2026-12-20 快照在 `check_output.py` 中分别按“原有发布限制 + 女频筛选”和“仅女频筛选（不扩用旧黑名单/成人标记）”校验。遇到全部搜索失败、导出为空、数量比上次减少超过 20% 或校验失败时，保留原版。缓存、完整候选和本地日志不提交。定时调度已收口到 `legado-automation.yml` 的每日 03:17（北京时间）计划，周六增量与每月 1 日历史复查同日合并执行；默认 86 条入口和手动刷新行为保持不变。详见 [自动更新候选说明](docs/legado-automation.md)。

### MD3 Android 隔离小样（第一阶段）

仅由 `ci/md3-pilot` 分支 push 或手动触发，独立验证原生搜索/发现、详情、目录和正文调用链，不改变上方定时发布。运行方式、覆盖范围与未验项见 [docs/md3-pilot.md](docs/md3-pilot.md)。

## 本地验证

使用 Python 3.12，在仓库根目录运行。以下命令不发起外部采集。

```sh
python -B -m unittest discover -s tests -v
python -B tools/check_output.py
```

如需重新采集，在独立工作副本运行以下命令。采集会访问公开上游和书源站点，产生大文件，并替换副本中的导出文件。发布前须运行筛选步骤和完整测试。

```sh
python -B tools/discover.py --refresh
python -B tools/build.py --refresh --workers 32 --timeout 6 --max-retries 1 --host-min-interval 0.5
python -B tools/prepare_release.py
python -B tools/check_output.py --base-dir . --write
python -B -m unittest discover -s tests -v
```

规则来自各自的上游仓库，来源及已知许可信息随抽样证据记录。请遵守上游许可和站点使用条款。
