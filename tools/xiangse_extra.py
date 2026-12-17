"""Site-specific DOM rules. Never evaluate expressions from source feeds."""
import re


def expand(s):
    # Small shorthand for exact class tokens and element IDs in the table below.
    s = re.sub(r'(?<=/)@([\w-]+)', r"*[contains(concat(' ',normalize-space(@class),' '),' \1 ')]", s)
    return re.sub(r'#([\w-]+)', r"*[@id='\1']", s)


# @class and #id after a slash are expanded to XPath. A dash omits a field.
# base, name, search or browse URL, book rows, anchor, chapters, body,
# optional category, title selector, detail heading, directory URL substitution.
ROWS = """
https://www.04xiaoshuo.com 第四小说网 /search/?searchkey=%@keyWord //@item //dt/a //#content_1/a //#booktxt - - - /shu/=/indexlist/
http://23.224.242.55 森林文学 /ar.php?keyWord=%@keyWord //@txt-list-row5//li //@s2/a (//@section-list)[last()]/li //#content
http://m.2kk.la 爱看小说 /search.php?searchkey=%@keyWord //@hot_sale //a //#chapterlist/p //#chaptercontent - //p //@title $=all.html
https://www.2l3xs.cc 看书小说 /shuku/daquan_default_0_0_0_0_0_0_%@pageIndex.html //@writer_i_4 //a //@mulu//li //@yd_text2 全部小说 //@writer_name1//strong
http://wap.80ge.info 八零小说 /modules/article/search.php?searchkey=%@keyWord&searchtype=articlename //@line //a //dl/dd //#nr1 - - //title $=page-1.html
https://m.82zg.com 82中文网 /sort/1_%@pageIndex/ //@line //a[2] //@chapter//li //#nr1 玄幻 - - /book/=/2/
https://www.8tsw.com 笔趣阁·8 /xuanhuanxiaoshuo/ //@r//li //@s2/a //#list//dd[position()>9] //#content 玄幻
http://ab.newdu.com 国学典籍 /book/mlist-1-%@pageIndex.html //@news_list//li //a //@news_list//li //#detail_content 经部 //a/text() //#book_title//h2
https://www.auwxw.com 哎呦文学网 /aulist/玄幻.html //#ListContents/div //a //div[position()>4]/span[a] //#Lab_Contents 玄幻 //@right_wid//@fonttext //title /aubook/=/auchapter/
http://www.badaoge.la 笔尖中文 /modules/article/search.php?searchkey=%@keyWord //#hotcontent//@item //@image/a //#list//dd[position()>10] //#content - //dt/a
http://www.bbqsk.info 大帝书阁 /modules/article/search.php?searchkey=%@keyWord //@grid//tr //@even/a //#bgdiv//td //#content
http://www.biquge001.com 笔趣阁·001 /FenLei/1_%@pageIndex.htm //@r//li //@s2/a //#list//dd //#content 玄幻
https://www.biquge345.com 笔趣阁·345 /sort/1_%@pageIndex/ //@gengxin//li //@name/a //@info//li //@txt 玄幻
https://www.biquge365.net 笔趣阁·365 /sort/1_%@pageIndex/ //@gengxin//li //@name/a //@info//li //@txt 玄幻 - - /book/=/newbook/
https://www.cuoceng.org 错层小说网 /book/so/%@keyWord/%@pageIndex.html //@bookbox //@bookname/a //#allchapter//dd //#content - - - /book/=/book/chapter/
https://www.deqixs.org 得奇小说 /sort/1/%@pageIndex.html //@item //h3/a //#list//li //@con 玄幻
http://m.elkoparts.info 饿狼小说 /search.php?keyWord=%@keyWord //@txt-list-row5//li //a (//@section-list)[last()]/li //#content
http://m.i7wx.net 爱奇文学 /sort/1_%@pageIndex/ //@article|//@articlegeneral|//@full_content //h6/a //@chapters//li //#novelcontent 玄幻 - //@cataloginfo//h3 /book/=/read/
https://www.jingdianbook.com 经典书库 /wuxia/ //#class-list//dd //a //#book-index//dt //#content 武侠 - //#pagename//h2
https://jpxs123.top 精品小说 / //@bk //a //@clearfix/li //@read_chapterDetail 最新 //h3
https://www.kanxiaoshuo.org 看小说网 /search?keywords=%@keyWord //@list2 //h3/a //#chapter-ul//li //@reading-container - //h3 //title $=chapters
http://www.kenshuzw.la 啃书网 /modules/article/search.php?searchkey=%@keyWord //@search-list/li //@col-r//h3/a //@chapter-list/li //@article-con - - - $=0/
http://www.leshugu.info 顶点小说 /modules/article/search.php?searchtype=articlename&searchkey=%@keyWord //@grid//tr //td[1]/a //#at//td //#TextContent - - - digits=html
https://metanetnovel.com 元网小说 /cat/2 //@txt-list-row5//li //@s2/a (//@section-list)[last()]/li //#content 都市
http://www.mxjtedu.com 梦想家文学 /search.php?keyWord=%@keyWord //@txt-list-row5//li //@s2/a (//@section-list)[last()]/li //@content
https://qbtr.cc 全本同人 /changgui/index.html //@bk //a //@clearfix/li //@read_chapterDetail 常规 //h3
http://wap.qiqixs.la 平板电子书网 /xuanhuan/%@pageIndex.html //@line //a //dl/dd //#nr1 玄幻 - - $=page-1.html
https://www.rdqsdy.cc 格格党 /sort/1/%@pageIndex/ //ul/li[.//h2] //a //#ul_all_chapters/li //@content 玄幻 //h2
https://www.seying.cc 无影小说网 /xuanhuan/p%@pageIndex.html //@list-title//li //h2/a //@chapter-list//li //@chapter-content 玄幻
http://wap.shukuge.info 小说书城 /search?q=%@keyWord //@bookbox //h4/a //@book_last//dd //#chaptercontent - - //@title
http://trxs.cc 同人小说 /tongren/index.html //@bk //a //@clearfix/li //@read_chapterDetail 同人 //h3
http://m.wjzxchina.com 无极书院 /search/?q=%@keyWord //@B //dt/a //@MLlist/li //@TxtContent
https://www.wuxiayue.com 武侠小说网 /category/xuanhuan/%@pageIndex //@tjxs //@xsm/a //#directoryList//li //#txt 玄幻
http://www.xbotaodz.info 快眼看书 /modules/article/search.php?searchkey=%@keyWord //@librarylist//li //@info/span[1]/a //@fulldir//li //#chaptercontent - - //title
http://m.xianqihaotianmi.org 言情小说 / //@hot_sale //a //#chapterlist//p //#chaptercontent 推荐 //@title - details=all
http://www.xqishuta.org 奇书网 /search.html?searchkey=%@keyWord //@grid//tr //@even/a //@pc_list//li //#content1 - - - digits=du
"""

EXTRA = {base.split("//")[1]: (base, *fields) for base, *fields in
         (line.split() for line in ROWS.strip().splitlines())}


def directory(host, url):
    spec = EXTRA.get(host, ())
    if len(spec) < 11 or spec[10] == '-':
        return url
    old, new = spec[10].split('=')
    if old == 'details':
        return url.replace('/book/', '/book_')+'all.html'
    if old == 'digits':
        code = re.search(r"(\d+)\D*$",url)[1]
        return spec[0] + f'/{new}/{int(code)//1000}/{code}/'
    if old.endswith('$'):
        return url.removesuffix(old[:-1]) + new
    return url.replace(old, new, 1)


def configure(host, rule):
    base, name, query, row, link, chapters, body, category, title, heading, change = (EXTRA[host]+('-',)*4)[:11]
    search = rule['searchBook']
    search.update(host=base, requestInfo=base+query, list=expand(row),
                  bookName=expand(link if title == '-' else title), detailUrl=expand(link)+"/@href")
    if category != '-':
        rule['bookWorld'] = {category: rule.pop('searchBook')}
        search.update(actionID='bookWorld', _sIndex=0)
    rule['sourceUrl'] = base
    for key in ('bookDetail','chapterList','chapterContent'):
        rule[key]['host'] = base
    rule['bookDetail']['bookName'] = expand(heading) if heading != '-' else '//h1|//meta[@property="og:novel:book_name"]/@content'
    toc = rule['chapterList']
    toc.update(list=expand(chapters)+'[.//a[@href]]',nextPageUrl="//a[normalize-space(.)='下一页']/@href",moreKeys={"maxPage":60})
    if chapters.endswith('/a'):
        toc.update(list=expand(chapters)+'[@href]', title='.', url='./@href')
    if change != '-':
        old, new = change.split('=')
        if old == 'details':
            expr = 'result.replace("/book/", "/book_") + "all.html"'
        elif old == 'digits':
            expr = f'"{base}/{new}/" + Math.floor(result.match(/(\\d+)\\D*$/)[1]/1000) + "/" + result.match(/(\\d+)\\D*$/)[1] + "/"'
        elif old.endswith('$'):
            suffix = old[:-1]
            expr = f'result.slice(0,-{len(suffix)})' if suffix else 'result'
            expr += f' + "{new}"'
        else:
            expr = f'result.replace("{old}", "{new}")'
        toc['requestInfo'] = '@js:\nreturn ' + expr + ';'
    rule['chapterContent']['content'] = expand(body)
    return rule
