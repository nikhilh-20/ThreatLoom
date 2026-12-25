package com.threatloom.app.data.remote.dto

import com.squareup.moshi.Json
import com.squareup.moshi.JsonClass

@JsonClass(generateAdapter = true)
data class CacheControl(val type: String = "ephemeral")

@JsonClass(generateAdapter = true)
data class AnthropicSystemBlock(
    val type: String = "text",
    val text: String,
    @Json(name = "cache_control") val cacheControl: CacheControl? = null
)

@JsonClass(generateAdapter = true)
data class AnthropicRequest(
    val model: String,
    @Json(name = "max_tokens") val maxTokens: Int = 2000,
    val system: List<AnthropicSystemBlock>? = null,
    val messages: List<AnthropicMessageDto>,
    @Json(name = "output_config") val outputConfig: AnthropicOutputConfig? = null,
    val tools: List<AnthropicTool>? = null
)

/** [effort] steers how much the model thinks: "low", "medium", "high", "xhigh" or "max". */
@JsonClass(generateAdapter = true)
data class AnthropicOutputConfig(val effort: String)

@JsonClass(generateAdapter = true)
data class AnthropicMessageDto(
    val role: String,
    val content: String
)

@JsonClass(generateAdapter = true)
data class AnthropicTool(
    val type: String = "web_search_20250305",
    val name: String = "web_search",
    @Json(name = "max_uses") val maxUses: Int = 5
)
