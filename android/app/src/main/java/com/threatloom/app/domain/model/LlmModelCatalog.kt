package com.threatloom.app.domain.model

object LlmModelCatalog {
    val OPENAI_MODELS = listOf("gpt-5.4-nano", "gpt-5-mini", "gpt-5.5", "gpt-5.6")
    const val DEFAULT_ANTHROPIC_MODEL = "claude-haiku-5-5"
    val ANTHROPIC_MODELS = listOf(DEFAULT_ANTHROPIC_MODEL, "claude-sonnet-5-6")

    /**
     * Maps a Claude model saved by an earlier app version to its current replacement, so existing
     * installs move over without the user re-picking a model. Other IDs pass through unchanged.
     */
    fun upgradeAnthropicModel(model: String): String = when {
        model in ANTHROPIC_MODELS -> model
        model.startsWith("claude-haiku-4") || model.startsWith("claude-3") && "haiku" in model -> DEFAULT_ANTHROPIC_MODEL
        model.startsWith("claude-sonnet-4") || model.startsWith("claude-3") && "sonnet" in model -> "claude-sonnet-5-6"
        else -> model
    }
}
