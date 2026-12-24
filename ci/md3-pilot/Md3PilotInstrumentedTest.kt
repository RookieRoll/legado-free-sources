package io.legado.app

import android.os.Build
import android.os.SystemClock
import android.webkit.WebView
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import io.legado.app.data.entities.BookChapter
import io.legado.app.data.entities.BookSource
import io.legado.app.data.entities.rule.BookInfoRule
import io.legado.app.data.entities.rule.ContentRule
import io.legado.app.data.entities.rule.ExploreRule
import io.legado.app.data.entities.rule.SearchRule
import io.legado.app.data.entities.rule.TocRule
import io.legado.app.exception.ContentEmptyException
import io.legado.app.exception.NoStackTraceException
import io.legado.app.exception.TocEmptyException
import io.legado.app.model.webBook.WebBook
import io.legado.app.utils.GSON
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.TimeoutCancellationException
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.json.JSONArray
import org.json.JSONObject
import org.junit.AfterClass
import org.junit.Before
import org.junit.BeforeClass
import org.junit.Test
import org.junit.runner.RunWith
import java.io.BufferedReader
import java.io.File
import java.io.InputStreamReader
import java.io.InterruptedIOException
import java.net.ConnectException
import java.net.InetAddress
import java.net.ServerSocket
import java.net.SocketTimeoutException
import java.net.UnknownHostException
import java.nio.charset.StandardCharsets
import java.time.Instant
import java.util.Locale
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import javax.net.ssl.SSLException

private const val CASE_TIMEOUT_MS = 60_000L
private const val SAMPLE_TIMEOUT_MS = 60_000L
private const val DEFAULT_KEYWORD = "诡秘之主"

private class PilotRejection(val category: String) : Exception(category)

private data class ChainStats(
    val chapterCount: Int,
    val chapterPositions: List<String>,
    val contentMarkersMatched: Int,
    val expectedChapterCount: Int?,
    val expectedMarkerCount: Int?,
)

private data class PilotCase(
    val id: String,
    val kind: String,
    val engine: String,
    val entry: String,
    val status: String,
    val classification: String,
    val expectedClassification: String? = null,
    val expectedStage: String? = null,
    val observedStage: String? = null,
    val requiredRequestHitsMatched: Boolean? = null,
    val expectedChapterCount: Int? = null,
    val expectedMarkerCount: Int? = null,
    val chapterCount: Int? = null,
    val chapterPositions: List<String>? = null,
    val contentMarkersMatched: Int? = null,
    val durationMs: Long = 0,
)

private data class SampleSpec(
    val id: String,
    val mode: String,
    val entry: String,
    val keyword: String,
    val exploreUrl: String,
    val source: BookSource,
)

private object PilotRuntime {
    @Volatile
    private var serverRef: PilotServer? = null
    private val cases = ArrayList<PilotCase>()

    @Synchronized
    fun ensureServer(): PilotServer {
        serverRef?.let { return it }
        return PilotServer().also { serverRef = it }
    }

    @Synchronized
    fun record(case: PilotCase) {
        cases.add(case)
    }

    @Synchronized
    fun finish() {
        try {
            writeSummary()
        } finally {
            serverRef?.stop()
        }
    }

    private fun writeSummary() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val context = instrumentation.targetContext
        val args = InstrumentationRegistry.getArguments()
        val directory = context.getExternalFilesDir(null) ?: context.filesDir
        directory.mkdirs()
        val webPackage = try {
            WebView.getCurrentWebViewPackage()
        } catch (_: Throwable) {
            null
        }
        val positive = cases.filter { it.kind == "positive" }
        val negative = cases.filter { it.kind == "negative" }
        val samples = cases.filter { it.kind == "sample" }
        val summary = JSONObject()
            .put("schema_version", 1)
            .put("generated_at", Instant.now().toString())
            .put("upstream_commit", args.getString("md3Upstream") ?: "unknown")
            .put("device", JSONObject()
                .put("sdk_int", Build.VERSION.SDK_INT)
                .put("webview_package", webPackage?.packageName ?: "unknown")
                .put("webview_version", webPackage?.versionName ?: "unknown"))
            .put("summary", JSONObject()
                .put("self_total", positive.size + negative.size)
                .put("positive_passed", positive.count { it.status == "PASS" })
                .put("negative_passed", negative.count { it.status == "PASS" })
                .put("sample_total", samples.size)
                .put("sample_passed", samples.count { it.status == "PASS" })
                .put("sample_failed", samples.count { it.status == "FAIL" }))
            .put("only_summary_no_content", true)
        val array = JSONArray()
        cases.forEach { item ->
            val obj = JSONObject()
                .put("id", item.id)
                .put("kind", item.kind)
                .put("engine", item.engine)
                .put("entry", item.entry)
                .put("status", item.status)
                .put("classification", item.classification)
                .put("duration_ms", item.durationMs)
            item.expectedClassification?.let { obj.put("expected_classification", it) }
            item.expectedStage?.let { obj.put("expected_stage", it) }
            item.observedStage?.let { obj.put("observed_stage", it) }
            item.requiredRequestHitsMatched?.let { obj.put("required_request_hits_matched", it) }
            item.expectedChapterCount?.let { obj.put("expected_chapter_count", it) }
            item.expectedMarkerCount?.let { obj.put("expected_marker_count", it) }
            item.chapterCount?.let { obj.put("chapter_count", it) }
            item.chapterPositions?.let { obj.put("chapter_positions", JSONArray(it)) }
            item.contentMarkersMatched?.let { obj.put("content_markers_matched", it) }
            array.put(obj)
        }
        summary.put("cases", array)
        File(directory, "md3-pilot-summary.json")
            .writeText(summary.toString(2), StandardCharsets.UTF_8)
    }
}

private class PilotServer {
    private val socket = ServerSocket(0, 50, InetAddress.getByName("127.0.0.1"))
    private val workers: ExecutorService = Executors.newCachedThreadPool()
    private val hits = ConcurrentHashMap<String, Int>()
    private val running = AtomicBoolean(true)
    val port: Int = socket.localPort

    private val acceptThread = Thread(Runnable { acceptLoop() }, "md3-pilot-http").apply {
        isDaemon = true
        start()
    }

    fun reset() {
        hits.clear()
    }

    fun hitCount(path: String): Int = hits[path] ?: 0

    fun stop() {
        running.set(false)
        runCatching { socket.close() }
        workers.shutdownNow()
    }

    private fun acceptLoop() {
        while (running.get()) {
            try {
                val client = socket.accept()
                workers.execute {
                    try {
                        client.use { serve(it) }
                    } catch (_: Throwable) {
                        // A broken browser connection must not affect another case.
                    }
                }
            } catch (_: Throwable) {
                if (!running.get()) return
            }
        }
    }

    private fun serve(client: java.net.Socket) {
        client.soTimeout = 5000
        val reader = BufferedReader(InputStreamReader(client.getInputStream(), StandardCharsets.UTF_8))
        val requestLine = reader.readLine() ?: return
        while (true) {
            val line = reader.readLine() ?: break
            if (line.isEmpty()) break
        }
        val target = requestLine.split(" ").getOrNull(1) ?: return
        val path = target.substringBefore('?')
        val query = target.substringAfter('?', "")
        hits.merge(path, 1) { old, added -> old + added }
        val (status, body) = respond(path, query)
        val bytes = body.toByteArray(StandardCharsets.UTF_8)
        val reason = when (status) {
            200 -> "OK"
            204 -> "No Content"
            400 -> "Bad Request"
            403 -> "Forbidden"
            404 -> "Not Found"
            else -> "Error"
        }
        val header = "HTTP/1.1 $status $reason\r\n" +
            "Content-Type: text/html; charset=utf-8\r\n" +
            "Content-Length: ${bytes.size}\r\n" +
            "Cache-Control: no-store\r\n" +
            "Connection: close\r\n\r\n"
        val output = client.getOutputStream()
        output.write(header.toByteArray(StandardCharsets.US_ASCII))
        if (bytes.isNotEmpty()) output.write(bytes)
        output.flush()
    }

    private fun respond(path: String, query: String): Pair<Int, String> = when {
        path == "/favicon.ico" -> 204 to ""
        path == "/static/search" -> if (query.contains("q=STATICQ")) 200 to staticSearchPage else 400 to "bad query"
        path == "/static/book/1" -> 200 to detailPage("STATIC_DETAIL", "STATIC_AUTHOR", "/static/toc/1")
        path == "/static/toc/1" -> 200 to tocPage("static", 7)
        path.startsWith("/static/chapter/") -> {
            val number = path.substringAfterLast('/').toIntOrNull()
            if (number in 1..7) 200 to chapterPage("STATIC_BODY_${number}_TOKEN") else 404 to "missing"
        }
        path == "/neg/search" -> 200 to "<html><body><div id=\"empty\">no results</div></body></html>"
        path == "/js/search" -> if (query.contains("q=JSQ") && query.contains("token=7")) {
            200 to jsSearchPage
        } else {
            403 to "token or query rejected"
        }
        path == "/js/book/1" -> 200 to detailPage("JSDETAIL", "JSAUTHOR", "/js/toc/1")
        path == "/js/toc/1" -> 200 to tocPage("js", 5)
        path.startsWith("/js/chapter/") -> {
            val number = path.substringAfterLast('/').toIntOrNull()
            if (number in 1..5) 200 to chapterPage("JS_BODY_${number}_TOKEN") else 404 to "missing"
        }
        path == "/web/explore" -> 200 to webExplorePage
        path == "/web/book/1" -> 200 to detailPage("WEBDETAIL", "WEB_AUTHOR", "/web/toc/1")
        path == "/web/toc/1" -> 200 to tocPage("web", 5)
        path.startsWith("/web/chapter/") -> {
            val number = path.substringAfterLast('/').toIntOrNull()
            if (number in 1..5) 200 to chapterPage("WEB_BODY_${number}_TOKEN") else 404 to "missing"
        }
        else -> 404 to "missing"
    }
}

private val staticSearchPage = """
    <html><body><ul class="results"><li>
      <h2>STATIC_BOOK</h2><span class="author">STATIC_AUTHOR</span>
      <a href="/static/book/1">detail</a>
    </li></ul></body></html>
""".trimIndent()

private val jsSearchPage = """
    <html><body><ul>
      <li class="js-item" data-name="JSBOOK" data-author="JSAUTHOR"><a href="/js/book/1">detail</a></li>
    </ul></body></html>
""".trimIndent()

private fun detailPage(title: String, author: String, tocPath: String): String = """
    <html><body><h1>$title</h1><span class="author">$author</span>
    <a class="toc" href="$tocPath">toc</a></body></html>
""".trimIndent()

private fun tocPage(prefix: String, count: Int): String = buildString {
    append("<html><body><ol class=\"chapters\">")
    for (index in 1..count) {
        append("<li><a href=\"/$prefix/chapter/$index\">Chapter $index</a></li>")
    }
    append("</ol></body></html>")
}

private fun chapterPage(marker: String): String =
    "<html><body><div id=\"content\">$marker</div></body></html>"

private val webExplorePage = """
    <!doctype html><html><head><meta charset="utf-8"><title>pilot-web</title></head><body>
    <div id="mount"></div>
    <script>
    window.setTimeout(function () {
      var letters = [87,69,66,79,79,75];
      var name = letters.map(function (c) { return String.fromCharCode(c); }).join("");
      var list = document.createElement("ul");
      list.id = "results";
      var item = document.createElement("li");
      item.className = "web-item";
      var heading = document.createElement("h2");
      heading.textContent = name;
      item.appendChild(heading);
      var link = document.createElement("a");
      link.href = "/web/book/1";
      link.textContent = "detail";
      item.appendChild(link);
      var author = document.createElement("span");
      author.className = "author";
      author.textContent = "WEB_AUTHOR";
      item.appendChild(author);
      list.appendChild(item);
      document.getElementById("mount").appendChild(list);
    }, 200);
    </script></body></html>
""".trimIndent()

@RunWith(AndroidJUnit4::class)
class Md3PilotInstrumentedTest {
    private lateinit var server: PilotServer

    @Before
    fun setUp() {
        server = PilotRuntime.ensureServer()
        server.reset()
    }

    @Test
    fun static_search_chain() {
        val source = staticSource()
        runPositive("static_search_chain", "STATIC", "search") {
            val stats = executeChain(
                source = source,
                entry = "search",
                query = "STATICQ",
                expectedBookName = "STATIC_BOOK",
                expectedDetailName = "STATIC_DETAIL",
                expectedChapterCount = 7,
                expectedMarkers = mapOf(
                    0 to "STATIC_BODY_1_TOKEN",
                    3 to "STATIC_BODY_4_TOKEN",
                    6 to "STATIC_BODY_7_TOKEN",
                ),
                requireMarkers = true,
            )
            assertHits(
                mapOf(
                    "/static/search" to 1,
                    "/static/book/1" to 1,
                    "/static/toc/1" to 1,
                    "/static/chapter/1" to 1,
                    "/static/chapter/4" to 1,
                    "/static/chapter/7" to 1,
                ),
            )
            stats
        }
    }

    @Test
    fun js_search_chain() {
        val source = jsSource()
        runPositive("js_search_chain", "JS", "search") {
            val stats = executeChain(
                source = source,
                entry = "search",
                query = "JSQ",
                expectedBookName = "JSBOOK",
                expectedDetailName = "JSDETAIL",
                expectedChapterCount = 5,
                expectedMarkers = mapOf(
                    0 to "JS_BODY_1_TOKEN",
                    2 to "JS_BODY_3_TOKEN",
                    4 to "JS_BODY_5_TOKEN",
                ),
                requireMarkers = true,
            )
            assertHits(
                mapOf(
                    "/js/search" to 1,
                    "/js/book/1" to 1,
                    "/js/toc/1" to 1,
                    "/js/chapter/1" to 1,
                    "/js/chapter/3" to 1,
                    "/js/chapter/5" to 1,
                ),
            )
            stats
        }
    }

    @Test
    fun webview_explore_chain() {
        val source = webviewSource()
        runPositive("webview_explore_chain", "WEBVIEW", "explore") {
            val stats = executeChain(
                source = source,
                entry = "explore",
                query = source.exploreUrl.orEmpty(),
                expectedBookName = "WEBOOK",
                expectedDetailName = "WEBDETAIL",
                expectedChapterCount = 5,
                expectedMarkers = mapOf(
                    0 to "WEB_BODY_1_TOKEN",
                    2 to "WEB_BODY_3_TOKEN",
                    4 to "WEB_BODY_5_TOKEN",
                ),
                requireMarkers = true,
            )
            assertHits(
                mapOf(
                    "/web/explore" to 1,
                    "/web/book/1" to 1,
                    "/web/toc/1" to 1,
                    "/web/chapter/1" to 1,
                    "/web/chapter/3" to 1,
                    "/web/chapter/5" to 1,
                ),
            )
            stats
        }
    }

    @Test
    fun negative_empty_content_classified() {
        val source = staticSource().copy(ruleContent = ContentRule(content = "div#missing@text"))
        expectRejected(
            id = "negative_empty_content",
            engine = "STATIC",
            entry = "search",
            expectedCategory = "CONTENT_EMPTY",
            expectedStage = "content",
            requiredHits = mapOf(
                "/static/search" to 1,
                "/static/book/1" to 1,
                "/static/toc/1" to 1,
                "/static/chapter/1" to 1,
            ),
        ) { onStage ->
            executeChain(
                source = source,
                entry = "search",
                query = "STATICQ",
                expectedBookName = "STATIC_BOOK",
                expectedDetailName = "STATIC_DETAIL",
                expectedChapterCount = 7,
                expectedMarkers = null,
                requireMarkers = false,
                onStage = onStage,
            )
        }
    }

    @Test
    fun negative_empty_search_classified() {
        val source = staticSource().copy(searchUrl = "${base()}/neg/search?q={{key}}")
        expectRejected(
            id = "negative_empty_search",
            engine = "STATIC",
            entry = "search",
            expectedCategory = "SEARCH_EMPTY",
            expectedStage = "search",
            requiredHits = mapOf("/neg/search" to 1),
        ) { onStage ->
            onStage("search")
            val books = WebBook.searchBookAwait(source, "NEGQ")
            requirePilot(books.isNotEmpty(), "SEARCH_EMPTY")
        }
    }

    @Test
    fun snapshot_samples() {
        val samples = loadSamples()
        for (sample in samples) {
            val started = SystemClock.elapsedRealtime()
            try {
                val stats = runBlocking {
                    withTimeout(SAMPLE_TIMEOUT_MS) {
                        executeChain(
                            source = sample.source,
                            entry = sample.entry,
                            query = if (sample.entry == "search") sample.keyword else sample.exploreUrl,
                            expectedBookName = null,
                            expectedDetailName = null,
                            expectedChapterCount = null,
                            expectedMarkers = null,
                            requireMarkers = false,
                        )
                    }
                }
                PilotRuntime.record(
                    PilotCase(
                        id = sample.id,
                        kind = "sample",
                        engine = sample.mode.uppercase(Locale.US),
                        entry = sample.entry,
                        status = "PASS",
                        classification = "OK",
                        chapterCount = stats.chapterCount,
                        chapterPositions = stats.chapterPositions,
                        contentMarkersMatched = stats.contentMarkersMatched,
                        durationMs = SystemClock.elapsedRealtime() - started,
                    ),
                )
            } catch (error: Throwable) {
                PilotRuntime.record(
                    PilotCase(
                        id = sample.id,
                        kind = "sample",
                        engine = sample.mode.uppercase(Locale.US),
                        entry = sample.entry,
                        status = "FAIL",
                        classification = classify(error),
                        durationMs = SystemClock.elapsedRealtime() - started,
                    ),
                )
            }
        }
    }

    private fun base(): String = "http://127.0.0.1:${server.port}"

    private fun staticSource(): BookSource = BookSource(
        bookSourceUrl = "${base()}/static",
        bookSourceName = "pilot-static",
        searchUrl = "${base()}/static/search?q={{key}}",
        ruleSearch = SearchRule(
            bookList = "ul.results > li",
            name = "h2@text",
            author = ".author@text",
            bookUrl = "a@href",
        ),
        ruleBookInfo = BookInfoRule(
            name = "h1@text",
            author = ".author@text",
            tocUrl = "a.toc@href",
            canReName = "true",
        ),
        ruleToc = TocRule(
            chapterList = "ol.chapters li",
            chapterName = "a@text",
            chapterUrl = "a@href",
        ),
        ruleContent = ContentRule(content = "div#content@text"),
    )

    private fun jsSource(): BookSource = BookSource(
        bookSourceUrl = "${base()}/js",
        bookSourceName = "pilot-js",
        searchUrl = "${base()}/js/search?q={{key}}&token={{String(3+4)}}",
        ruleSearch = SearchRule(
            bookList = "li.js-item",
            name = "@js:result.attr('data-name')",
            author = "@js:result.attr('data-author')",
            bookUrl = "a@href",
        ),
        ruleBookInfo = BookInfoRule(
            name = "@js:result.split('<h1>')[1].split('</h1>')[0]",
            author = ".author@text",
            tocUrl = "a.toc@href",
            canReName = "true",
        ),
        ruleToc = TocRule(
            chapterList = "ol.chapters li",
            chapterName = "@js:result.select('a').text()",
            chapterUrl = "a@href",
        ),
        ruleContent = ContentRule(
            content = "@js:result.split('<div id=\"content\">')[1].split('</div>')[0]",
        ),
    )

    private fun webviewSource(): BookSource = BookSource(
        bookSourceUrl = "${base()}/web",
        bookSourceName = "pilot-webview",
        exploreUrl = "${base()}/web/explore,{\"webView\":true,\"webViewDelayTime\":1000}",
        ruleExplore = ExploreRule(
            bookList = "ul#results > li.web-item",
            name = "h2@text",
            author = ".author@text",
            bookUrl = "a@href",
        ),
        ruleBookInfo = BookInfoRule(
            name = "h1@text",
            author = ".author@text",
            tocUrl = "a.toc@href",
            canReName = "true",
        ),
        ruleToc = TocRule(
            chapterList = "ol.chapters li",
            chapterName = "a@text",
            chapterUrl = "a@href",
        ),
        ruleContent = ContentRule(content = "div#content@text"),
    )

    private suspend fun executeChain(
        source: BookSource,
        entry: String,
        query: String,
        expectedBookName: String?,
        expectedDetailName: String?,
        expectedChapterCount: Int?,
        expectedMarkers: Map<Int, String>?,
        requireMarkers: Boolean,
        minChapters: Int = 3,
        onStage: ((String) -> Unit)? = null,
    ): ChainStats {
        onStage?.invoke(if (entry == "search") "search" else "explore")
        val books = when (entry) {
            "search" -> WebBook.searchBookAwait(source, query)
            "explore" -> WebBook.exploreBookAwait(source, query)
            else -> throw PilotRejection("UNSUPPORTED_ENTRY")
        }
        requirePilot(books.isNotEmpty(), if (entry == "search") "SEARCH_EMPTY" else "EXPLORE_EMPTY")
        val first = books.first()
        val book = first.toBook()
        if (expectedBookName != null) {
            requirePilot(first.name == expectedBookName, "BOOK_NAME_MISMATCH")
        }
        onStage?.invoke("detail")
        WebBook.getBookInfoAwait(source, book)
        if (expectedDetailName != null) {
            requirePilot(book.name == expectedDetailName, "DETAIL_NAME_MISMATCH")
        }
        onStage?.invoke("toc")
        val tocResult = WebBook.getChapterListAwait(source, book)
        val chapters: List<BookChapter> = tocResult.getOrElse { throw it }
        requirePilot(chapters.size >= minChapters && chapters.size >= 3, "TOC_TOO_SHORT")
        if (expectedChapterCount != null) {
            requirePilot(chapters.size == expectedChapterCount, "TOC_COUNT_MISMATCH")
        }
        val picks = listOf(
            "early" to 0,
            "mid" to chapters.size / 2,
            "late" to chapters.lastIndex,
        )
        requirePilot(picks.map { it.second }.distinct().size == 3, "TOC_TOO_SHORT")
        var markers = 0
        for ((position, index) in picks) {
            val chapter = chapters[index]
            val nextChapterUrl = chapters.getOrNull(index + 1)?.url
            val markerCategory = "CONTENT_MARKER_MISSING_${position.uppercase(Locale.US)}"
            onStage?.invoke("content")
            val content = WebBook.getContentAwait(
                bookSource = source,
                book = book,
                bookChapter = chapter,
                nextChapterUrl = nextChapterUrl,
                needSave = false,
            )
            if (requireMarkers) {
                requirePilot(expectedMarkers != null && expectedMarkers.size == 3, "CONTENT_MARKERS_INVALID")
                val expected = expectedMarkers!![index]
                requirePilot(expected != null, markerCategory)
                requirePilot(content.contains(expected!!), markerCategory)
            } else {
                requirePilot(content.isNotBlank(), "CONTENT_UNEXPECTEDLY_EMPTY")
            }
            markers++
        }
        return ChainStats(
            chapterCount = chapters.size,
            chapterPositions = picks.map { it.first },
            contentMarkersMatched = markers,
            expectedChapterCount = expectedChapterCount,
            expectedMarkerCount = if (requireMarkers) 3 else null,
        )
    }

    private fun runPositive(
        id: String,
        engine: String,
        entry: String,
        block: suspend () -> ChainStats,
    ) {
        val started = SystemClock.elapsedRealtime()
        try {
            val stats = runBlocking {
                withTimeout(CASE_TIMEOUT_MS) { block() }
            }
            PilotRuntime.record(
                PilotCase(
                    id = id,
                    kind = "positive",
                    engine = engine,
                    entry = entry,
                    status = "PASS",
                    classification = "OK",
                    expectedChapterCount = stats.expectedChapterCount,
                    expectedMarkerCount = stats.expectedMarkerCount,
                    chapterCount = stats.chapterCount,
                    chapterPositions = stats.chapterPositions,
                    contentMarkersMatched = stats.contentMarkersMatched,
                    durationMs = SystemClock.elapsedRealtime() - started,
                ),
            )
        } catch (error: Throwable) {
            val category = classify(error)
            PilotRuntime.record(
                PilotCase(
                    id = id,
                    kind = "positive",
                    engine = engine,
                    entry = entry,
                    status = "FAIL",
                    classification = category,
                    durationMs = SystemClock.elapsedRealtime() - started,
                ),
            )
            throw AssertionError("pilot case $id failed: $category")
        }
    }

    private fun expectRejected(
        id: String,
        engine: String,
        entry: String,
        expectedCategory: String,
        expectedStage: String,
        requiredHits: Map<String, Int>,
        block: suspend ((String) -> Unit) -> Unit,
    ) {
        val started = SystemClock.elapsedRealtime()
        val stage = arrayOf("not_started")
        var observed: Throwable? = null
        try {
            runBlocking {
                withTimeout(CASE_TIMEOUT_MS) {
                    block { stage[0] = it }
                }
            }
        } catch (error: Throwable) {
            observed = error
        }
        val observedStage = stage[0]
        val hitsMatched = requiredHits.all { (path, count) -> server.hitCount(path) >= count }
        if (observed == null) {
            PilotRuntime.record(
                PilotCase(
                    id = id,
                    kind = "negative",
                    engine = engine,
                    entry = entry,
                    status = "FAIL",
                    classification = "EXPECTED_REJECTION_NOT_OBSERVED",
                    expectedClassification = expectedCategory,
                    expectedStage = expectedStage,
                    observedStage = observedStage,
                    requiredRequestHitsMatched = hitsMatched,
                    durationMs = SystemClock.elapsedRealtime() - started,
                ),
            )
            throw AssertionError("pilot negative case $id was not rejected")
        }
        val category = classify(observed)
        val passed = category == expectedCategory && observedStage == expectedStage && hitsMatched
        PilotRuntime.record(
            PilotCase(
                id = id,
                kind = "negative",
                engine = engine,
                entry = entry,
                status = if (passed) "PASS" else "FAIL",
                classification = category,
                expectedClassification = expectedCategory,
                expectedStage = expectedStage,
                observedStage = observedStage,
                requiredRequestHitsMatched = hitsMatched,
                durationMs = SystemClock.elapsedRealtime() - started,
            ),
        )
        if (!passed) {
            throw AssertionError(
                "pilot negative case $id got $observedStage/$category hitsMatched=$hitsMatched; " +
                    "expected $expectedStage/$expectedCategory",
            )
        }
    }

    private fun assertHits(expected: Map<String, Int>) {
        for ((path, count) in expected) {
            requirePilot(server.hitCount(path) >= count, "REQUEST_PATH_MISMATCH")
        }
    }

    private fun requirePilot(condition: Boolean, category: String) {
        if (!condition) throw PilotRejection(category)
    }

    private fun classify(error: Throwable): String = when (error) {
        is PilotRejection -> error.category
        is TimeoutCancellationException, is SocketTimeoutException, is InterruptedIOException -> "TIMEOUT"
        is UnknownHostException -> "DNS_ERROR"
        is SSLException -> "TLS_ERROR"
        is ConnectException -> "CONNECT_ERROR"
        is ContentEmptyException -> "CONTENT_EMPTY"
        is TocEmptyException -> "TOC_EMPTY"
        is CancellationException -> "CANCELLED"
        is NoStackTraceException -> {
            val message = error.message.orEmpty()
            when {
                message.contains("timeout", ignoreCase = true) -> "TIMEOUT"
                message.contains("内容为空") -> "CONTENT_EMPTY"
                message.contains("目录") -> "TOC_EMPTY"
                else -> "RULE_ERROR"
            }
        }
        is AssertionError -> "ASSERTION_MISMATCH"
        else -> "ENGINE_ERROR_" + error.javaClass.simpleName
    }

    private fun loadSamples(): List<SampleSpec> {
        val path = InstrumentationRegistry.getArguments().getString("md3Samples") ?: return emptyList()
        if (path.isBlank()) return emptyList()
        val file = File(path)
        if (!file.isFile) throw AssertionError("pilot sample plan is missing")
        val array = JSONArray(file.readText(StandardCharsets.UTF_8))
        val result = ArrayList<SampleSpec>()
        for (index in 0 until array.length()) {
            val obj = array.getJSONObject(index)
            val entry = obj.getString("entry")
            if (entry != "search" && entry != "explore") {
                throw AssertionError("pilot sample entry is invalid")
            }
            val source = GSON.fromJson(
                obj.getJSONObject("source").toString(),
                BookSource::class.java,
            )
            result.add(
                SampleSpec(
                    id = obj.getString("id"),
                    mode = obj.getString("mode"),
                    entry = entry,
                    keyword = obj.optString("keyword").ifBlank { DEFAULT_KEYWORD },
                    exploreUrl = obj.optString("exploreUrl"),
                    source = source,
                ),
            )
        }
        return result
    }

    companion object {
        @JvmStatic
        @BeforeClass
        fun startHarness() {
            PilotRuntime.ensureServer()
        }

        @JvmStatic
        @AfterClass
        fun stopHarness() {
            PilotRuntime.finish()
        }
    }
}
