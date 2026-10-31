package com.threatloom.app.util

import com.squareup.moshi.JsonEncodingException
import com.squareup.moshi.Moshi
import com.threatloom.app.util.LlmJson.fromLlmJson
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class LlmJsonTest {
    private val adapter = Moshi.Builder().build().adapter(Any::class.java)

    private fun parse(json: String): Any? = adapter.fromJson(json)

    @Test
    fun repairsTheFailingSummaryShape() {
        // Same failure as production: a single-backslash regex escape inside an array element.
        val bad = """{"mitigations":["a","Block files matching .*\.(exe|dll)$"]}"""
        assertThrows(JsonEncodingException::class.java) { parse(bad) }
        val repaired = parse(LlmJson.repairInvalidEscapes(bad)) as Map<*, *>
        assertEquals(listOf("a", "Block files matching .*\\.(exe|dll)$"), repaired["mitigations"])
    }

    @Test
    fun repairsWindowsPaths() {
        val repaired = parse(LlmJson.repairInvalidEscapes("""{"p":"C:\Windows\System32"}""")) as Map<*, *>
        assertEquals("C:\\Windows\\System32", repaired["p"])
    }

    @Test
    fun validJsonIsUnchanged() {
        val ok = """{"a":"line\nbreak \"quoted\" back\\slash slash\/ tab\t \u00e9 \uD83D\uDE00","b":[1,true,null]}"""
        assertEquals(ok, LlmJson.repairInvalidEscapes(ok))
    }

    @Test
    fun doesNotTouchBackslashesOutsideStrings() {
        val ok = """{"a": 1,
 "b": 2}"""
        assertEquals(ok, LlmJson.repairInvalidEscapes(ok))
    }

    @Test
    fun malformedUnicodeEscapeIsRepaired() {
        val repaired = parse(LlmJson.repairInvalidEscapes("""{"a":"\u12 x"}""")) as Map<*, *>
        assertEquals("\\u12 x", repaired["a"])
    }

    @Test
    fun escapedBackslashBeforeInvalidEscapeIsHandledInOrder() {
        // \\ is a valid escaped backslash; the following \. is the invalid one.
        val repaired = parse(LlmJson.repairInvalidEscapes("""{"a":"x\\\.y"}""")) as Map<*, *>
        assertEquals("x\\\\.y", repaired["a"])
    }

    @Test
    fun danglingBackslashAtEndDoesNotThrow() {
        assertEquals("\"abc\\\\", LlmJson.repairInvalidEscapes("\"abc\\"))
    }

    @Test
    fun fromLlmJsonRetriesOnlyAfterStrictParseFails() {
        var repairs = 0
        val ok = adapter.fromLlmJson("""{"a":"x"}""") { repairs++ } as Map<*, *>
        assertEquals("x", ok["a"])
        assertEquals(0, repairs)

        val fixed = adapter.fromLlmJson("""{"a":"\.x"}""") { repairs++ } as Map<*, *>
        assertEquals("\\.x", fixed["a"])
        assertEquals(1, repairs)
    }

    @Test
    fun fromLlmJsonRethrowsWhenRepairCannotHelp() {
        // Broken for a reason other than escapes (unterminated string): no repair possible.
        assertThrows(JsonEncodingException::class.java) { adapter.fromLlmJson("""{"a":"x""") }
        assertThrows(Exception::class.java) { adapter.fromLlmJson("""{"a":"\.x""") }
    }
}
