package com.threatloom.app.domain.model

/** Identifies a distinct LLM call site that can have its own provider/model override. */
enum class LlmFeature(val displayName: String) {
    ARTICLE_CHAT("Article Chat"),
    CATEGORY_CHAT("Category Chat"),
    INTELLIGENCE_CHAT("Intelligence Chat"),
    DISCUSS("Discuss (Debate)"),
    CATEGORY_INSIGHT("Category Insight"),
    TREND_ANALYSIS("Trend Analysis"),
    SUMMARIZATION("Article Summarization"),

    // Not exposed in the per-feature Model Settings screen (out of the initially agreed 7),
    // but still need their own resolution key so they aren't silently pulled into
    // whatever override SUMMARIZATION/INTELLIGENCE_CHAT ends up with.
    RELEVANCE_CHECK("Relevance Check"),
    QUIZ("Quiz"),

    // Cheap pre-RAG routing call: decides whether a chat turn needs fresh retrieval and
    // which summary sections to inject. Internal; can be model-overridden like the above.
    CHAT_ROUTER("Chat Router"),

    // Lightweight classification-only pass that backfills tlc- catalogue tags onto already-
    // summarized articles, reusing existing summary_text instead of re-extracting from scratch.
    TLC_TAGGING("TLC Tagging");

    /**
     * Claude effort level. Extraction and classification run at "low": at "medium" Haiku 5.5
     * sometimes thinks for thousands of tokens on a long article, for little extra coverage.
     */
    val anthropicEffort: String
        get() = when (this) {
            SUMMARIZATION, RELEVANCE_CHECK, CHAT_ROUTER, TLC_TAGGING -> "low"
            else -> "medium"
        }
}
