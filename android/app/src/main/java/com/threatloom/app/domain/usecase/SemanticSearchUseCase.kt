package com.threatloom.app.domain.usecase

import com.threatloom.app.data.preferences.SettingsDataStore
import com.threatloom.app.data.remote.api.OpenAiApi
import com.threatloom.app.data.remote.dto.EmbeddingRequest
import com.threatloom.app.data.repository.ArticleRepository
import com.threatloom.app.data.repository.EmbeddingRepository
import com.threatloom.app.domain.model.ArticleWithSummary
import com.threatloom.app.util.AppLogger
import com.threatloom.app.util.EmbeddingMath
import com.threatloom.app.util.OpenAiError
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.first
import javax.inject.Inject

class SemanticSearchUseCase @Inject constructor(
    private val embeddingRepository: EmbeddingRepository,
    private val articleRepository: ArticleRepository,
    private val openAiApi: OpenAiApi,
    private val embeddingMath: EmbeddingMath,
    private val settingsDataStore: SettingsDataStore,
    private val appLogger: AppLogger
) {
    companion object {
        private const val TAG = "SemanticSearch"
        private const val EMBEDDING_MODEL = "text-embedding-3-small"
    }

    /** Why the most recent search could not run, or null if it ran (even if it matched nothing). */
    @Volatile
    var lastError: String? = null
        private set

    /** Prefixes a chat answer with a warning when the search behind it could not run. */
    fun flagIfUnavailable(answer: String): String = lastError?.let {
        "**Your articles could not be searched** ($it), so this answer may not be based on them.\n\n$answer"
    } ?: answer

    suspend operator fun invoke(
        query: String,
        topK: Int = 15,
        sinceDate: String? = null,
        categoryArticleIds: Set<Long>? = null
    ): List<ArticleWithSummary> {
        lastError = null
        val apiKey = settingsDataStore.openaiApiKey.first()
        if (apiKey.isBlank()) {
            lastError = EmbedArticlesUseCase.NO_API_KEY
            return emptyList()
        }

        val queryEmbedding = try {
            val response = openAiApi.embeddings(EmbeddingRequest(model = EMBEDDING_MODEL, input = listOf(query)))
            response.data.firstOrNull()?.embedding?.toFloatArray() ?: return emptyList()
        } catch (e: Exception) {
            if (e is CancellationException) throw e
            lastError = OpenAiError.describe(e)
            appLogger.e(TAG, "Semantic search failed: $lastError")
            return emptyList()
        }

        var allEmbeddings = if (sinceDate != null) {
            embeddingRepository.getByModelSinceDate(EMBEDDING_MODEL, sinceDate)
        } else {
            embeddingRepository.getByModel(EMBEDDING_MODEL)
        }
        if (categoryArticleIds != null) {
            allEmbeddings = allEmbeddings.filter { it.first in categoryArticleIds }
        }
        if (allEmbeddings.isEmpty()) return emptyList()

        val ranked = embeddingMath.rankBySimilarity(queryEmbedding, allEmbeddings, topK)
        val rankedIds = ranked.map { it.first }
        val rankedScores = ranked.associate { it.first to it.second }

        val articles = articleRepository.getArticlesByIds(rankedIds)
        return articles.map { it.copy(relevanceScore = rankedScores[it.id]) }
    }
}
