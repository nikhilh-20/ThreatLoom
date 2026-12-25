package com.threatloom.app.ui.dashboard

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import androidx.work.Data
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkInfo
import androidx.work.WorkManager
import androidx.work.workDataOf
import com.threatloom.app.data.preferences.SettingsDataStore
import com.threatloom.app.data.repository.ArticleRepository
import com.threatloom.app.data.repository.EmbeddingRepository
import com.threatloom.app.data.repository.SourceRepository
import com.threatloom.app.data.repository.SummaryRepository
import com.threatloom.app.domain.model.ArticleWithSummary
import com.threatloom.app.domain.model.CategoryGroup
import com.threatloom.app.domain.model.DashboardStats
import com.threatloom.app.data.repository.QuizRepository
import com.threatloom.app.domain.service.CostConfirmationGate
import com.threatloom.app.domain.usecase.ActualCostInfo
import com.threatloom.app.domain.usecase.BackfillTlcTagsUseCase
import com.threatloom.app.domain.usecase.CategorizeArticlesUseCase
import com.threatloom.app.domain.usecase.CostEstimate
import com.threatloom.app.domain.usecase.EmbedArticlesUseCase
import com.threatloom.app.domain.usecase.FetchKaidoBlogUseCase
import com.threatloom.app.util.AppEvent
import com.threatloom.app.util.DateUtils
import com.threatloom.app.worker.RefreshPipelineWorker
import dagger.hilt.android.lifecycle.HiltViewModel
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.util.UUID
import javax.inject.Inject

@HiltViewModel
class DashboardViewModel @Inject constructor(
    private val application: Application,
    private val categorizeArticlesUseCase: CategorizeArticlesUseCase,
    private val articleRepository: ArticleRepository,
    private val sourceRepository: SourceRepository,
    private val summaryRepository: SummaryRepository,
    private val embeddingRepository: EmbeddingRepository,
    private val embedArticlesUseCase: EmbedArticlesUseCase,
    private val backfillTlcTagsUseCase: BackfillTlcTagsUseCase,
    private val settingsDataStore: SettingsDataStore,
    private val appEvent: AppEvent,
    private val quizRepository: QuizRepository,
    private val costConfirmationGate: CostConfirmationGate
) : AndroidViewModel(application) {

    private val _categories = MutableStateFlow<List<CategoryGroup>>(emptyList())
    val categories: StateFlow<List<CategoryGroup>> = _categories.asStateFlow()

    private val _stats = MutableStateFlow(DashboardStats())
    val stats: StateFlow<DashboardStats> = _stats.asStateFlow()

    private val _searchResults = MutableStateFlow<List<ArticleWithSummary>>(emptyList())
    val searchResults: StateFlow<List<ArticleWithSummary>> = _searchResults.asStateFlow()

    private val _searchQuery = MutableStateFlow("")
    val searchQuery: StateFlow<String> = _searchQuery.asStateFlow()

    private val _isRefreshing = MutableStateFlow(false)
    val isRefreshing: StateFlow<Boolean> = _isRefreshing.asStateFlow()

    private val _refreshStatus = MutableStateFlow<String?>(null)
    val refreshStatus: StateFlow<String?> = _refreshStatus.asStateFlow()

    private val _refreshProgress = MutableStateFlow(0f)
    val refreshProgress: StateFlow<Float> = _refreshProgress.asStateFlow()

    private val _isLoading = MutableStateFlow(true)
    val isLoading: StateFlow<Boolean> = _isLoading.asStateFlow()

    private val _costConfirmation = MutableStateFlow<CostEstimate?>(null)
    val costConfirmation: StateFlow<CostEstimate?> = _costConfirmation.asStateFlow()

    private val _actualCost = MutableStateFlow<ActualCostInfo?>(null)
    val actualCost: StateFlow<ActualCostInfo?> = _actualCost.asStateFlow()

    private val _selectedDays = MutableStateFlow(0)
    val selectedDays: StateFlow<Int> = _selectedDays.asStateFlow()

    private val _isEmbedding = MutableStateFlow(false)
    val isEmbedding: StateFlow<Boolean> = _isEmbedding.asStateFlow()

    private val _snackbarMessage = MutableSharedFlow<String>(extraBufferCapacity = 1)
    val snackbarMessage: SharedFlow<String> = _snackbarMessage.asSharedFlow()

    private val _globalQuizAvailable = MutableStateFlow(false)
    val globalQuizAvailable: StateFlow<Boolean> = _globalQuizAvailable.asStateFlow()

    private val _globalQuizBestScore = MutableStateFlow(0)
    val globalQuizBestScore: StateFlow<Int> = _globalQuizBestScore.asStateFlow()

    private val _isReScraping = MutableStateFlow(false)
    val isReScraping: StateFlow<Boolean> = _isReScraping.asStateFlow()

    private val _isReSummarizing = MutableStateFlow(false)
    val isReSummarizing: StateFlow<Boolean> = _isReSummarizing.asStateFlow()

    private val _isBackfillingTlcTags = MutableStateFlow(false)
    val isBackfillingTlcTags: StateFlow<Boolean> = _isBackfillingTlcTags.asStateFlow()

    private var searchJob: Job? = null
    private var liveReloadJob: Job? = null
    private var embedJob: Job? = null
    private var activePipelineWorkId: UUID? = null
    // Set once the actual-cost dialog was raised from live WorkInfo progress, so the completion
    // fallback (worker output) doesn't raise it a second time after the user dismissed it.
    private var actualCostShownFromProgress = false

    init {
        viewModelScope.launch {
            sourceRepository.initializeDefaultFeeds()
            sourceRepository.upsertSource(FetchKaidoBlogUseCase.BLOG_SOURCE_NAME, FetchKaidoBlogUseCase.BLOG_SOURCE_URL)
            loadData()
        }
        viewModelScope.launch {
            appEvent.databaseCleared.collect {
                _categories.value = emptyList()
                _searchResults.value = emptyList()
                _stats.value = DashboardStats()
                loadData()
            }
        }
        viewModelScope.launch {
            appEvent.rateLimited.collect {
                _snackbarMessage.tryEmit("Rate limit reached — refresh will be slower and some summarizations may fail")
            }
        }
        viewModelScope.launch {
            costConfirmationGate.pending.collect { _costConfirmation.value = it }
        }
        observePipelineWork()
    }

    /**
     * Observes [RefreshPipelineWorker]'s WorkInfo to drive refresh UI state. This is what lets the
     * pipeline survive backgrounding/screen-lock/task-swipe: the work itself runs independently of
     * this ViewModel, which just reflects whatever state the worker (or a prior instance of it, if
     * this ViewModel was recreated mid-refresh) is currently in.
     */
    private fun observePipelineWork() {
        viewModelScope.launch {
            var wasRunning = false
            WorkManager.getInstance(application)
                .getWorkInfosForUniqueWorkFlow(RefreshPipelineWorker.WORK_NAME)
                .collect { infos ->
                    val nonTerminal = infos.filter { !it.state.isFinished }
                    val running = nonTerminal.isNotEmpty()
                    _isRefreshing.value = running
                    _isReScraping.value = nonTerminal.any { RefreshPipelineWorker.MODE_RESCRAPE in it.tags }
                    _isReSummarizing.value = nonTerminal.any {
                        RefreshPipelineWorker.MODE_RESUMMARIZE in it.tags ||
                            RefreshPipelineWorker.MODE_SUMMARIZE_UNSUMMARIZED in it.tags
                    }
                    _isBackfillingTlcTags.value = nonTerminal.any { RefreshPipelineWorker.MODE_BACKFILL_TLC_TAGS in it.tags }

                    if (running && !wasRunning) {
                        actualCostShownFromProgress = false
                        _refreshProgress.value = 0f
                        _refreshStatus.value = "Starting…"
                        liveReloadJob = viewModelScope.launch {
                            delay(10_000)
                            while (true) {
                                loadDataQuietly()
                                delay(15_000)
                            }
                        }
                    } else if (!running && wasRunning) {
                        liveReloadJob?.cancel()
                        liveReloadJob = null
                    }
                    wasRunning = running

                    // Prefer the work we ourselves enqueued; fall back to whichever entry is still
                    // running (process-death recovery — ExistingWorkPolicy.KEEP guarantees at most one).
                    val tracked = infos.firstOrNull { it.id == activePipelineWorkId }
                        ?: nonTerminal.firstOrNull()?.also { activePipelineWorkId = it.id }
                        ?: return@collect

                    if (!tracked.state.isFinished) {
                        tracked.progress.getString(RefreshPipelineWorker.KEY_DETAIL)?.let { _refreshStatus.value = it }
                        _refreshProgress.value = tracked.progress.getDouble(RefreshPipelineWorker.KEY_FRACTION, 0.0).toFloat()
                        if (tracked.progress.getString(RefreshPipelineWorker.KEY_STAGE) == RefreshPipelineWorker.STAGE_ACTUAL_COST) {
                            val count = tracked.progress.getInt(RefreshPipelineWorker.KEY_ACTUAL_COST_ARTICLE_COUNT, 0)
                            val amount = tracked.progress.getDouble(RefreshPipelineWorker.KEY_ACTUAL_COST_AMOUNT, 0.0)
                            val model = tracked.progress.getString(RefreshPipelineWorker.KEY_ACTUAL_COST_MODEL) ?: ""
                            if (_actualCost.value?.articleCount != count || _actualCost.value?.actualCost != amount) {
                                _actualCost.value = ActualCostInfo(count, amount, model)
                                actualCostShownFromProgress = true
                            }
                        }
                    } else if (tracked.id == activePipelineWorkId) {
                        activePipelineWorkId = null
                        val aborted = tracked.state == WorkInfo.State.CANCELLED
                        when (tracked.state) {
                            WorkInfo.State.CANCELLED -> _refreshStatus.value = "Aborted"
                            WorkInfo.State.FAILED -> _refreshStatus.value =
                                "Error: ${tracked.outputData.getString(RefreshPipelineWorker.KEY_ERROR) ?: "Unknown error"}"
                            else -> {}
                        }
                        if (tracked.state == WorkInfo.State.SUCCEEDED && !actualCostShownFromProgress &&
                            tracked.outputData.keyValueMap.containsKey(RefreshPipelineWorker.KEY_ACTUAL_COST_AMOUNT)
                        ) {
                            _actualCost.value = ActualCostInfo(
                                tracked.outputData.getInt(RefreshPipelineWorker.KEY_ACTUAL_COST_ARTICLE_COUNT, 0),
                                tracked.outputData.getDouble(RefreshPipelineWorker.KEY_ACTUAL_COST_AMOUNT, 0.0),
                                tracked.outputData.getString(RefreshPipelineWorker.KEY_ACTUAL_COST_MODEL) ?: ""
                            )
                        }
                        loadData()
                        WorkManager.getInstance(application).pruneWork()
                        val statusAtCompletion = _refreshStatus.value
                        viewModelScope.launch {
                            delay(if (aborted) 3000L else 8000L)
                            if (_refreshStatus.value == statusAtCompletion) {
                                _refreshStatus.value = null
                                _refreshProgress.value = 0f
                            }
                        }
                    }
                }
        }
    }

    fun setTimeFilter(days: Int) {
        _selectedDays.value = days
        loadData()
    }

    fun loadData() {
        viewModelScope.launch {
            _isLoading.value = true
            val cutoff = if (_selectedDays.value > 0) DateUtils.cutoffIso(_selectedDays.value) else null
            try {
                _categories.value = categorizeArticlesUseCase.getCategories(sinceDate = cutoff)
                _stats.value = buildStats()
            } catch (_: Exception) {}

            try {
                _globalQuizAvailable.value = quizRepository.getAllWithQuestions().isNotEmpty()
                _globalQuizBestScore.value = settingsDataStore.globalQuizBestScore.first()
            } catch (_: Exception) {}

            _isLoading.value = false
        }
    }

    fun onSearchQueryChange(query: String) {
        _searchQuery.value = query
        searchJob?.cancel()
        if (query.isBlank()) {
            _searchResults.value = emptyList()
            return
        }
        searchJob = viewModelScope.launch {
            delay(400)
            try {
                _searchResults.value = articleRepository.getArticles(search = query, limit = 50)
            } catch (_: Exception) {}
        }
    }

    /** Full refresh using the configured lookback days from settings. */
    fun refresh() {
        if (_isRefreshing.value) return
        viewModelScope.launch {
            val days = settingsDataStore.lookbackDays.first()
            enqueuePipeline(
                workDataOf(
                    RefreshPipelineWorker.KEY_MODE to RefreshPipelineWorker.MODE_REFRESH,
                    RefreshPipelineWorker.KEY_LOOKBACK_DAYS to days
                )
            )
        }
    }

    /** Quick refresh — only fetch articles since the last successful fetch (lookback=0). */
    fun refreshSinceLast() {
        if (_isRefreshing.value) return
        enqueuePipeline(workDataOf(RefreshPipelineWorker.KEY_MODE to RefreshPipelineWorker.MODE_SINCE_LAST))
    }

    fun processCustomUrls(urls: List<String>) {
        if (_isRefreshing.value || _isEmbedding.value) return
        enqueuePipeline(
            workDataOf(
                RefreshPipelineWorker.KEY_MODE to RefreshPipelineWorker.MODE_CUSTOM_URLS,
                RefreshPipelineWorker.KEY_URLS to urls.toTypedArray()
            )
        )
    }

    /**
     * Enqueues [RefreshPipelineWorker] as unique work — [androidx.work.ExistingWorkPolicy.KEEP]
     * means a second enqueue while one is already running/pending is dropped, matching the
     * `_isRefreshing` guards above.
     */
    private fun enqueuePipeline(data: Data) {
        // Tag with the mode so observePipelineWork can tell which stats action is running, even
        // after this ViewModel is recreated mid-run.
        val request = OneTimeWorkRequestBuilder<RefreshPipelineWorker>()
            .setInputData(data)
            .apply { data.getString(RefreshPipelineWorker.KEY_MODE)?.let { addTag(it) } }
            .build()
        activePipelineWorkId = request.id
        WorkManager.getInstance(application)
            .enqueueUniqueWork(RefreshPipelineWorker.WORK_NAME, ExistingWorkPolicy.KEEP, request)
    }

    fun abortRefresh() {
        WorkManager.getInstance(application).cancelUniqueWork(RefreshPipelineWorker.WORK_NAME)
    }

    /** Generate embeddings for all summarized-but-not-yet-indexed articles. */
    fun embedArticles() {
        if (_isRefreshing.value || _isEmbedding.value) return
        embedJob = viewModelScope.launch {
            _isEmbedding.value = true
            _refreshStatus.value = "Generating embeddings…"
            var totalEmbedded = 0
            var aborted = false
            try {
                var batch: Int
                do {
                    batch = embedArticlesUseCase(limit = 50)
                    totalEmbedded += batch
                } while (batch > 0)
            } catch (e: CancellationException) {
                aborted = true
            } catch (_: Exception) {}
            withContext(NonCancellable) {
                loadData()
                _refreshStatus.value = when {
                    aborted -> "Embedding aborted"
                    embedArticlesUseCase.lastError != null -> "Embedding failed: ${embedArticlesUseCase.lastError}"
                    totalEmbedded > 0 -> "Indexed $totalEmbedded articles"
                    else -> "Nothing new to index"
                }
                _isEmbedding.value = false
                delay(if (aborted) 3000L else 8000L)
                _refreshStatus.value = null
            }
        }
    }

    fun abortEmbed() {
        embedJob?.cancel()
        embedJob = null
    }

    fun confirmCost() = costConfirmationGate.approve()

    fun declineCost() = costConfirmationGate.decline()

    fun dismissActualCost() {
        _actualCost.value = null
    }

    fun summarizeUnsummarized() = enqueueRetry(RefreshPipelineWorker.MODE_SUMMARIZE_UNSUMMARIZED)

    fun reScrapeFailures() = enqueueRetry(RefreshPipelineWorker.MODE_RESCRAPE)

    fun reSummarizeFailures() = enqueueRetry(RefreshPipelineWorker.MODE_RESUMMARIZE)

    /** Backfills tlc- catalogue tags onto articles summarized before the catalogue existed. */
    fun backfillTlcTags() = enqueueRetry(RefreshPipelineWorker.MODE_BACKFILL_TLC_TAGS)

    /**
     * Stats-section retry actions run in [RefreshPipelineWorker] — same foreground notification,
     * cost-confirmation gate and progress reporting as a refresh — so they keep going when the
     * app is backgrounded (a ViewModel-scoped run is frozen by Android once the app is cached).
     */
    private fun enqueueRetry(mode: String) {
        if (_isRefreshing.value || _isEmbedding.value) return
        enqueuePipeline(workDataOf(RefreshPipelineWorker.KEY_MODE to mode))
    }

    /**
     * Single source of truth for the stats card. loadDataQuietly() runs every 15s during a
     * pipeline run, so it must fill every field (a missing one defaults to 0 and hides its row,
     * including the retry spinner the user just tapped).
     */
    private suspend fun buildStats() = DashboardStats(
        totalArticles = articleRepository.countAll(),
        totalSources = sourceRepository.countEnabled(),
        totalSummaries = summaryRepository.countAll(),
        articlesLast24h = articleRepository.countLast24h(),
        totalEmbedded = embeddingRepository.countAll(),
        unembedded = articleRepository.countUnembedded(),
        scrapeFailed = articleRepository.countScrapeFailed(),
        unsummarized = articleRepository.countUnsummarized(),
        summaryFailed = summaryRepository.countFailed(),
        pendingScrape = articleRepository.countUnscraped(),
        duplicates = articleRepository.countDuplicates(),
        missingTlcTags = backfillTlcTagsUseCase.countPending()
    )

    /** Reload categories and stats without changing isLoading (avoids flicker during refresh). */
    private suspend fun loadDataQuietly() {
        val cutoff = if (_selectedDays.value > 0) DateUtils.cutoffIso(_selectedDays.value) else null
        try {
            _categories.value = categorizeArticlesUseCase.getCategories(sinceDate = cutoff)
            _stats.value = buildStats()
        } catch (_: Exception) {}
    }
}
