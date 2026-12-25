package com.threatloom.app.util

import com.squareup.moshi.Moshi
import retrofit2.HttpException
import java.io.IOException

/** Turns an OpenAI error response into a short reason a user can act on. */
object OpenAiError {
    private val adapter = Moshi.Builder().build().adapter(Any::class.java)

    /**
     * OpenAI answers 429 both when requests come too fast (`rate_limit_exceeded`, which waiting
     * fixes) and when the account has no credit (`insufficient_quota`, which it doesn't), so the
     * reason has to come from the error body.
     */
    fun describe(e: Throwable): String {
        if (e !is HttpException) return e.message ?: e.javaClass.simpleName
        val body = try { e.response()?.errorBody()?.string().orEmpty() } catch (_: IOException) { "" }
        return describe(e.code(), body)
    }

    fun describe(httpCode: Int, body: String): String {
        val error = try {
            (adapter.fromJson(body) as? Map<*, *>)?.get("error") as? Map<*, *>
        } catch (_: Exception) {
            null
        }
        val message = (error?.get("message") as? String)?.take(200)
        return when {
            httpCode == 401 -> "OpenAI rejected the API key"
            error?.get("code") == "insufficient_quota" || error?.get("type") == "insufficient_quota" ->
                "OpenAI account is out of credit"
            httpCode == 429 -> "OpenAI rate limit: ${message ?: "too many requests"}"
            else -> "OpenAI error $httpCode${message?.let { ": $it" }.orEmpty()}"
        }
    }
}
