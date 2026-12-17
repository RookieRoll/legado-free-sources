"""Build a native Xiangse snapshot from a checked subset of the text catalogue."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urljoin, urlsplit

from xiangse_extra import EXTRA, configure, directory
from legado_audit.publication import flagged
from legado_audit.sites import site_key
from legado_audit.verifier import HttpClient

# Every template has an explicit target. Do not convert arbitrary scripts from upstream.
# Source, search path, list, relative book link, table of contents, article.
ITEM = "//*[@class='item'][.//h3/a]"
BOOK = "//h3/a"
DIR = "//*[@id='list' or @class='dir']//li[a[@href]]"
CON = "//*[@class='con']"
GRID = "//table[contains(@class,'grid')]//tr[td/a]"
BOX = "//*[@class='bookbox'][.//h4/a]"
BODY = "//*[@id='content']"
MODULE = "/modules/article/search.php?searchkey=%@keyWord"
SEARCH = "/s.php?ie=utf-8&q=%@keyWord"
SITES = {
    "www.sudugu520.com": ("速读谷520", "/i/sor.aspx?key=%@keyWord", ITEM, BOOK, DIR, CON),
    "www.suduguu.com": ("速读谷·双U", "/i/sor.aspx?key=%@keyWord", ITEM, BOOK, DIR, CON),
    "www.sudugu.cc": ("速读谷·CC", "/fenlei/1/%@pageIndex/", ITEM, BOOK, DIR, CON),
    "www.bqquge.org": ("笔趣阁·BQQ", "/so/%@keyWord", ITEM, BOOK, DIR, CON),
    "www.biquge7.xyz": ("笔趣阁·7", "/search?keyword=%@keyWord&page=%@pageIndex", "//*[@class='tui_1_item']", "//*[@class='title']//a", "//*[@class='list']//li[a]", "//*[@class='text']"),
    "www.bqg9.xyz": ("笔趣阁·9", MODULE, GRID, "//td[1]/a", "//*[@id='list']//dd[a][position()>9]", BODY),
    "m.88xiaoshuo.net": ("88小说网", "/fenlei/1/%@pageIndex.html", "//ul[contains(@class,'list')]/li[.//p[@class='bookname']/a]", "//p[@class='bookname']/a", "//ul[@class='read']/li[a]", "//*[@class='content']"),
    "www.dongtanxs.com": ("东滩小说", SEARCH, BOX, "//h4/a", "//dl/dt[last()]/following-sibling::dd[a]", BODY),
    "www.rulianshi.cc": ("关于小说", SEARCH, BOX, "//h4/a", "//*[@class='listmain']//dd[a]", BODY),
    "www.xyetianlian.com": ("夜天连看", SEARCH, BOX, "//h4/a", "//*[@class='listmain']//dd[a][position()>12]", BODY),
    "www.aixiashu.la": ("爱下书网", MODULE, GRID, "//td[1]/a", "//*[@id='list']//dd[a][position()>9]", BODY),
    "www.35ge.info": ("空白小说", MODULE, "//*[@class='novelslist2']//li[.//a]", "//*[@class='s2']/a", "//*[@id='list']//dd[a]", BODY),
    "www.77shuku.info": ("东阳小说", MODULE, "//*[@class='BOX']//tr[td/a]", "//a[@class='red']", "//*[@class='zjlist']//dd[a]", "//*[@id='ChapterContents']"),
}


SITES.update({host: (v[1], *v[2:7]) for host,v in EXTRA.items()})


def template(host, stamp):
    name, query, rows, title, chapters, content = SITES[host]
    plain = {"www.77shuku.info", "www.35ge.info", "www.aixiashu.la", "www.rulianshi.cc",
             "www.dongtanxs.com", "www.xyetianlian.com"}
    base = ("http://" if host in plain else "https://") + host

    def action(key, **fields):
        return dict(actionID=key, parserID="DOM", host=base, validConfig="",
                    responseFormatType="html", **fields)

    info = dict(sourceName=name, sourceUrl=base, enable=1, weight="100", password="",
                miniAppVersion="2.53.2", sourceType="text", lastModifyTime=stamp,
                searchBook=action("searchBook", requestInfo=base+query, list=rows,
                                  bookName=title, detailUrl=title+"/@href"),
                bookDetail=action("bookDetail", bookName="//h1", author="//meta[@property='og:novel:author']/@content",
                                  cover="//meta[@property='og:image']/@content",
                                  desc="//meta[@property='og:description']/@content"),
                chapterList=action("chapterList", list=chapters, title="//a", url="//a/@href"),
                chapterContent=action("chapterContent", content=content,
                                      nextPageUrl="//a[contains(normalize-space(.),'下一页')]/@href",
                                      moreKeys={"maxPage": 8}))
    if host in EXTRA:
        return configure(host, info)
    if rows == ITEM:
        info["searchBook"].update(author="//*[@class='itemtxt']/p[2]/a", cover="//img/@src")
        info["bookDetail"]["bookName"] = "//h1/a"
        info["chapterList"].update(nextPageUrl="//*[@id='pages']//a[@class='gr']/@href",
                                   moreKeys={"maxPage": 40})
    if host == "www.bqquge.org":
        info["bookDetail"]["bookName"] = "//h1"
    if rows == BOX:
        info["bookDetail"]["bookName"] = "//meta[@property='og:novel:book_name']/@content"
    if host in {"www.sudugu.cc", "m.88xiaoshuo.net"}:
        world = info.pop("searchBook")
        world.update(actionID="bookWorld", _sIndex=0)
        info["bookWorld"] = {"玄幻": world}
    if host == "m.88xiaoshuo.net":
        info["chapterList"].update(nextPageUrl="//a[normalize-space(.)='下一页']/@href",
                                   moreKeys={"maxPage": 60})
    return info


def verify(host, rule, client):
    from lxml import html

    def load(url):
        if urlsplit(url).hostname != host:
            raise ValueError("unexpected host")
        r = client.fetch(url)
        if not r.ok or urlsplit(r.final_url).hostname != host:
            raise ValueError("http or redirect " + str(r.status))
        return r.final_url, html.fromstring(r.text)

    def first(node, xpath):
        values = node.xpath("." + xpath if xpath.startswith("/") and "|" not in xpath else xpath)
        if not values:
            return ""
        value = values[0]
        return (value if isinstance(value, str) else value.text_content()).strip()

    search = rule.get("searchBook") or next(iter(rule["bookWorld"].values()))
    url, root = load(search["requestInfo"].replace("%@pageIndex", "1").replace("%@keyWord", "剑"))
    matches = []
    for row in root.xpath(search["list"]):
        name = first(row, search["bookName"])
        link = first(row, search["detailUrl"])
        if link and name and ("bookWorld" in rule or "剑" in name) and not flagged(name):
            matches.append((name, urljoin(url, link)))
    if not matches:
        raise ValueError("no relevant results")

    def assess(name, link):
        url, detail = load(link)
        heading = first(detail, rule["bookDetail"]["bookName"])
        expected = re.split(r"[（(]| 作者", name.strip("《》"))[0].strip()
        if not expected or expected not in heading or flagged(heading):
            raise ValueError("detail mismatch")
        toc = rule["chapterList"]
        target = directory(host, url)
        if target != url:
            url, detail = load(target)
        chapters = detail.xpath(toc["list"])
        if len(chapters) < 5:
            raise ValueError("insufficient chapters")
        content = rule["chapterContent"]
        samples = []
        for index in (1, int(len(chapters)*0.8)):
            title = first(chapters[index], toc["title"])
            href = first(chapters[index], toc["url"])
            if not title or not href or flagged(title):
                raise ValueError("invalid chapter")
            u, page = load(urljoin(url, href))
            body = first(page, content["content"])
            if len(re.findall(r"[一-鿿]", body)) < 180 or re.search("付费阅读|请先登录|购买本章|订阅本章|本章为VIP", body):
                raise ValueError("failed content check")
            nxt = first(page, content["nextPageUrl"])
            if nxt and not samples:
                follow, extra = load(urljoin(u, nxt))
                if follow == u or len(first(extra, content["content"])) < 150:
                    raise ValueError("invalid continuation")
            samples.append(dict(index=index, characters=len(body), next_page=bool(nxt),
                                sha256=hashlib.sha256(body.encode()).hexdigest()))
        if samples[0]["sha256"] == samples[1]["sha256"]:
            raise ValueError("duplicate samples")
        return dict(domain=host, route="discovery" if "bookWorld" in rule else "search", matches=len(matches), chapters=len(chapters), samples=samples)

    failure = None
    for name, link in matches[:3]:
        try:
            return assess(name, link)
        except ValueError as error:
            failure = error
    raise failure


def check_sites():
    meta = json.loads(Path("dist/legado-free-text-sources.meta.json").read_bytes())
    allowed = {site_key(m["evidence"]["book_url"]) for m in meta["items"]}
    blocked = set(Path("tools/excluded_sites.txt").read_text("utf8").splitlines())
    client = HttpClient(timeout=9, max_retries=0)
    stamp = str(datetime.now(timezone.utc).timestamp())

    def run(host):
        if site_key(host) not in allowed or site_key(host) in blocked:
            return None
        rule = template(host, stamp)
        try:
            evidence = verify(host, rule, client)
            print(host, "passed", evidence["matches"], evidence["chapters"], flush=True)
            return rule, evidence
        except (ValueError, OSError, TypeError) as err:
            print(host, "skipped", str(err)[:70], flush=True)
            return None

    with ThreadPoolExecutor(max_workers=5) as pool:
        return [result for result in pool.map(run, SITES) if result]

def codec_from(path):
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    if hashlib.sha256(path.read_bytes()).hexdigest() != "8590a8ad5864c2766ad0b6005ddb8bc9e178a78f42e941874d7cdea8edf3c50f":
        raise ValueError("unexpected codec, see README for pinned release")
    loader = SourceFileLoader("xbs_codec", str(path))
    codec = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(codec)
    return codec


def publish(results, path):
    codec = codec_from(path)
    sources = {rule["sourceName"]: rule for rule, _ in results}
    if not results or len(results) != len(sources):
        raise ValueError("empty or duplicated snapshot")
    raw = json.dumps(sources, ensure_ascii=False, separators=(",", ":")).encode()
    encoded = codec.json2xbs_bytes(raw)
    if codec.xbs2json_bytes(encoded) != raw:
        raise ValueError("codec round trip failed")
    Path("dist/xiangse-text.xbs").write_bytes(encoded)
    summary = {"generated_at": datetime.now(timezone.utc).isoformat(),
               "sha256": hashlib.sha256(encoded).hexdigest(), "count": len(results),
               "ios_device_verified": False,
               "sites": {rule["sourceName"]: ev for rule, ev in results}}
    Path("reports/xiangse.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False)
                                            + "\n", encoding="utf8", newline="\n")
    print(list(sources), summary["sha256"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codec", required=True, type=Path)
    args = parser.parse_args()
    publish(check_sites(), args.codec)
