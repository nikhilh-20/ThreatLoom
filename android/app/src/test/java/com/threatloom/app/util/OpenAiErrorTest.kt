package com.threatloom.app.util

import org.junit.Assert.assertEquals
import org.junit.Test

class OpenAiErrorTest {
    @Test
    fun tellsNoCreditApartFromRateLimit() {
        val quota = """{"error":{"message":"You exceeded your current quota","type":"insufficient_quota","code":"insufficient_quota"}}"""
        val rate = """{"error":{"message":"Rate limit reached","type":"tokens","code":"rate_limit_exceeded"}}"""
        assertEquals("OpenAI account is out of credit", OpenAiError.describe(429, quota))
        assertEquals("OpenAI rate limit: Rate limit reached", OpenAiError.describe(429, rate))
    }

    @Test
    fun survivesNonJsonBodies() {
        assertEquals("OpenAI rate limit: too many requests", OpenAiError.describe(429, ""))
        assertEquals("OpenAI error 502", OpenAiError.describe(502, "<html>"))
    }
}
