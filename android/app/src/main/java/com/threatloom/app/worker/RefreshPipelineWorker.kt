package com.threatloom.app.worker

import android.content.Context
import android.content.pm.ServiceInfo
import android.os.Build
import androidx.core.app.NotificationManagerCompat
import androidx.hilt.work.HiltWorker
import androidx.work.CoroutineWorker
import androidx.work.ForegroundInfo
import androidx.work.WorkInfo
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import com.threatloom.app.domain.service.CostConfirmationGate
import com.threatloom.app.domain.usecase.ActualCostInfo
import com.threatloom.app.domain.usecase.BackfillTlcTagsUseCase
import com.threatloom.app.domain.usecase.CostEstimate
import com.threatloom.app.domain.usecase.PipelineProgress
import com.threatloom.app.domain.usecase.ProcessCustomUrlsUseCase
import com.threatloom.app.domain.usecase.ReprocessFailuresUseCase
import com.threatloom.app.domain.usecase.RunPipelineUseCase
import com.threatloom.app.notification.RefreshNotificationHelper
import com.threatloom.app.util.AppEvent
import com.threatloom.app.util.AppLogger
import dagger.assisted.Assisted
import dagger.assisted.AssistedInject
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred

@HiltWorker
class RefreshPipelineWorker @AssistedInject constructor(
    @Assisted context: Context,
    @Assisted workerParams: WorkerParameters,
    private val runPipelineUseCase: RunPipelineUseCase,
    private val processCustomUrlsUseCase: ProcessCustomUrlsUseCase,
    private val reprocessFailuresUseCase: ReprocessFailuresUseCase,
    private val backfillTlcTagsUseCase: BackfillTlcTagsUseCase,
    private val costConfirmationGate: CostConfirmationGate,
    private val appEvent: AppEvent,
    private val appLogger: AppLogger
) : CoroutineWorker(context, workerParams) {

    companion object {
        private const val TAG = "RefreshPipelineWorker"

        const val WORK_NAME = "threatloom_pipeline_work"

        const val KEY_MODE = "mode"
        const val MODE_REFRESH = "refresh"
        const val MODE_SINCE_LAST = "refresh_since_last"
        const val MODE_CUSTOM_URLS = "custom_urls"

        // Stats-section retry actions. They run here (not in the ViewModel) so they get the same
        // foreground notification and survive the app being backgrounded/frozen.
        const val MODE_RESCRAPE = "rescrape_failures"
        const val MODE_RESUMMARIZE = "resummarize_failures"
        const val MODE_SUMMARIZE_UNSUMMARIZED = "summarize_unsummarized"
        const val MODE_BACKFILL_TLC_TAGS = "backfill_tlc_tags"

        const val KEY_LOOKBACK_DAYS = "lookback_days"
        const val KEY_URLS = "urls"

        const val KEY_STAGE = "stage"
        const val KEY_DETAIL = "detail"
        const val KEY_FRACTION = "fraction"

        const val STAGE_ACTUAL_COST = "actual_cost"
        const val KEY_ACTUAL_COST_ARTICLE_COUNT = "actual_cost_article_count"
        const val KEY_ACTUAL_COST_AMOUNT = "actual_cost_amount"
        const val KEY_ACTUAL_COST_MODEL = "actual_cost_model"

        const val KEY_ERROR = "error"
    }

    override suspend fun doWork(): Result {
        try {
            setForeground(buildForegroundInfo("Starting…", indeterminate = true))
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            // setForeground throws when the app isn't allowed to start a foreground service right
            // now (API 31+ background restriction, e.g. a rerun after the dataSync timeout stopped
            // the work) or the work is no longer running. Fail with a readable reason instead of
            // an unexplained "Unknown error".
            appLogger.e(TAG, "Could not enter foreground", e)
            return Result.failure(workDataOf(KEY_ERROR to "Couldn't start background processing: ${e.message ?: "unknown reason"}"))
        }
        appEvent.setPipelineRunning(true)

        var confirmDeferred: CompletableDeferred<Boolean>? = null
        var actualCostInfo: ActualCostInfo? = null
        try {
            val onProgress: suspend (PipelineProgress) -> Unit = { progress ->
                val text = if (progress.stage == "confirm") {
                    "Cost confirmation needed — tap to review"
                } else {
                    progress.detail
                }
                setProgress(
                    workDataOf(
                        KEY_STAGE to progress.stage,
                        KEY_DETAIL to progress.detail,
                        KEY_FRACTION to progress.overallFraction
                    )
                )
                when {
                    progress.stage == "confirm" -> notify(text, current = 0, total = 0, indeterminate = false)
                    progress.total > 0 -> notify(text, current = progress.current, total = progress.total, indeterminate = false)
                    else -> notify(text, current = 0, total = 0, indeterminate = true)
                }
            }
            val onConfirmCost: suspend (CostEstimate) -> CompletableDeferred<Boolean> = { estimate ->
                val deferred = costConfirmationGate.beginRequest(estimate)
                confirmDeferred = deferred
                deferred
            }
            val onActualCost: (ActualCostInfo) -> Unit = { info ->
                actualCostInfo = info
                setProgressAsync(
                    workDataOf(
                        KEY_STAGE to STAGE_ACTUAL_COST,
                        KEY_ACTUAL_COST_ARTICLE_COUNT to info.articleCount,
                        KEY_ACTUAL_COST_AMOUNT to info.actualCost,
                        KEY_ACTUAL_COST_MODEL to info.modelName
                    )
                )
            }
            val onRateLimited: () -> Unit = {
                appEvent.notifyRateLimited()
            }

            when (val mode = inputData.getString(KEY_MODE)) {
                MODE_REFRESH -> runPipelineUseCase(
                    lookbackDays = inputData.getInt(KEY_LOOKBACK_DAYS, 1),
                    onProgress = onProgress,
                    onConfirmCost = onConfirmCost,
                    onActualCost = onActualCost,
                    onRateLimited = onRateLimited
                )
                MODE_SINCE_LAST -> runPipelineUseCase(
                    lookbackDays = 0,
                    onProgress = onProgress,
                    onConfirmCost = onConfirmCost,
                    onActualCost = onActualCost,
                    onRateLimited = onRateLimited
                )
                MODE_CUSTOM_URLS -> processCustomUrlsUseCase(
                    urls = inputData.getStringArray(KEY_URLS)?.toList() ?: emptyList(),
                    onProgress = onProgress,
                    onConfirmCost = onConfirmCost,
                    onActualCost = onActualCost,
                    onRateLimited = onRateLimited
                )
                MODE_RESCRAPE -> reprocess(ReprocessFailuresUseCase.Mode.RESCRAPE, onProgress, onConfirmCost, onActualCost, onRateLimited)
                MODE_RESUMMARIZE -> reprocess(ReprocessFailuresUseCase.Mode.RESUMMARIZE, onProgress, onConfirmCost, onActualCost, onRateLimited)
                MODE_SUMMARIZE_UNSUMMARIZED -> reprocess(ReprocessFailuresUseCase.Mode.SUMMARIZE_UNSUMMARIZED, onProgress, onConfirmCost, onActualCost, onRateLimited)
                MODE_BACKFILL_TLC_TAGS -> backfillTlcTagsUseCase(
                    onProgress = onProgress,
                    onConfirmCost = onConfirmCost,
                    onActualCost = onActualCost
                )
                else -> throw IllegalArgumentException("Unknown pipeline mode: $mode")
            }
            // WorkInfo.progress is overwritten by the next setProgress (and empty once finished),
            // so the actual cost is also returned as output for the UI to read on completion.
            return Result.success(
                actualCostInfo?.let {
                    workDataOf(
                        KEY_ACTUAL_COST_ARTICLE_COUNT to it.articleCount,
                        KEY_ACTUAL_COST_AMOUNT to it.actualCost,
                        KEY_ACTUAL_COST_MODEL to it.modelName
                    )
                } ?: workDataOf()
            )
        } catch (e: CancellationException) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S &&
                stopReason == WorkInfo.STOP_REASON_FOREGROUND_SERVICE_TIMEOUT
            ) {
                appLogger.w(TAG, "Stopped: Android's foreground-service time limit for data sync was reached")
            }
            throw e
        } catch (e: Exception) {
            appLogger.e(TAG, "Pipeline failed", e)
            return Result.failure(workDataOf(KEY_ERROR to (e.message ?: e::class.java.simpleName)))
        } finally {
            confirmDeferred?.let { costConfirmationGate.cancelIfPending(it) }
            appEvent.setPipelineRunning(false)
        }
    }

    private suspend fun reprocess(
        mode: ReprocessFailuresUseCase.Mode,
        onProgress: suspend (PipelineProgress) -> Unit,
        onConfirmCost: suspend (CostEstimate) -> CompletableDeferred<Boolean>,
        onActualCost: (ActualCostInfo) -> Unit,
        onRateLimited: () -> Unit
    ) = reprocessFailuresUseCase(
        mode = mode,
        onProgress = onProgress,
        onConfirmCost = onConfirmCost,
        onActualCost = onActualCost,
        onRateLimited = onRateLimited
    )

    private fun buildForegroundInfo(text: String, current: Int = 0, total: Int = 0, indeterminate: Boolean = false): ForegroundInfo {
        val notification = RefreshNotificationHelper.build(applicationContext, id, text, current, total, indeterminate)
        return ForegroundInfo(RefreshNotificationHelper.NOTIFICATION_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
    }

    private fun notify(text: String, current: Int, total: Int, indeterminate: Boolean) {
        val notification = RefreshNotificationHelper.build(applicationContext, id, text, current, total, indeterminate)
        NotificationManagerCompat.from(applicationContext).notify(RefreshNotificationHelper.NOTIFICATION_ID, notification)
    }
}
