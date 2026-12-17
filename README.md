# 阅读 · 免费文字书源

在阅读（Legado）中打开 **我的 → 书源管理 → 右上角菜单 → 网络导入**，粘贴下面的地址，预览后选择要导入的书源。

```text
https://raw.githubusercontent.com/RookieRoll/legado-free-sources/main/dist/legado-free-text-sources.json
```

[网站清单](SITES.md) 列出每条书源的配置入口、正文域名和验证路径。例如，配置入口为 `www.sudugu.org` 的速读谷，抽查时从 `www.sudugu520.com` 读取正文。入口和正文域名可能随网站改版而变化。

## 如何筛选

- 仅收录文字书源。匿名请求按规则走通搜索或发现、详情、目录和至少两个章节，包含靠后的章节。仅保留检测摘要，不发布章节正文。
- 排除明确标为耽美、BL、18 禁或成人向的规则及分类。检查书源字段、样本信息和同站候选名称。综合站的全部书目和后续内容变化无法逐本审核。
- 先按规则和入口归一，再比对实测详情、目录及正文域名。多个入口访问同一站时优先保留稳定性评分高的规则，同分优先直达入口。
- 校验器仅支持部分声明式规则，不执行站点脚本。结果反映检测时的网络环境，未在 Android 真机逐条导入，也不能保证全站章节一直免费或可访问。

[验证统计](reports/verification_report.md) · [上游来源和抽样证据](dist/legado-free-text-sources.meta.json) · [导出校验](reports/export_validation.json)

## 自动更新

每次向 main 推送或提交拉取请求时，GitHub Actions 执行离线单测和导出校验。每周六北京时间 03:17 计划重新采集，也可在 **Actions → Verify and refresh sources → Run workflow** 选择 main 手动运行。

更新任务只提交书源、网站清单和精简报告。遇到全部搜索失败、导出为空、数量比上次减少超过 20% 或校验失败时，保留原版。缓存、完整候选和本地日志不提交。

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
