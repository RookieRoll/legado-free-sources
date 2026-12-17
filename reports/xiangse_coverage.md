# 香色闺阁适配明细

2026-12-17 按阅读清单的正文域名核对。56 站中保留已有 13 站，本轮新增 36 站，合计 49 站。可搜索 27 站，另有 22 站从发现页进入。使用 [XBS 文件](../dist/xiangse-text.xbs) 时，发现类站点请打开对应分类。

## 阅读为什么保留 56 站

原始 110,624 条包括同站的多份规则。预筛排除 11,270 条，合并重复规则 40,593 条。剩下的 58,761 条中，29,745 条超出当前验证器支持范围，27,784 条验证失败，1,232 条通过。验证失败包括网络问题，未支持的规则主要依赖脚本。这两类均不代表原站永久不可用。

初选 179 条中，题材标记及访问域名不一致排除 106 条，同站入口合并 6 条，剩 67 站。首页分类和推荐复查再排除 12 站。公开合集增量 5,803 条中新增 1 个符合条件的站点，最终 56 站。见[筛选报告](verification_report.md)和[公开合集记录](public_feeds.json)。

本轮复核修正了将超时备注中 for 180000 ms 识别成 R18 的问题。该站首页另有明确的成人内容标记，继续排除。筛选以站点、规则和抽样为单位，无法覆盖全站所有书籍和日后更新。

## 已适配

逐站检查列表、详情、目录以及两章不同的正文。抽样位置是当前解析到的目录的第 2 章及约 80% 处，分页目录不代表全书进度。不同目录路径的站点只用本项目编写的字符串变换，验证端用 Python 对照，未执行外部书源脚本。旧版 13 站沿用上一批验证记录。详见[样本长度及摘要](xiangse.json)。尚未在 iOS 真机导入。

| 站名 | 域名 | 入口 | 本批变化 |
|---|---|---|---|
| 速读谷520 | www.sudugu520.com | 搜索 | 保留 |
| 速读谷·双U | www.suduguu.com | 搜索 | 保留 |
| 笔趣阁·7 | www.biquge7.xyz | 搜索 | 保留 |
| 笔趣阁·9 | www.bqg9.xyz | 搜索 | 保留 |
| 爱下书网 | www.aixiashu.la | 搜索 | 保留 |
| 空白小说 | www.35ge.info | 搜索 | 保留 |
| 东阳小说 | www.77shuku.info | 搜索 | 保留 |
| 笔趣阁·BQQ | www.bqquge.org | 搜索 | 保留 |
| 东滩小说 | www.dongtanxs.com | 搜索 | 保留 |
| 关于小说 | www.rulianshi.cc | 搜索 | 保留 |
| 夜天连看 | www.xyetianlian.com | 搜索 | 保留 |
| 速读谷·CC | www.sudugu.cc | 发现 · 玄幻 | 保留 |
| 88小说网 | m.88xiaoshuo.net | 发现 · 玄幻 | 保留 |
| 第四小说网 | www.04xiaoshuo.com | 搜索 | 新增 |
| 森林文学 | 23.224.242.55 | 搜索 | 新增 |
| 爱看小说 | m.2kk.la | 搜索 | 新增 |
| 看书小说 | www.2l3xs.cc | 发现 · 全部小说 | 新增 |
| 八零小说 | wap.80ge.info | 搜索 | 新增 |
| 82中文网 | m.82zg.com | 发现 · 玄幻 | 新增 |
| 笔趣阁·8 | www.8tsw.com | 发现 · 玄幻 | 新增 |
| 国学典籍 | ab.newdu.com | 发现 · 经部 | 新增 |
| 哎呦文学网 | www.auwxw.com | 发现 · 玄幻 | 新增 |
| 笔尖中文 | www.badaoge.la | 搜索 | 新增 |
| 大帝书阁 | www.bbqsk.info | 搜索 | 新增 |
| 笔趣阁·001 | www.biquge001.com | 发现 · 玄幻 | 新增 |
| 笔趣阁·345 | www.biquge345.com | 发现 · 玄幻 | 新增 |
| 笔趣阁·365 | www.biquge365.net | 发现 · 玄幻 | 新增 |
| 错层小说网 | www.cuoceng.org | 搜索 | 新增 |
| 得奇小说 | www.deqixs.org | 发现 · 玄幻 | 新增 |
| 饿狼小说 | m.elkoparts.info | 搜索 | 新增 |
| 爱奇文学 | m.i7wx.net | 发现 · 玄幻 | 新增 |
| 经典书库 | www.jingdianbook.com | 发现 · 武侠 | 新增 |
| 精品小说 | jpxs123.top | 发现 · 最新 | 新增 |
| 看小说网 | www.kanxiaoshuo.org | 搜索 | 新增 |
| 啃书网 | www.kenshuzw.la | 搜索 | 新增 |
| 顶点小说 | www.leshugu.info | 搜索 | 新增 |
| 元网小说 | metanetnovel.com | 发现 · 都市 | 新增 |
| 梦想家文学 | www.mxjtedu.com | 搜索 | 新增 |
| 全本同人 | qbtr.cc | 发现 · 常规 | 新增 |
| 平板电子书网 | wap.qiqixs.la | 发现 · 玄幻 | 新增 |
| 格格党 | www.rdqsdy.cc | 发现 · 玄幻 | 新增 |
| 无影小说网 | www.seying.cc | 发现 · 玄幻 | 新增 |
| 小说书城 | wap.shukuge.info | 搜索 | 新增 |
| 同人小说 | trxs.cc | 发现 · 同人 | 新增 |
| 无极书院 | m.wjzxchina.com | 搜索 | 新增 |
| 武侠小说网 | www.wuxiayue.com | 发现 · 玄幻 | 新增 |
| 快眼看书 | www.xbotaodz.info | 搜索 | 新增 |
| 言情小说 | m.xianqihaotianmi.org | 发现 · 推荐 | 新增 |
| 奇书网 | www.xqishuta.org | 搜索 | 新增 |

## 暂未收录

| 域名 | 原因 |
|---|---|
| ncode.syosetu.com | 搜索和章节使用不同域名，尚未适配跨域入口 |
| tiantangxiangzuoshenzhenwangyou.qwyd.net | 单本专站，未确认多书搜索或分类入口 |
| cn.zhys.tw | 章节或搜索请求返回 403 |
| www.lwshuku.org | 搜索入口返回 404 |
| tianyashuku.net | 分类请求未取得有效响应 |
| mip.shumw.com | 移动页复测返回 502 |
| wap.biqige.info | 移动页复测返回 502 |
