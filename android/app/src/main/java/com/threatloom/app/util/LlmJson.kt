package com.threatloom.app.util

import com.squareup.moshi.JsonAdapter
import com.squareup.moshi.JsonEncodingException

/**
 * Helpers for JSON produced by an LLM, which is usually valid but occasionally isn't in ways a
 * strict parser rejects.
 */
object LlmJson {
    private const val SIMPLE_ESCAPES = "\"\\/bfnrt"

    /**
     * Repairs invalid backslash escapes inside JSON string literals. Models sometimes emit regex
     * or path text such as `"\.exe"` or `"C:\Windows"` with a single backslash, which is not a
     * legal JSON escape and makes the whole document fail to parse
     * ("Invalid escape sequence: \. at path ..."). Each such backslash becomes a literal
     * backslash (`\\`). Valid escapes (`\" \\ \/ \b \f \n \r \t \uXXXX`) and everything outside
     * string literals are left untouched, so valid JSON passes through unchanged.
     */
    fun repairInvalidEscapes(json: String): String {
        val out = StringBuilder(json.length + 16)
        var inString = false
        var i = 0
        while (i < json.length) {
            val c = json[i]
            if (!inString) {
                out.append(c)
                if (c == '"') inString = true
                i++
                continue
            }
            when {
                c == '"' -> {
                    out.append(c)
                    inString = false
                    i++
                }
                c == '\\' -> {
                    val next = json.getOrNull(i + 1)
                    when {
                        next != null && next in SIMPLE_ESCAPES -> {
                            out.append(c).append(next)
                            i += 2
                        }
                        next == 'u' && hasHex4(json, i + 2) -> {
                            out.append(json, i, i + 6)
                            i += 6
                        }
                        // Invalid (or dangling) escape: keep the backslash as a literal one and
                        // let the following character be handled normally.
                        else -> {
                            out.append("\\\\")
                            i++
                        }
                    }
                }
                else -> {
                    out.append(c)
                    i++
                }
            }
        }
        return out.toString()
    }

    private fun hasHex4(s: String, from: Int): Boolean {
        if (from + 4 > s.length) return false
        for (k in from until from + 4) {
            val ch = s[k]
            if (!(ch in '0'..'9' || ch in 'a'..'f' || ch in 'A'..'F')) return false
        }
        return true
    }

    /**
     * Parses [json] strictly and, only if that fails with a [JsonEncodingException], once more
     * after [repairInvalidEscapes]. Rethrows the original error if the repair changes nothing or
     * the repaired text still doesn't parse for another reason. Well-formed input is unaffected.
     */
    fun <T> JsonAdapter<T>.fromLlmJson(json: String, onRepair: ((JsonEncodingException) -> Unit)? = null): T? =
        try {
            fromJson(json)
        } catch (e: JsonEncodingException) {
            val repaired = repairInvalidEscapes(json)
            if (repaired == json) throw e
            onRepair?.invoke(e)
            fromJson(repaired)
        }
}
