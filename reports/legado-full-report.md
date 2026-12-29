# Legado #303 无引擎轻量验证本地合并报告

- 快照 SHA-256：`a21522c2f1c503592e05c0c6699de9547cfbd47d7443b50141d043e0d9fccf72`
- 上游提交：`8cd66ced42bb8452ae811859b49bcd8c62be4049`
- 验证模式：`network_search_detail_toc_random_chapter`（Python HTTP + 声明式规则求值；不执行 JS/不可信代码；不依赖阅读引擎/APK/模拟器/LegadoParser）
- 总书源：211；符合规则已运行：195；规则拒绝（保留供复核）：16；批次数：5
- 防重漏：重复/缺失索引 0；原字段保留：True
- 本地导入 JSON SHA-256：`8a51a32fd8cac62f767e722f65c6649d832600a41b37a1ea3414455f8b962406`
- 本地导入 JSON 含原始书源规则，仅保存在本机，不进入 CI 日志或上传制品。

## 网络连通分组（与抽检结果分开；网络问题单列保留）

| 网络分组 | 数量 |
| --- | ---: |
| 网络可达 | 138 |
| 网络异常 | 57 |
| 未判定 | 0 |

## 轻量抽检结果（网络连通、有效搜索、必要详情目录、随机一章有效正文）

| 抽检状态 | 数量 |
| --- | ---: |
| passed | 67 |
| failed | 36 |
| pending_review | 54 |
| not_run | 38 |

待复核显式保留：54 条；同步不误通过、不直接删除源。网络异常/未判定同样保留源，不追加自动网络标签。

## 待复核明细（未执行不可信代码，仅记录可验证范围）

| 快照索引 | 原因码 | 网络分组 |
| ---: | --- | --- |
| 4 | search_capability_missing | 网络可达 |
| 8 | search_capability_missing | 网络可达 |
| 11 | search_capability_missing | 网络可达 |
| 98 | search_capability_missing | 网络可达 |
| 119 | js_unsupported | 网络异常 |
| 121 | js_unsupported | 网络异常 |
| 122 | js_unsupported | 网络可达 |
| 123 | js_unsupported | 网络可达 |
| 126 | js_unsupported | 网络可达 |
| 128 | js_unsupported | 网络可达 |
| 129 | js_unsupported | 网络可达 |
| 130 | js_unsupported | 网络异常 |
| 133 | unsupported_rule | 网络可达 |
| 134 | js_unsupported | 网络可达 |
| 135 | js_unsupported | 网络可达 |
| 136 | js_unsupported | 网络可达 |
| 137 | js_unsupported | 网络可达 |
| 139 | js_unsupported | 网络可达 |
| 142 | js_unsupported | 网络异常 |
| 143 | js_unsupported | 网络可达 |
| 144 | js_unsupported | 网络可达 |
| 146 | js_unsupported | 网络可达 |
| 147 | js_unsupported | 网络可达 |
| 152 | js_unsupported | 网络异常 |
| 153 | js_unsupported | 网络异常 |
| 157 | js_unsupported | 网络可达 |
| 159 | js_unsupported | 网络异常 |
| 160 | js_unsupported | 网络异常 |
| 161 | unsupported_rule | 网络可达 |
| 168 | js_unsupported | 网络可达 |
| 169 | unsupported_rule | 网络可达 |
| 170 | js_unsupported | 网络可达 |
| 171 | js_unsupported | 网络异常 |
| 174 | unsupported_rule | 网络异常 |
| 179 | js_unsupported | 网络异常 |
| 180 | js_unsupported | 网络可达 |
| 182 | js_unsupported | 网络可达 |
| 183 | js_unsupported | 网络可达 |
| 184 | js_unsupported | 网络异常 |
| 188 | js_unsupported | 网络异常 |
| 189 | js_unsupported | 网络可达 |
| 191 | js_unsupported | 网络可达 |
| 192 | js_unsupported | 网络异常 |
| 199 | unsupported_rule | 网络可达 |
| 201 | js_unsupported | 网络可达 |
| 202 | js_unsupported | 网络异常 |
| 203 | js_unsupported | 网络异常 |
| 204 | js_unsupported | 网络可达 |
| 205 | js_unsupported | 网络异常 |
| 206 | js_unsupported | 网络异常 |
| 207 | js_unsupported | 网络可达 |
| 208 | js_unsupported | 网络异常 |
| 209 | js_unsupported | 网络可达 |
| 210 | js_unsupported | 网络可达 |

## 网络未判定明细

共 0 条未追加网络分组。

| 快照索引 | 网络状态 | 原因码 |
| ---: | --- | --- |

## 规则拒绝原因（非敏感，原条目保留供复核）

| 原因码 | 数量 |
| --- | ---: |
| AMBIGUOUS_RULE_TOC | 1 |
| CREDENTIALS_HEADER_UNPARSEABLE | 9 |
| CREDENTIALS_LOGIN_CHECK_JS | 2 |
| CREDENTIALS_LOGIN_JS | 1 |
| CREDENTIALS_LOGIN_UI | 2 |
| ENTRY_URL_OPTIONS_MALFORMED | 1 |
