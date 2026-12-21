# Legado 免费文字书源验证报告

- 生成时间 (UTC): 2026-12-19T00:59:21Z
- 安卓真机 Legado 验证: 未验证（未在安卓真机 Legado 上导入验证；仅以 HTTP 规则求值与内容校验确认。）

## 发布筛选前的验证统计

- 验证预算: {"max_sites": 0, "max_candidates": 0, "workers": 32, "refresh": true, "timeout": 6.0, "max_retries": 1, "host_min_interval": 0.5, "max_search_keywords": 2}
- raw_candidates_total: 121191
- prefilter_rejected_total: 10555
- eligible_text_candidates: 51096
- static_unsupported_candidates: 21053
- static_failed_candidates: 8623
- pending_candidates: 21420
- deduplicated_candidates: 59540
- duplicate_rule_groups: 23050
- duplicate_source_refs_preserved: 59540
- selected_sites: 6213
- skipped_sites_budget: 0
- attempted_candidates: 21420
- cached_results_reused: 0
- passed_candidates: 1286
- failed_candidates: 27246
- unsupported_candidates: 22564
- unverified_candidates: 0
- usable_sites: 217
- unique_sites_normalized: 10449
- unique_sites_after_alias: 10394
- prefilter_reasons: {"non_text_keyword": 1199, "non_text_type": 9061, "invalid_url": 138, "missing_fields": 157}
- status_counts: {"unsupported": 22564, "failed": 27246, "passed": 1286}
- failure_categories: {"js_unsupported": 20506, "network": 14379, "empty_shell": 408, "unsupported": 2058, "parse": 3815, "paywall": 8, "other": 8636}
- failure_reasons: {"js_unsupported": 20506, "missing_rule": 8623, "network": 4806, "timeout": 4778, "search_empty": 2853, "http_403": 2134, "unsupported_rule": 2058, "http_404": 1582, "toc_too_few_chapters": 358, "fields_empty": 304, "content_too_short": 194, "http_429": 181, "content_fetch_error": 177, "detail_missing_author": 170, "empty_shell": 164, "http_521": 100, "rule_error": 99, "http_503": 94, "http_444": 77, "http_405": 76, "http_502": 62, "http_302": 60, "http_400": 37, "http_500": 35, "http_520": 31, "content_non_text": 28, "http_451": 27, "content_announcement": 22, "http_456": 21, "http_307": 18}
- 上游文件已加载: 1240；manifest 文件/仓库: 1447/363
- GitHub 发现: {"search_queries_total": 16, "search_queries_recorded": 16, "search_queries_ok": 16, "search_queries_failed": 0, "search_unique_repos": 363, "search_relevant_repos": 362, "search_relevant_repos_considered": 362, "search_relevant_repos_truncated_by_max_relevant": 0, "max_relevant": 0, "max_new_repos": 0, "new_repos_relevant_total": 357, "new_repos_selected": 357, "new_repos_sources_found": 154, "new_repos_no_sources": 182, "new_repos_failed": 5, "new_repos_partial_limited": 0, "new_repos_not_processed_limit": 16, "new_repos_skipped": 0, "new_repos_skipped_relevant": 0, "new_repos_from_prior_manifest_cache": 0, "new_repos_scanned_this_run": 357, "new_files_with_sources": 1232, "new_book_source_entries": 115300, "disposition_counts": {"no_sources_found": 182, "not_processed": 16, "sources_found": 154, "failed": 5}, "remaining_not_processed_reason_counts": {"github_api_rate_limit_remaining": 16}, "starting_repos_with_files": 6, "starting_repos_failed_or_unavailable": 0, "failed_search_queries": [], "not_selected_relevant_repos_sample": [], "all_relevant_repos_have_disposition": true, "search_relevant_repos_with_disposition": 362, "relevant_repo_disposition_total": 357, "relevant_repo_disposition_note": "every relevant non-starting repo has status/disposition; partial_limited/not_processed are NOT counted as no_sources"}

## 发布筛选

经既有发布筛选（题材标记与访问域名一致性）及本次女频/言情/耽美补充筛选后，当前最终 [网站清单](../SITES.md) 共 86 条（搜索 53 条，发现 33 条）。默认清单沿用原有发布限制并叠加女频筛选：本次仅凭专站/别名证据排除 3 条（`言情小说5`、`豆花文学`、`言情小说#3`），清理 38 条综合站的 85 个女频/言情等发现分类项，保留男频及无关分类；`次元姬`、`格格党` 经核实为综合/通用站后保留。独立 2026-12-20 快照不套用默认旧黑名单或成人/BL 标记，仅按女频专站/别名/专用入口证据从原始 276 条筛至 211 条：排除 65 条，清理 105 条综合站的 268 个女频/言情/耽美等分类项；其中 `圣武书屋`、`西瓜看书`、`次元姬`、`ESJ Zone`、`顶点`、`25中文` 等综合站均予保留（有女频菜单项的仅清该项，其余不变；详见[快照说明](../dist/refresh-20261220/README.md)）。校验结果以 `reports/export_validation.json` 为准。
