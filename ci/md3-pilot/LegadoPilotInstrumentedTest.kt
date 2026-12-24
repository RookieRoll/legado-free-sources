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
import io.legado.app.pilot.PilotProbe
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
import java.io.IOException
import java.io.InputStreamReader
import java.io.InterruptedIOException
import java.net.ConnectException
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.ProxySelector
import java.net.ServerSocket
import java.net.Socket
import java.net.SocketTimeoutException
import java.net.URI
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
private const val SAMPLE_TIMEOUT_MS = 90_000L
private const val FULL_BATCH_MAX_SAMPLES = 50
private val FULL_BATCH_ID_PATTERN = Regex("^batch_[0-9]{3}$")
private const val DEFAULT_KEYWORD = "诡秘之主"
private const val RETRY_KEYWORD_PRIMARY = "斗破苍穹"
private const val RETRY_KEYWORD_SECONDARY = "凡人修仙传"
private const val SEARCH_LENGTH_UNIT = "utf8_bytes"
private const val QUALITY_MIN_CHARS = 100
private const val QUALITY_MIN_UNIQUE = 20
private val SAMPLE_MODES = setOf("static", "js", "webview")

private class PilotRejection(val category: String) : Exception(category)

private data class SamplePathResult(
    val entry: String,
    val mode: String,
    val observedModes: List<String>,
    val verified: Boolean,
)

private data class SampleChainStats(
    val chapterCount: Int,
    val chapterPositions: List<String>,
    val contentQuality: Map<String, String>,
)

private data class SearchAttemptResult(
    val attempt: Int,
    val outcome: String,
    val responseObtained: Boolean,
    val httpStatusKnown: Boolean,
    val httpStatus: Int?,
    val responseLengthBytes: Int?,
    val interception: String,
    val errorKind: String,
)

private data class SearchDiagnostics(
    val attempts: List<SearchAttemptResult>,
    val retry: String,
)

private class SearchEvidence {
    val attempts = ArrayList<SearchAttemptResult>()
    var retry: String = "NOT_ATTEMPTED"
}

private data class SampleCase(
    val id: String,
    val plannedEntry: String,
    val plannedMode: String,
    val entry: String,
    val mode: String,
    val observedModes: List<String>,
    val verification: String,
    val pathVerified: Boolean,
    val status: String,
    val classification: String,
    val stage: String? = null,
    val chapterCount: Int? = null,
    val chapterPositions: List<String>? = null,
    val contentQuality: Map<String, String>? = null,
    val durationMs: Long = 0,
    val searchDiagnostics: SearchDiagnostics? = null,
)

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
    private var observationGuardExecuted = false
    private var observationGuardPassed = false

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
    fun recordObservationGuard(passed: Boolean) {
        observationGuardExecuted = true
        observationGuardPassed = passed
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
        val summary = JSONObject()
            .put("schema_version", 2)
            .put("phase", "self")
            .put("generated_at", Instant.now().toString())
            .put("upstream_commit", args.getString("md3Upstream") ?: "unknown")
            .put("device", JSONObject()
                .put("sdk_int", Build.VERSION.SDK_INT)
                .put("webview_package", webPackage?.packageName ?: "unknown")
                .put("webview_version", webPackage?.versionName ?: "unknown"))
            .put("summary", JSONObject()
                .put("self_total", positive.size + negative.size)
                .put("positive_passed", positive.count { it.status == "PASS" })
                .put("negative_passed", negative.count { it.status == "PASS" }))
            .put("observation_guard", JSONObject()
                .put("executed", observationGuardExecuted)
                .put("passed", observationGuardPassed))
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

    private val acceptThread = Thread(Runnable { acceptLoop() }, "legado-pilot-http").apply {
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

private class PathTracker(
    private val plannedEntry: String,
    private val plannedMode: String,
) {
    private val stages = LinkedHashSet<String>()
    private var actualEntry = "unverified"

    fun beginEntry(entry: String) {
        actualEntry = entry
        stages.add(entry)
    }

    fun observe(stage: String) {
        stages.add(stage)
    }

    fun snapshot(observed: List<String>): SamplePathResult {
        if (stages.isEmpty()) {
            return SamplePathResult(actualEntry, "unverified", emptyList(), false)
        }
        val modes = ArrayList<String>()
        if (observed.contains("webview")) modes.add("webview")
        if (observed.contains("js")) modes.add("js")
        if (modes.isEmpty()) modes.add("static")
        val primary = modes.first()
        // Mode evidence comes only from the pinned upstream observation points.
        // A configured branch that never ran is deliberately reported as static.
        val verified = actualEntry == plannedEntry && primary == plannedMode
        return SamplePathResult(actualEntry, primary, modes, verified)
    }
}

private fun sampleOutcome(pathVerified: Boolean, qualityGood: Boolean): Pair<String, String> = when {
    !pathVerified -> "UNVERIFIED" to "PATH_UNVERIFIED"
    !qualityGood -> "FAIL" to "CONTENT_QUALITY_LOW"
    else -> "PASS" to "OK"
}

private fun assessContentQuality(content: String): String {
    val trimmed = content.trim()
    if (trimmed.isEmpty()) return "EMPTY"
    if (trimmed.length < QUALITY_MIN_CHARS) return "SHORT"
    if (trimmed.toSet().size < QUALITY_MIN_UNIQUE) return "LOW_VARIETY"
    return "GOOD"
}

private fun searchOutcome(observation: PilotProbe.SearchObservation, resultCount: Int?): String {
    if (!observation.responseObtained) return "NO_RESPONSE"
    if (observation.interception == "RATE_LIMITED") return "RATE_LIMITED"
    if (observation.interception != "NONE") return "INTERCEPTED"
    if (!observation.httpStatusKnown) {
        return when {
            resultCount == null -> "RESULT_UNKNOWN"
            resultCount > 0 -> "RESULTS"
            else -> "STATUS_UNKNOWN"
        }
    }
    val status = observation.httpStatus
    if (status == null || status !in 200..299) return "HTTP_ERROR"
    return when {
        resultCount == null -> "RESULT_UNKNOWN"
        resultCount > 0 -> "RESULTS"
        else -> "EMPTY_RESULT"
    }
}

private fun searchAttempt(
    observation: PilotProbe.SearchObservation,
    number: Int,
    resultCount: Int?,
): SearchAttemptResult = SearchAttemptResult(
    attempt = number,
    outcome = searchOutcome(observation, resultCount),
    responseObtained = observation.responseObtained,
    httpStatusKnown = observation.httpStatusKnown,
    httpStatus = observation.httpStatus,
    responseLengthBytes = observation.responseLengthBytes,
    interception = observation.interception,
    errorKind = observation.errorKind,
)

private fun alternateKeyword(original: String): String =
    if (original != RETRY_KEYWORD_PRIMARY) RETRY_KEYWORD_PRIMARY else RETRY_KEYWORD_SECONDARY

private object SampleRuntime {
    private val cases = ArrayList<SampleCase>()
    private var externalMode = false
    private var systemProxyDirect = false
    private var hostCanaryBlocked = false
    private var networkPolicyVerified = false
    private var batchId: String? = null

    @Synchronized
    fun setExternalMode(value: Boolean) {
        externalMode = value
    }

    @Synchronized
    fun setBatchId(value: String?) {
        batchId = value
    }

    @Synchronized
    fun setSystemProxyDirect(value: Boolean) {
        systemProxyDirect = value
    }

    @Synchronized
    fun setHostCanaryBlocked(value: Boolean) {
        hostCanaryBlocked = value
    }

    @Synchronized
    fun setNetworkPolicyVerified(value: Boolean) {
        networkPolicyVerified = value
    }

    @Synchronized
    fun record(case: SampleCase) {
        cases.add(case)
    }

    @Synchronized
    fun finish() {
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
        val passed = cases.count { it.status == "PASS" }
        val failed = cases.count { it.status == "FAIL" }
        val unverified = cases.count { !it.pathVerified }
        val summary = JSONObject()
            .put("schema_version", 2)
            .put("phase", "external")
            .put("generated_at", Instant.now().toString())
            .put("upstream_commit", args.getString("md3Upstream") ?: "unknown")
            .put("device", JSONObject()
                .put("sdk_int", Build.VERSION.SDK_INT)
                .put("webview_package", webPackage?.packageName ?: "unknown")
                .put("webview_version", webPackage?.versionName ?: "unknown"))
            .put("isolation", JSONObject()
                .put("external_mode", externalMode)
                .put("system_proxy_direct", systemProxyDirect)
                .put("host_canary_blocked", hostCanaryBlocked)
                .put("network_policy_verified", networkPolicyVerified))
            .put("summary", JSONObject()
                .put("sample_total", cases.size)
                .put("sample_passed", passed)
                .put("sample_failed", failed)
                .put("sample_verified", cases.size - unverified)
                .put("sample_unverified", unverified))
            .put("only_summary_no_content", true)
        batchId?.let { summary.put("batch_id", it) }
        val array = JSONArray()
        cases.forEach { item ->
            val obj = JSONObject()
                .put("id", item.id)
                .put("kind", "sample")
                .put("planned_entry", item.plannedEntry)
                .put("planned_mode", item.plannedMode)
                .put("entry", item.entry)
                .put("mode", item.mode)
                .put("observed_modes", JSONArray(item.observedModes))
                .put("verification", item.verification)
                .put("path_verified", item.pathVerified)
                .put("status", item.status)
                .put("classification", item.classification)
                .put("duration_ms", item.durationMs)
            item.stage?.let { obj.put("stage", it) }
            item.chapterCount?.let { obj.put("chapter_count", it) }
            item.chapterPositions?.let { obj.put("chapter_positions", JSONArray(it)) }
            item.contentQuality?.let { quality ->
                val qualityObj = JSONObject()
                quality.forEach { (position, value) -> qualityObj.put(position, value) }
                obj.put("content_quality", qualityObj)
            }
            item.searchDiagnostics?.let { diagnostics ->
                val attempts = JSONArray()
                diagnostics.attempts.forEach { attempt ->
                    attempts.put(JSONObject()
                        .put("attempt", attempt.attempt)
                        .put("outcome", attempt.outcome)
                        .put("response_obtained", attempt.responseObtained)
                        .put("http_status_known", attempt.httpStatusKnown)
                        .put("http_status", attempt.httpStatus ?: JSONObject.NULL)
                        .put("response_length_bytes", attempt.responseLengthBytes ?: JSONObject.NULL)
                        .put("response_length_unit", SEARCH_LENGTH_UNIT)
                        .put("interception", attempt.interception)
                        .put("error_kind", attempt.errorKind))
                }
                obj.put("search_diagnostics", JSONObject()
                    .put("attempts", attempts)
                    .put("retry", diagnostics.retry))
            }
            array.put(obj)
        }
        summary.put("cases", array)
        File(directory, "md3-pilot-sample-summary.json")
            .writeText(summary.toString(2), StandardCharsets.UTF_8)
    }
}

@RunWith(AndroidJUnit4::class)
class LegadoPilotInstrumentedTest {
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
    fun path_observation_guard_counterexamples() {
        try {
            val sourceKey = Any()
            // Configured JS/WebView must not be counted before an actual hook runs.
            val untakenToken = PilotProbe.beginSample(sourceKey)
            val untakenTracker = PathTracker("search", "js")
            untakenTracker.beginEntry("search")
            untakenTracker.observe("search")
            untakenTracker.observe("toc")
            val untakenPath = untakenTracker.snapshot(PilotProbe.finishSample(untakenToken))
            requirePilot(!untakenPath.verified, "GUARD_UNTAKEN_JS_ACCEPTED")
            requirePilot(untakenPath.observedModes == listOf("static"), "GUARD_UNTAKEN_JS_MODE")

            // Failure before WebView execution must leave the path unverified.
            val failedToken = PilotProbe.beginSample(sourceKey)
            val failedTracker = PathTracker("search", "webview")
            failedTracker.beginEntry("search")
            val failedPath = failedTracker.snapshot(PilotProbe.finishSample(failedToken))
            requirePilot(!failedPath.verified, "GUARD_EARLY_FAILURE_ACCEPTED")
            requirePilot(failedPath.observedModes == listOf("static"), "GUARD_EARLY_FAILURE_MODE")
            requirePilot(
                sampleOutcome(failedPath.verified, qualityGood = true) == ("UNVERIFIED" to "PATH_UNVERIFIED"),
                "GUARD_EARLY_FAILURE_OUTCOME",
            )

            // An event carrying the active sample token is accepted and keeps precedence.
            val liveToken = PilotProbe.beginSample(sourceKey)
            requirePilot(PilotProbe.capture(sourceKey) == liveToken, "GUARD_CAPTURE_MISMATCH")
            val liveTracker = PathTracker("search", "js")
            liveTracker.beginEntry("search")
            PilotProbe.recordJs(liveToken)
            val livePath = liveTracker.snapshot(PilotProbe.finishSample(liveToken))
            requirePilot(livePath.verified && livePath.mode == "js", "GUARD_LIVE_JS_REJECTED")

            // A late event from the previous sample must not contaminate the next one,
            // even when both samples reuse the same source object.
            val previousToken = PilotProbe.beginSample(sourceKey)
            PilotProbe.recordWebView(previousToken)
            requirePilot(
                PilotProbe.finishSample(previousToken) == listOf("webview"),
                "GUARD_PREVIOUS_EVENT_LOST",
            )
            val nextToken = PilotProbe.beginSample(sourceKey)
            val nextTracker = PathTracker("search", "webview")
            nextTracker.beginEntry("search")
            requirePilot(PilotProbe.capture(Any()) == null, "GUARD_CAPTURE_OTHER_SOURCE")
            PilotProbe.recordWebView(previousToken)
            val nextPath = nextTracker.snapshot(PilotProbe.finishSample(nextToken))
            requirePilot(!nextPath.verified, "GUARD_STALE_EVENT_ACCEPTED")
            requirePilot(nextPath.observedModes == listOf("static"), "GUARD_STALE_EVENT_MODE")

            // Outside an active sample, captures and late/duplicate records are inert.
            requirePilot(PilotProbe.capture(sourceKey) == null, "GUARD_CAPTURE_OUTSIDE_SAMPLE")
            PilotProbe.recordJs(nextToken)
            requirePilot(PilotProbe.finishSample(nextToken).isEmpty(), "GUARD_FINISH_REPLAYED_EVENT")

            // Search response diagnostics are bound to the active token as well and
            // discarded at finish; stale, duplicate or inactive records are inert.
            val searchToken = PilotProbe.beginSample(sourceKey)
            PilotProbe.recordSearchResponse(searchToken, 200, "<html>验证码</html>")
            PilotProbe.recordSearchResponse(previousToken, 200, "stale")
            PilotProbe.recordSearchResponse(searchToken, null, "<html>rendered</html>")
            val searchObserved = PilotProbe.searchObservations(searchToken)
            requirePilot(searchObserved.size == 2, "GUARD_SEARCH_OBSERVATION_LEAK")
            requirePilot(searchObserved[0].httpStatusKnown, "GUARD_SEARCH_STATUS_MISSING")
            requirePilot(searchObserved[0].httpStatus == 200, "GUARD_SEARCH_STATUS_MISSING")
            requirePilot(
                searchObserved[0].responseLengthBytes ==
                    "<html>验证码</html>".toByteArray(Charsets.UTF_8).size,
                "GUARD_SEARCH_LENGTH_MISMATCH",
            )
            requirePilot(
                searchObserved[0].interception == "CAPTCHA_CHALLENGE",
                "GUARD_SEARCH_INTERCEPTION",
            )
            requirePilot(
                !searchObserved[1].httpStatusKnown && searchObserved[1].httpStatus == null,
                "GUARD_SYNTHETIC_STATUS_KNOWN",
            )
            requirePilot(
                searchOutcome(searchObserved[1], 0) == "STATUS_UNKNOWN",
                "GUARD_SYNTHETIC_STATUS_RETRY_RISK",
            )
            requirePilot(
                searchOutcome(searchObserved[1], 1) == "RESULTS",
                "GUARD_SYNTHETIC_RESULTS_BLOCKED",
            )
            PilotProbe.recordSearchFailure(searchToken, IllegalStateException("synthetic"))
            requirePilot(
                PilotProbe.searchObservations(searchToken).lastOrNull()?.errorKind == "OTHER",
                "GUARD_SEARCH_FAILURE_KIND_MISSING",
            )
            requirePilot(PilotProbe.finishSample(searchToken).isEmpty(), "GUARD_SEARCH_FINISH_MODES")
            requirePilot(PilotProbe.searchObservations(searchToken).isEmpty(), "GUARD_SEARCH_OBSERVATION_RETAINED")
            PilotProbe.recordSearchResponse(searchToken, 200, "late")
            requirePilot(PilotProbe.searchObservations(searchToken).isEmpty(), "GUARD_STALE_SEARCH_ACCEPTED")
            PilotRuntime.recordObservationGuard(passed = true)
        } catch (error: Throwable) {
            PilotRuntime.recordObservationGuard(passed = false)
            throw error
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

private fun requirePilot(condition: Boolean, category: String) {
    if (!condition) throw PilotRejection(category)
}

private fun classify(error: Throwable): String = when (error) {
    is PilotRejection -> error.category
    is TimeoutCancellationException, is SocketTimeoutException, is InterruptedIOException -> "TIMEOUT"
    is UnknownHostException -> "DNS_ERROR"
    is SSLException -> "TLS_ERROR"
    is ConnectException -> "CONNECT_ERROR"
    is IOException -> "NETWORK_ERROR"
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

private fun hasCredentialConfig(source: BookSource): Boolean {
    if (!source.loginUrl.isNullOrBlank() || !source.loginUi.isNullOrBlank() ||
        !source.loginCheckJs.isNullOrBlank()
    ) {
        return true
    }
    if (source.enabledCookieJar == true) return true
    val header = source.header
    if (!header.isNullOrBlank()) {
        val parsed = runCatching { JSONObject(header) }.getOrNull() ?: return true
        for (key in parsed.keys()) {
            if (key.lowercase(Locale.US) in setOf(
                    "authorization", "cookie", "proxy-authorization",
                    "x-api-key", "token", "proxy",
                )
            ) {
                return true
            }
        }
    }
    return false
}

private fun loadSamples(): List<SampleSpec> {
    val path = InstrumentationRegistry.getArguments().getString("md3Samples") ?: ""
    if (path.isBlank()) throw AssertionError("pilot sample plan is missing")
    val file = File(path)
    if (!file.isFile) throw AssertionError("pilot sample plan is missing")
    val array = JSONArray(file.readText(StandardCharsets.UTF_8))
    // Keep rules only in memory while sources run; never leave the plan file on
    // shared storage during external source execution.
    file.delete()
    val result = ArrayList<SampleSpec>()
    for (index in 0 until array.length()) {
        val obj = array.getJSONObject(index)
        val entry = obj.getString("entry")
        if (entry != "search" && entry != "explore") {
            throw AssertionError("pilot sample entry is invalid")
        }
        val mode = obj.getString("mode")
        if (mode !in SAMPLE_MODES) throw AssertionError("pilot sample mode is invalid")
        val exploreUrl = obj.optString("exploreUrl")
        if (entry == "explore" && exploreUrl.isBlank()) {
            throw AssertionError("pilot sample explore entry is invalid")
        }
        val source = GSON.fromJson(
            obj.getJSONObject("source").toString(),
            BookSource::class.java,
        )
        if (hasCredentialConfig(source)) {
            throw AssertionError("pilot sample credentials are not allowed")
        }
        result.add(
            SampleSpec(
                id = obj.getString("id"),
                mode = mode,
                entry = entry,
                keyword = obj.optString("keyword").ifBlank { DEFAULT_KEYWORD },
                exploreUrl = exploreUrl,
                source = source,
            ),
        )
    }
    return result
}

private fun isSystemProxyDirect(): Boolean {
    val selector = ProxySelector.getDefault() ?: return true
    return try {
        val proxies = selector.select(URI("https://example.org"))
        proxies.isNotEmpty() && proxies.all { it.type() == Proxy.Type.DIRECT }
    } catch (_: Throwable) {
        false
    }
}

private fun requireHostCanaryBlocked(args: android.os.Bundle) {
    val host = args.getString("md3CanaryHost").orEmpty()
    val port = args.getString("md3CanaryPort")?.toIntOrNull()
    if (host.isBlank() || port == null || port !in 1..65535) {
        throw PilotRejection("ISOLATION_CANARY_CONFIG_INVALID")
    }
    try {
        Socket().use { socket ->
            socket.connect(InetSocketAddress(host, port), 1500)
        }
    } catch (_: ConnectException) {
        // Only the firewall's expected REFUSED result proves isolation.
        return
    } catch (_: SocketTimeoutException) {
        throw PilotRejection("ISOLATION_CANARY_PROBE_TIMEOUT")
    } catch (_: Throwable) {
        throw PilotRejection("ISOLATION_CANARY_PROBE_ERROR")
    }
    throw PilotRejection("ISOLATION_HOST_REACHABLE")
}

private suspend fun executeSampleChain(
    sample: SampleSpec,
    tracker: PathTracker,
    stage: Array<String>,
    token: Long,
    evidence: SearchEvidence,
): SampleChainStats {
    val entry = sample.entry
    stage[0] = entry
    val books = when (entry) {
        "search" -> {
            tracker.beginEntry(entry)
            val first = WebBook.searchBookAwait(sample.source, sample.keyword)
            val firstObservation = PilotProbe.searchObservations(token).lastOrNull()
                ?: throw PilotRejection("SEARCH_DIAGNOSTIC_MISSING")
            val firstAttempt = searchAttempt(firstObservation, 1, if (first.isEmpty()) 0 else 1)
            evidence.attempts.add(firstAttempt)
            when (firstAttempt.outcome) {
                "RESULTS" -> first
                "EMPTY_RESULT" -> {
                    val retryKeyword = alternateKeyword(sample.keyword)
                    evidence.retry = "DIFFERENT_KEYWORD"
                    val retried = WebBook.searchBookAwait(sample.source, retryKeyword)
                    val retryObservations = PilotProbe.searchObservations(token)
                    val retryObservation =
                        if (retryObservations.size > evidence.attempts.size) retryObservations.last() else null
                    if (retryObservation == null) {
                        throw PilotRejection("SEARCH_DIAGNOSTIC_INCOMPLETE")
                    }
                    val retryAttempt = searchAttempt(retryObservation, 2, if (retried.isEmpty()) 0 else 1)
                    evidence.attempts.add(retryAttempt)
                    when (retryAttempt.outcome) {
                        "RESULTS" -> retried
                        "EMPTY_RESULT" -> throw PilotRejection("SEARCH_EMPTY_AFTER_RETRY")
                        "INTERCEPTED" -> throw PilotRejection("SEARCH_INTERCEPTED")
                        "RATE_LIMITED" -> throw PilotRejection("SEARCH_RATE_LIMITED")
                        "HTTP_ERROR" -> throw PilotRejection("SEARCH_HTTP_ERROR")
                        "STATUS_UNKNOWN" -> throw PilotRejection("SEARCH_STATUS_UNKNOWN")
                        else -> throw PilotRejection("SEARCH_DIAGNOSTIC_INCOMPLETE")
                    }
                }
                "INTERCEPTED" -> throw PilotRejection("SEARCH_INTERCEPTED")
                "RATE_LIMITED" -> throw PilotRejection("SEARCH_RATE_LIMITED")
                "HTTP_ERROR" -> throw PilotRejection("SEARCH_HTTP_ERROR")
                "STATUS_UNKNOWN" -> throw PilotRejection("SEARCH_STATUS_UNKNOWN")
                else -> throw PilotRejection("SEARCH_DIAGNOSTIC_MISSING")
            }
        }
        "explore" -> {
            tracker.beginEntry(entry)
            WebBook.exploreBookAwait(sample.source, sample.exploreUrl)
        }
        else -> throw PilotRejection("UNSUPPORTED_ENTRY")
    }
    requirePilot(books.isNotEmpty(), if (entry == "search") "SEARCH_EMPTY_AFTER_RETRY" else "EXPLORE_EMPTY")
    val book = books.first().toBook()
    stage[0] = "detail"
    tracker.observe("detail")
    WebBook.getBookInfoAwait(sample.source, book)
    stage[0] = "toc"
    tracker.observe("toc")
    val chapters = WebBook.getChapterListAwait(sample.source, book).getOrElse { throw it }
    requirePilot(chapters.size >= 3, "TOC_TOO_SHORT")
    val picks = listOf(
        "early" to 0,
        "mid" to chapters.size / 2,
        "late" to chapters.lastIndex,
    )
    requirePilot(picks.map { it.second }.distinct().size == 3, "TOC_TOO_SHORT")
    val quality = LinkedHashMap<String, String>()
    for ((position, index) in picks) {
        val chapter = chapters[index]
        val nextChapterUrl = chapters.getOrNull(index + 1)?.url
        stage[0] = "content"
        tracker.observe("content")
        val content = WebBook.getContentAwait(
            bookSource = sample.source,
            book = book,
            bookChapter = chapter,
            nextChapterUrl = nextChapterUrl,
            needSave = false,
        )
        quality[position] = assessContentQuality(content)
    }
    return SampleChainStats(
        chapterCount = chapters.size,
        chapterPositions = picks.map { it.first },
        contentQuality = quality,
    )
}

private fun runSample(sample: SampleSpec) {
    val started = SystemClock.elapsedRealtime()
    val stage = arrayOf("not_started")
    val token = PilotProbe.beginSample(sample.source)
    val tracker = PathTracker(sample.entry, sample.mode)
    val evidence = SearchEvidence()
    var stats: SampleChainStats? = null
    var failure: Throwable? = null
    try {
        stats = runBlocking {
            withTimeout(SAMPLE_TIMEOUT_MS) {
                executeSampleChain(sample, tracker, stage, token, evidence)
            }
        }
    } catch (error: Throwable) {
        failure = error
    }
    val observations = PilotProbe.searchObservations(token)
    if (sample.entry == "search" && observations.size > evidence.attempts.size) {
        for (index in evidence.attempts.size until observations.size) {
            if (evidence.attempts.size >= 2) break
            evidence.attempts.add(searchAttempt(observations[index], evidence.attempts.size + 1, null))
        }
    }
    val path = tracker.snapshot(PilotProbe.finishSample(token))
    val searchDiagnostics = if (sample.entry == "search") {
        SearchDiagnostics(evidence.attempts.toList(), evidence.retry)
    } else {
        null
    }
    val latestOutcome = searchDiagnostics?.attempts?.lastOrNull()?.outcome
    val explicitDiagnosis = when (latestOutcome) {
        "INTERCEPTED" -> "SEARCH_INTERCEPTED"
        "RATE_LIMITED" -> "SEARCH_RATE_LIMITED"
        "HTTP_ERROR" -> "SEARCH_HTTP_ERROR"
        "STATUS_UNKNOWN" -> "SEARCH_STATUS_UNKNOWN"
        else -> null
    }
    val incompleteRetry = sample.entry == "search" &&
        evidence.retry == "DIFFERENT_KEYWORD" &&
        evidence.attempts.size == 1 &&
        evidence.attempts[0].outcome == "EMPTY_RESULT"
    val effectiveFailure = when {
        sample.entry == "search" && searchDiagnostics != null && searchDiagnostics.attempts.isEmpty() ->
            PilotRejection("SEARCH_DIAGNOSTIC_MISSING")
        incompleteRetry -> PilotRejection("SEARCH_DIAGNOSTIC_INCOMPLETE")
        explicitDiagnosis != null -> PilotRejection(explicitDiagnosis)
        else -> failure
    }
    val verification = if (path.verified) "VERIFIED" else "UNVERIFIED"
    if (effectiveFailure != null || stats == null) {
        val error = effectiveFailure ?: IllegalStateException("sample produced no result")
        SampleRuntime.record(
            SampleCase(
                id = sample.id,
                plannedEntry = sample.entry,
                plannedMode = sample.mode,
                entry = path.entry,
                mode = path.mode,
                observedModes = path.observedModes,
                verification = verification,
                pathVerified = path.verified,
                status = "FAIL",
                classification = classify(error),
                stage = stage[0],
                durationMs = SystemClock.elapsedRealtime() - started,
                searchDiagnostics = searchDiagnostics,
            ),
        )
        return
    }
    val completed = stats!!
    val qualityGood = listOf("early", "mid", "late").all {
        completed.contentQuality[it] == "GOOD"
    }
    val (status, classification) = sampleOutcome(path.verified, qualityGood)
    SampleRuntime.record(
        SampleCase(
            id = sample.id,
            plannedEntry = sample.entry,
            plannedMode = sample.mode,
            entry = path.entry,
            mode = path.mode,
            observedModes = path.observedModes,
            verification = verification,
            pathVerified = path.verified,
            status = status,
            classification = classification,
            stage = stage[0],
            chapterCount = completed.chapterCount,
            chapterPositions = completed.chapterPositions,
            contentQuality = completed.contentQuality,
            durationMs = SystemClock.elapsedRealtime() - started,
            searchDiagnostics = searchDiagnostics,
        ),
    )
}

@RunWith(AndroidJUnit4::class)
class LegadoPilotSampleInstrumentedTest {
    @Test
    fun controlled_snapshot_samples() {
        val args = InstrumentationRegistry.getArguments()
        val externalMode = args.getString("md3Mode") == "external"
        SampleRuntime.setExternalMode(externalMode)
        requirePilot(externalMode, "ISOLATION_MODE_MISMATCH")
        val policyVerified = args.getString("md3NetworkPolicyVerified") == "true"
        SampleRuntime.setNetworkPolicyVerified(policyVerified)
        val proxyDirect = isSystemProxyDirect()
        SampleRuntime.setSystemProxyDirect(proxyDirect)
        requirePilot(proxyDirect, "SYSTEM_PROXY_ACTIVE")
        requireHostCanaryBlocked(args)
        SampleRuntime.setHostCanaryBlocked(true)
        requirePilot(policyVerified, "NETWORK_POLICY_UNVERIFIED")
        val expected = args.getString("md3ExpectedSamples")?.toIntOrNull() ?: -1
        requirePilot(expected in 1..3, "SAMPLE_COUNT_INVALID")
        val samples = loadSamples()
        requirePilot(samples.size == expected, "SAMPLE_PLAN_COUNT_MISMATCH")
        for (sample in samples) runSample(sample)
    }

    companion object {
        @JvmStatic
        @AfterClass
        fun stopHarness() {
            SampleRuntime.finish()
        }
    }
}

@RunWith(AndroidJUnit4::class)
class LegadoPilotFullBatchInstrumentedTest {
    @Test
    fun controlled_full_snapshot_batch() {
        val args = InstrumentationRegistry.getArguments()
        val fullMode = args.getString("md3Mode") == "full"
        SampleRuntime.setExternalMode(fullMode)
        requirePilot(fullMode, "ISOLATION_MODE_MISMATCH")
        val batchId = args.getString("md3BatchId").orEmpty()
        requirePilot(FULL_BATCH_ID_PATTERN.matches(batchId), "SAMPLE_PLAN_COUNT_MISMATCH")
        SampleRuntime.setBatchId(batchId)
        val policyVerified = args.getString("md3NetworkPolicyVerified") == "true"
        SampleRuntime.setNetworkPolicyVerified(policyVerified)
        val proxyDirect = isSystemProxyDirect()
        SampleRuntime.setSystemProxyDirect(proxyDirect)
        requirePilot(proxyDirect, "SYSTEM_PROXY_ACTIVE")
        requireHostCanaryBlocked(args)
        SampleRuntime.setHostCanaryBlocked(true)
        requirePilot(policyVerified, "NETWORK_POLICY_UNVERIFIED")
        val expected = args.getString("md3ExpectedSamples")?.toIntOrNull() ?: -1
        requirePilot(expected in 1..FULL_BATCH_MAX_SAMPLES, "SAMPLE_COUNT_INVALID")
        val samples = loadSamples()
        requirePilot(samples.size == expected, "SAMPLE_PLAN_COUNT_MISMATCH")
        for (sample in samples) runSample(sample)
    }

    companion object {
        @JvmStatic
        @AfterClass
        fun stopHarness() {
            SampleRuntime.finish()
        }
    }
}
