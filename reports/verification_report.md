# Legado 免费文字书源验证报告

- 生成时间 (UTC): 2026-12-17T03:21:09Z
- 安卓真机 Legado 验证: 未验证（未在安卓真机 Legado 上导入验证；仅以 HTTP 规则求值与内容校验确认。）

## 发布筛选前的验证统计

- 验证预算: {"max_sites": 0, "max_candidates": 0, "workers": 96, "refresh": false, "timeout": 6.0, "max_retries": 1, "host_min_interval": 0.5, "max_search_keywords": 2}
- raw_candidates_total: 110624
- prefilter_rejected_total: 11270
- eligible_text_candidates: 58761
- static_unsupported_candidates: 27774
- static_failed_candidates: 6434
- pending_candidates: 24553
- deduplicated_candidates: 40593
- duplicate_rule_groups: 23000
- duplicate_source_refs_preserved: 40593
- selected_sites: 6642
- skipped_sites_budget: 0
- attempted_candidates: 24553
- cached_results_reused: 24548
- passed_candidates: 1232
- failed_candidates: 27784
- unsupported_candidates: 29745
- unverified_candidates: 0
- usable_sites: 179
- unique_sites_normalized: 12233
- unique_sites_after_alias: 12186
- prefilter_reasons: {"non_text_keyword": 1543, "non_text_type": 9372, "invalid_url": 151, "missing_fields": 204}
- status_counts: {"unsupported": 29745, "failed": 27784, "passed": 1232}
- failure_categories: {"js_unsupported": 25953, "parse": 4970, "network": 16117, "unsupported": 3792, "empty_shell": 242, "other": 6451, "paywall": 4}
- failure_reasons: {"js_unsupported": 25953, "network": 6861, "missing_rule": 6434, "timeout": 4421, "search_empty": 3989, "unsupported_rule": 3792, "http_403": 2606, "http_404": 1422, "fields_empty": 337, "toc_too_few_chapters": 297, "detail_missing_author": 171, "rule_error": 163, "http_405": 115, "empty_shell": 103, "http_521": 98, "http_503": 82, "content_too_short": 80, "http_444": 79, "http_429": 66, "http_500": 46, "http_400": 46, "http_520": 45, "http_451": 40, "content_non_text": 39, "http_502": 39, "content_fetch_error": 31, "http_401": 27, "content_announcement": 20, "http_456": 19, "http_523": 19}
- 上游文件已加载: 1849；manifest 文件/仓库: 2066/360
- GitHub 发现: {"search_queries_total": 16, "search_queries_recorded": 16, "search_queries_ok": 16, "search_queries_failed": 0, "search_unique_repos": 358, "search_relevant_repos": 358, "search_relevant_repos_considered": 358, "search_relevant_repos_truncated_by_max_relevant": 0, "max_relevant": 0, "max_new_repos": 0, "new_repos_relevant_total": 353, "new_repos_selected": 353, "new_repos_sources_found": 161, "new_repos_no_sources": 189, "new_repos_failed": 3, "new_repos_partial_limited": 0, "new_repos_not_processed_limit": 0, "new_repos_skipped": 0, "new_repos_skipped_relevant": 0, "new_repos_from_prior_manifest_cache": 0, "new_repos_scanned_this_run": 6, "new_files_with_sources": 1841, "new_book_source_entries": 104752, "disposition_counts": {"no_sources_found": 189, "sources_found": 161, "failed": 3}, "remaining_not_processed_reason_counts": {}, "starting_repos_with_files": 6, "starting_repos_failed_or_unavailable": 1, "failed_search_queries": [], "not_selected_relevant_repos_sample": [], "all_relevant_repos_have_disposition": true, "search_relevant_repos_with_disposition": 358, "relevant_repo_disposition_total": 353, "relevant_repo_disposition_note": "every relevant non-starting repo has status/disposition; partial_limited/not_processed are NOT counted as no_sources"}

## 发布筛选

规则初选 179 条，按题材标记和访问域名一致性排除 106 条，合并同站入口 6 条。第一轮过滤后共 67 条，搜索 52 条，发现 15 条。

## 首页补查

67 站中有 66 个首页能读取。经核对分类和推荐链接，另排除 12 站，保留 55 站。天涯书库首页本轮未能确认。分类筛选不能保证逐本适用。

## 站外增量

[公开合集记录](public_feeds.json) 本轮新增 1 条，合并后共 56 条。见 [最新网站清单](../SITES.md)。

## 未支持规则复验

原批 29,745 条逐条复评，其中 8,631 条进入联网队列，覆盖 2,426 个候选站点。按站验证 6,323 条，同站已通过或同一入口无法访问的 2,308 条备选未重复请求。通过阅读路径并经筛选、首页复核和去重后新增 13 站，由 56 站增至 69 站。详见[复验统计](retry_summary.json)。未支持的动态脚本没有执行，网络失败不代表永久失效。仅匿名 HTTP 抽样，未在安卓真机导入。

## 扩展解析与二次复验

原批 29,745 条逐条复评，其中 9,321 条进入联网队列，覆盖 2,612 个候选站点。按站验证 6,803 条，同站已通过或同一入口无法访问的 2,518 条备选未重复请求。通过阅读路径并经筛选、首页复核和去重后新增 5 站，由 69 站增至 74 站。详见[复验统计](retry_expanded.json)。未支持的动态脚本没有执行，网络失败不代表永久失效。仅匿名 HTTP 抽样，未在安卓真机导入。
