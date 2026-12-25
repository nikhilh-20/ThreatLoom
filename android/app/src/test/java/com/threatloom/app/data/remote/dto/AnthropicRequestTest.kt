package com.threatloom.app.data.remote.dto

import com.squareup.moshi.Moshi
import org.junit.Assert.assertEquals
import org.junit.Test

class AnthropicRequestTest {
    @Test
    fun sendsEffortAndNoSamplingParameters() {
        // Haiku 5.5 and Sonnet 5.6 reject temperature with a 400.
        val json = Moshi.Builder().build().adapter(AnthropicRequest::class.java).toJson(
            AnthropicRequest(
                model = "claude-haiku-5-5",
                maxTokens = 100,
                messages = listOf(AnthropicMessageDto("user", "hi")),
                outputConfig = AnthropicOutputConfig("low")
            )
        )
        assertEquals(
            """{"model":"claude-haiku-5-5","max_tokens":100,"messages":[{"role":"user","content":"hi"}],"output_config":{"effort":"low"}}""",
            json
        )
    }
}
