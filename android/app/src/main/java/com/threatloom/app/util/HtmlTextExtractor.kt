package com.threatloom.app.util

import net.dankito.readability4j.Readability4J
import javax.inject.Inject
import javax.inject.Singleton

@Singleton
class HtmlTextExtractor @Inject constructor() {

    /**
     * Readability4J/jsoup recurse once per DOM level, so a deeply nested page overflows the ~1MB
     * stack of a coroutine/worker thread (StackOverflowError is an Error, so it also bypasses the
     * `catch (e: Exception)` below and used to abort the whole scrape run). Parse on a thread with
     * a large stack, and treat an overflow that still happens as "no extractable content".
     */
    fun extract(url: String, html: String): String? {
        var result: String? = null
        var failure: Throwable? = null
        val worker = Thread(null, {
            try {
                result = extractOnCurrentThread(url, html)
            } catch (e: StackOverflowError) {
                result = null
            } catch (e: Throwable) {
                failure = e
            }
        }, "html-extract", EXTRACT_STACK_BYTES)
        worker.start()
        worker.join()
        failure?.let { throw it }
        return result
    }

    private fun extractOnCurrentThread(url: String, html: String): String? {
        return try {
            // Strip script/style tags before readability processing — many sites embed
            // inline JS (ad loaders, newsletter forms) directly inside <article>, causing
            // Readability4J's textContent to include minified JS in the output.
            val cleaned = SCRIPT_RE.replace(html, "").let { STYLE_RE.replace(it, "") }
            val readability = Readability4J(url, cleaned)
            val article = readability.parse()
            val text = article.textContent?.trim()
            if (text != null && text.length > 100 && !looksBinary(text)) text else null
        } catch (e: Exception) {
            null
        }
    }

    /**
     * Guards against feeding binary/mis-decoded content (e.g. an undecompressed gzip body
     * read as UTF-8) to the LLM. Returns true if the text has a high share of replacement
     * chars (U+FFFD) or non-printable control bytes (excluding \t, \n, \r).
     */
    private fun looksBinary(text: String): Boolean {
        val sample = if (text.length > 4000) text.substring(0, 4000) else text
        if (sample.isEmpty()) return false
        val bad = sample.count { c ->
            c == '�' || (c.code != 9 && c.code != 10 && c.code != 13 &&
                (c.code in 0..31 || c.code == 127))
        }
        return bad.toDouble() / sample.length > 0.05
    }

    companion object {
        private const val EXTRACT_STACK_BYTES = 64L * 1024 * 1024
        private val SCRIPT_RE = Regex("<script[^>]*>[\\s\\S]*?</script>", RegexOption.IGNORE_CASE)
        private val STYLE_RE = Regex("<style[^>]*>[\\s\\S]*?</style>", RegexOption.IGNORE_CASE)
    }
}
