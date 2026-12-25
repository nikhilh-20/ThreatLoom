package com.threatloom.app.domain.model

import org.junit.Assert.assertEquals
import org.junit.Test

class LlmModelCatalogTest {
    private fun upgraded(model: String) = LlmModelCatalog.upgradeAnthropicModel(model)

    @Test
    fun savedClaude4ModelsMoveToTheirReplacements() {
        assertEquals("claude-haiku-5-5", upgraded("claude-haiku-4-5-20251001"))
        assertEquals("claude-haiku-5-5", upgraded("claude-3-5-haiku-20241022"))
        assertEquals("claude-sonnet-5-6", upgraded("claude-sonnet-4-6"))
    }

    @Test
    fun otherModelsAndBlankOverridesAreUntouched() {
        for (model in LlmModelCatalog.ANTHROPIC_MODELS + LlmModelCatalog.OPENAI_MODELS + "") {
            assertEquals(model, upgraded(model))
        }
    }
}
