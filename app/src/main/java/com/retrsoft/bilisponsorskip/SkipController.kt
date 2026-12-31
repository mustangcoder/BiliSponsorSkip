package com.retrsoft.bilisponsorskip

import android.app.AndroidAppHelper
import android.app.Application
import android.content.ComponentName
import android.content.Intent
import android.os.Handler
import android.os.Looper
import android.widget.Toast
import java.lang.ref.WeakReference
import java.lang.reflect.Method
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CopyOnWriteArraySet
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

internal class SkipController(
    private val application: Application,
    private val settings: SettingsRepository,
    private val client: SponsorBlockClient = SponsorBlockClient { settings.current.serverUrl },
    private val localStatsStore: LocalSkipStatsStore,
    private val responseCache: SegmentResponseCache,
) {
    data class VideoKey(val bvid: String, val cid: String)

    data class UiSnapshot(
        val video: VideoKey?,
        val segments: List<SponsorBlockClient.Segment>,
        val allSegments: List<SponsorBlockClient.Segment>,
        val durationMs: Int,
        val currentPositionMs: Int,
        val showTitleLabel: Boolean,
        val showProgressMarkers: Boolean,
        val showSubmissionButton: Boolean,
        val hideDetailAdBanner: Boolean,
        val hideMineGameCenterCard: Boolean,
        val userId: String,
    )

    private data class VideoSegments(
        val segments: List<SponsorBlockClient.Segment>,
        val expiresAt: Long,
    )

    private val executor = Executors.newSingleThreadExecutor { task ->
        Thread(task, "BiliSponsorSkip-network").apply { isDaemon = true }
    }
    // 统计按发生顺序串行落盘，避免播放器主线程等待 commit 或被网络重试阻塞。
    private val statsExecutor = Executors.newSingleThreadExecutor { task ->
        Thread(task, "BiliSponsorSkip-stats").apply { isDaemon = true }
    }
    private val mainHandler = Handler(Looper.getMainLooper())
    private val activeVideo = AtomicReference<VideoKey?>()
    private val ai = AiFeed(
        ::notifyUiStateChanged,
        outbox = if (BuildConfig.AI_URL.isEmpty()) null else RouteOutbox(application) { settings.ai.config },
    )
    private val segmentCache = ConcurrentHashMap<VideoKey, VideoSegments>()
    private val loading = ConcurrentHashMap.newKeySet<VideoKey>()
    private val retryAfter = ConcurrentHashMap<VideoKey, Long>()
    private val notifiedVideos = ConcurrentHashMap.newKeySet<VideoKey>()
    private val diagnosticWatchdogs = ConcurrentHashMap.newKeySet<VideoKey>()
    private val reportedFailures = ConcurrentHashMap.newKeySet<String>()
    private val reportedSettings = ConcurrentHashMap.newKeySet<String>()
    private val uiStateListeners = CopyOnWriteArraySet<() -> Unit>()
    private val uiNotificationScheduled = AtomicBoolean(false)
    private val skipGuard = SegmentSkipGuard()
    private val muteGuard = SegmentSkipGuard()
    private val playbackMute = PlaybackMuteGuard()

    @Volatile
    private var playerHookReady = false

    @Volatile
    private var lastPositionAt = 0L

    @Volatile
    private var playerRef: WeakReference<Any>? = null

    @Volatile
    private var seekMethod: Method? = null

    @Volatile
    private var positionMethod: Method? = null

    @Volatile
    private var lastCheckAt = 0L

    @Volatile
    private var lastCheckedPositionMs: Int? = null

    @Volatile
    private var suppressUntil = 0L

    @Volatile
    private var durationMs = 0

    @Volatile
    private var currentPositionMs = 0

    @Volatile
    private var playerNotice: InteractivePlayerNotice? = null

    @Volatile
    private var activeManualNoticeKey: String? = null

    @Volatile
    private var pointJumpGuardKey: String? = null

    @Volatile
    private var configuredServer = settings.current.serverUrl
    @Volatile
    private var appliedCacheEpoch = settings.current.cacheEpoch
    @Volatile
    private var cacheEnabled = settings.current.cacheEnabled

    init {
        if (!cacheEnabled) responseCache.clear()
        settings.ai.changed = {
            ai.clear()
            clearManualSkipNotice()
            notifyUiStateChanged()
        }
        settings.onSettingsChanged = {
            val updated = settings.current
            if (!updated.enabled || updated.categoryMode("sponsor") == CategoryMode.DISABLED) {
                ai.clear()
                clearManualSkipNotice()
            }
            val serverChanged = configuredServer != updated.serverUrl
            val epochChanged = appliedCacheEpoch != updated.cacheEpoch
            val cacheJustDisabled = cacheEnabled && !updated.cacheEnabled
            cacheEnabled = updated.cacheEnabled
            if (serverChanged || epochChanged || cacheJustDisabled) {
                configuredServer = updated.serverUrl
                appliedCacheEpoch = updated.cacheEpoch
                segmentCache.clear()
                retryAfter.clear()
                if (responseCache.serverUrl != updated.serverUrl || responseCache.epoch != updated.cacheEpoch) {
                    responseCache.rebind(updated.serverUrl, updated.cacheEpoch)
                } else {
                    responseCache.clear()
                }
                restoreMutedPlayback("缓存或服务器设置已变更")
            }
            if (!updated.muteSegments) restoreMutedPlayback("静音片段设置已关闭")
            pointJumpGuardKey = null
            notifyUiStateChanged()
        }
    }

    fun addUiStateListener(listener: () -> Unit) {
        uiStateListeners += listener
        mainHandler.post(listener)
    }

    private fun notifyUiStateChanged() {
        if (!uiNotificationScheduled.compareAndSet(false, true)) return
        mainHandler.post {
            uiNotificationScheduled.set(false)
            uiStateListeners.forEach { listener ->
                runCatching(listener).onFailure { Log.e("UI state listener failed", it) }
            }
        }
    }

    fun updateVideo(bvid: String, cid: String) {
        if (!bvid.startsWith("BV") || cid.isBlank() || cid == "0") return
        val preferences = settings.refresh()
        val settingsSignature = "submission=${preferences.showSubmissionButton}; userIdConfigured=${Identity.isValid(preferences.userId)}"
        if (reportedSettings.add(settingsSignature)) Log.d("settings refreshed: $settingsSignature")
        if (!preferences.enabled) return
        val next = VideoKey(bvid.trim(), cid.trim())
        if (activeVideo.get() != next) {
            restoreMutedPlayback("视频已切换")
            if (!preferences.cacheEnabled) segmentCache.clear()
            activeVideo.set(next)
            ai.clear()
            durationMs = 0
            currentPositionMs = 0
            lastCheckAt = 0L
            lastCheckedPositionMs = null
            suppressUntil = 0L
            skipGuard.clear()
            muteGuard.clear()
            pointJumpGuardKey = null
            clearManualSkipNotice()
            Log.d("video changed: ${next.bvid}+${next.cid}")
            notifyUiStateChanged()
        }
        val cached = cachedSegments(next)
        if (cached == null) ensureLoaded(next) else notifySegmentsFound(next, cached, preferences)
    }

    fun bindPlayer(player: Any, fallbackSeekMethod: Method, fallbackPositionMethod: Method? = null) {
        val previous = playerRef?.get()
        if (previous != null && previous !== player) {
            restoreMutedPlayback("播放器实例已更换")
            muteGuard.clear()
        }
        playerRef = WeakReference(player)
        seekMethod = fallbackSeekMethod
        positionMethod = fallbackPositionMethod
    }

    /**
     * Read the current player position directly when the user marks a segment boundary, rather than
     * waiting for the next callback or the 500 ms fallback poll. The host getter is int milliseconds.
     */
    fun sampleCurrentPosition(): Int {
        val player = playerRef?.get() ?: return currentPositionMs
        val method = positionMethod ?: return currentPositionMs
        val sampled = (runCatching { method.invokeUnwrapped(player) }.getOrNull() as? Number)?.toInt()
            ?: return currentPositionMs
        if (sampled < 0) return currentPositionMs
        currentPositionMs = sampled
        return sampled
    }

    fun clearVideo(reason: String) {
        restoreMutedPlayback("视频已清空：$reason")
        muteGuard.clear()
        pointJumpGuardKey = null
        val previous = activeVideo.getAndSet(null) ?: return
        ai.clear()
        durationMs = 0
        currentPositionMs = 0
        lastCheckAt = 0L
        lastCheckedPositionMs = null
        suppressUntil = 0L
        skipGuard.clear()
        clearManualSkipNotice()
        Log.d("video cleared: ${previous.bvid}+${previous.cid}; reason=$reason")
        notifyUiStateChanged()
    }

    fun currentVideo(): VideoKey? = activeVideo.get()

    fun hideDetailBanner(): Boolean = settings.current.let { effectiveHideDetailAdBanner(it.enabled, it.hideDetailAdBanner) }

    fun canPollPlayer(): Boolean = activeVideo.get() != null && settings.current.enabled

    // 只读内存中的播放和请求状态，不主动读取播放器或触发社区、AI 请求。
    fun diagnosis(): PlaybackStatus {
        val key = currentVideo()
        val now = System.currentTimeMillis()
        val preferences = settings.current
        val mode = preferences.categoryMode("sponsor")
        val config = settings.ai.config
        val segments = key?.let { segmentCache[it] }?.takeIf { it.expiresAt > now }?.segments
        val community = when {
            !preferences.enabled -> "空降助手已关闭"
            key == null -> "等待视频信息"
            segments != null -> {
                val count = segments.count { it.category == "sponsor" && it.actionType == SponsorBlockClient.ACTION_SKIP }
                if (count == 0) "无赞助标记" else "已有 $count 段赞助标记"
            }
            key in loading -> "正在查询"
            (retryAfter[key] ?: 0) > now -> "查询失败 · 等待重试"
            else -> "等待查询"
        }
        val status = when {
            !preferences.enabled -> "未提交 · 空降助手已关闭"
            !config.enabled -> "未提交 · AI 开关已关闭"
            !config.active -> "未提交 · 请检查 AI 设置"
            mode == CategoryMode.DISABLED -> "未提交 · 赞助分类已关闭"
            key == null -> "未提交 · 等待 BV 号和 CID"
            else -> ai.diagnostic(key) ?: "未提交 · 等待播放进度"
        }
        val player = when {
            !playerHookReady && playerRef?.get() == null -> "等待播放器挂钩"
            lastCheckedPositionMs == null -> "等待播放进度"
            now - lastPositionAt > 4000 -> "进度暂停 · ${currentPositionMs / 1000} 秒"
            else -> "进度 ${currentPositionMs / 1000} 秒"
        }
        val skip = when (mode) {
            CategoryMode.DISABLED -> "赞助分类关闭"
            CategoryMode.SHOW_OVERLAY -> "仅提示"
            CategoryMode.MANUAL_SKIP -> "手动跳过"
            CategoryMode.AUTO_SKIP -> "自动跳过"
        }
        return PlaybackStatus(config.active, player, key, community, status, skip, backup = ai.usingBackup, line = ai.lineName)
    }

    fun categoryColor(category: String, preview: Boolean): Int = settings.current.categoryColor(category, preview)

    fun bindPlayerNotice(notice: InteractivePlayerNotice) {
        playerNotice = notice
    }

    fun updateDuration(valueMs: Int) {
        if (valueMs > 0 && durationMs != valueMs) {
            durationMs = valueMs
            notifyUiStateChanged()
        }
    }

    fun uiSnapshot(): UiSnapshot {
        val video = activeVideo.get()
        val preferences = settings.current
        val segments = if (video != null && preferences.enabled) {
            playbackSegments(video, preferences)
        } else {
            emptyList()
        }
        return UiSnapshot(
            video = video,
            segments = segments,
            allSegments = if (video != null && preferences.enabled) cachedSegments(video).orEmpty() else emptyList(),
            durationMs = durationMs,
            currentPositionMs = currentPositionMs,
            showTitleLabel = preferences.enabled && preferences.showTitleLabel,
            showProgressMarkers = preferences.enabled && preferences.showProgressMarkers,
            showSubmissionButton = preferences.enabled && preferences.showSubmissionButton,
            hideDetailAdBanner = effectiveHideDetailAdBanner(
                moduleEnabled = preferences.enabled,
                hideEnabled = preferences.hideDetailAdBanner,
            ),
            hideMineGameCenterCard = preferences.enabled && preferences.hideMineGameCenterCard,
            userId = preferences.userId,
        )
    }

    fun submitSegment(
        category: String,
        startMs: Int,
        endMs: Int,
        callback: (SponsorBlockClient.MutationResult) -> Unit,
    ) {
        val key = activeVideo.get()
        val preferences = settings.refresh()
        val validationError = when {
            key == null -> "当前视频信息尚未就绪"
            !Identity.isValid(preferences.userId) -> "请先在模块设置中填写至少 32 位的提交者 ID"
            category !in SettingsContract.CATEGORIES -> "片段类别无效"
            submissionActionType(category) == SponsorBlockClient.ACTION_POI && startMs < 0 -> "精彩时刻的时间无效"
            submissionActionType(category) in setOf(SponsorBlockClient.ACTION_SKIP, SponsorBlockClient.ACTION_MUTE) &&
                (startMs < 0 || endMs <= startMs) -> "片段起止时间无效"
            else -> null
        }
        if (validationError != null || key == null) {
            mainHandler.post { callback(SponsorBlockClient.MutationResult(false, -1, validationError.orEmpty())) }
            return
        }
        executor.execute {
            val result = client.submitSegment(
                bvid = key.bvid,
                cid = key.cid,
                userId = preferences.userId,
                category = category,
                startMs = startMs,
                endMs = endMs,
                durationMs = durationMs,
            )
            if (result.successful) reloadSegments(key)
            mainHandler.post { callback(result) }
        }
    }

    fun vote(
        segment: SponsorBlockClient.Segment,
        type: Int,
        callback: (SponsorBlockClient.MutationResult) -> Unit,
    ) {
        val key = activeVideo.get()
        val preferences = settings.refresh()
        val validationError = when {
            key == null -> "当前视频信息尚未就绪"
            !Identity.isValid(preferences.userId) -> "请先在模块设置中填写至少 32 位的提交者 ID"
            segment.isAi -> "AI 片段不能提交社区投票"
            segment.uuid.isBlank() -> "该片段没有可投票的 ID"
            type !in 0..1 -> "投票类型无效"
            else -> null
        }
        if (validationError != null || key == null) {
            mainHandler.post { callback(SponsorBlockClient.MutationResult(false, -1, validationError.orEmpty())) }
            return
        }
        executor.execute {
            val result = client.vote(segment.uuid, preferences.userId, type)
            if (result.successful) {
                segmentCache.computeIfPresent(key) { _, cached ->
                    cached.copy(segments = cached.segments.map {
                        if (it.uuid == segment.uuid) it.copy(votes = it.votes + if (type == 1) 1 else -1) else it
                    })
                }
                responseCache.remove(SponsorBlockClient.hashPrefix(key.bvid))
                notifyUiStateChanged()
            }
            mainHandler.post { callback(result) }
        }
    }

    fun refreshSegments(callback: (SponsorBlockClient.Result) -> Unit) {
        val key = activeVideo.get()
        if (key == null) {
            mainHandler.post { callback(SponsorBlockClient.Result.Failure(false, "当前视频信息尚未就绪")) }
            return
        }
        executor.execute {
            val requestedServer = settings.current.serverUrl
            val result = fetchSponsorSegments(key, bypassCache = true)
            if (requestedServer != settings.current.serverUrl) {
                mainHandler.post { callback(SponsorBlockClient.Result.Failure(false, "刷新期间服务器已切换，请重试")) }
                return@execute
            }
            if (result is SponsorBlockClient.Result.Success) {
                storeSegments(key, result.segments)
                retryAfter.remove(key)
                Log.d("refreshed ${result.segments.size} special segment(s) for ${key.bvid}+${key.cid}")
                notifyUiStateChanged()
            }
            mainHandler.post {
                if (activeVideo.get() == key) callback(result)
                else callback(SponsorBlockClient.Result.Failure(false, "刷新期间视频已切换"))
            }
        }
    }

    fun onPlayerHookInstalled(description: String) {
        playerHookReady = true
        Log.d("player hook installed: $description")
    }

    fun reportPlayerFailure(stage: String, error: Throwable? = null, detail: String? = null) {
        val message = buildString {
            append(detail ?: error?.message ?: "未知错误")
            error?.let {
                if (detail != null && !it.message.isNullOrBlank()) append(": ${it.message}")
            }
        }
        Log.e("automatic skip failure [$stage]: $message", error)
        val deduplicationKey = "$stage:${error?.javaClass?.name}:$message"
        if (reportedFailures.add(deduplicationKey)) {
            showToast("自动跳过失败[$stage]：${diagnosticText(error, message)}", Toast.LENGTH_LONG)
        }
    }

    fun onPosition(positionMs: Int) {
        if (positionMs < 0) return
        currentPositionMs = positionMs
        skipGuard.observe(positionMs)
        muteGuard.observe(positionMs)
        val now = System.currentTimeMillis()
        lastPositionAt = now
        if (now < suppressUntil || now - lastCheckAt < CHECK_INTERVAL_MS) return
        val previousCheckedPositionMs = lastCheckedPositionMs
        val elapsedSincePreviousCheckMs = if (lastCheckAt > 0L) now - lastCheckAt else null
        lastCheckAt = now
        lastCheckedPositionMs = positionMs

        val key = activeVideo.get() ?: return
        val preferences = settings.current
        if (!preferences.enabled) {
            restoreMutedPlayback("模块已关闭")
            return
        }
        val community = cachedSegments(key)
        if (community == null) ensureLoaded(key)
        if (settings.ai.config.active && preferences.categoryMode("sponsor") != CategoryMode.DISABLED) {
            ai.poll(key, settings.ai.config, now)
        }
        val segments = playbackSegments(key, preferences, community.orEmpty())
        val autoPoint = selectUpcomingPoint(
            segments,
            positionMs,
            CategoryMode.AUTO_SKIP,
            preferences,
        )
        if (autoPoint != null) {
            clearManualSkipNotice()
            restoreMutedPlayback("自动跳转精彩时刻")
            val attemptKey = pointKey(key, autoPoint)
            if (pointJumpGuardKey == attemptKey) return
            val player = playerRef?.get() ?: run {
                reportPlayerFailure("播放器实例", detail = "检测到自动精彩时刻，但播放器引用为空")
                return
            }
            pointJumpGuardKey = attemptKey
            suppressUntil = now + SEEK_COOLDOWN_MS
            if (seek(player, autoPoint.startMs, autoPoint)) {
                suppressUntil = now + SEEK_COOLDOWN_MS
                Log.d("jumped to highlight ${autoPoint.startMs} (${autoPoint.uuid})")
                recordLocalSkip((autoPoint.startMs - positionMs).coerceAtLeast(0))
                if (preferences.notifySkipped) {
                    showToast("已跳至：${autoPoint.category.categoryLabel()}")
                }
            }
            return
        } else {
            pointJumpGuardKey = null
        }
        val autoSkipSegment = segments.firstOrNull {
            it.actionType == SponsorBlockClient.ACTION_SKIP &&
                preferences.categoryMode(it.category) == CategoryMode.AUTO_SKIP &&
                positionMs >= it.startMs && positionMs < it.endMs
        }
        if (autoSkipSegment != null) {
            clearManualSkipNotice()
            restoreMutedPlayback("进入自动跳过片段")
            val enteredContinuously = segmentEnteredContinuously(
                previousPositionMs = previousCheckedPositionMs,
                currentPositionMs = positionMs,
                segmentStartMs = autoSkipSegment.startMs,
                elapsedMs = elapsedSincePreviousCheckMs,
            )
            if (!shouldAutoSkipSegment(
                    skipOnSeek = preferences.skipOnSeek,
                    positionMs = positionMs,
                    segmentStartMs = autoSkipSegment.startMs,
                    enteredContinuously = enteredContinuously,
                )
            ) return
            val player = playerRef?.get() ?: run {
                reportPlayerFailure("播放器实例", detail = "已进入片段，但播放器引用为空")
                return
            }
            if (activeVideo.get() != key || !settings.current.enabled) return
            if (autoSkipSegment.isAi && autoSkipSegment !in playbackSegments(key, settings.current)) return
            if (!skipGuard.tryAcquire(autoSkipSegment.uuid, autoSkipSegment.startMs, autoSkipSegment.endMs)) return
            // Set the cooldown before invoking the player: seek may synchronously report progress.
            suppressUntil = now + SEEK_COOLDOWN_MS
            if (seek(player, autoSkipSegment.endMs, autoSkipSegment)) {
                suppressUntil = now + SEEK_COOLDOWN_MS
                Log.d("skipped ${autoSkipSegment.startMs}..${autoSkipSegment.endMs} (${autoSkipSegment.uuid})")
                recordLocalSkip((autoSkipSegment.endMs - positionMs).coerceAtLeast(0))
                if (preferences.notifySkipped) {
                    val durationSeconds = ((autoSkipSegment.endMs - autoSkipSegment.startMs) / 1000.0).toInt().coerceAtLeast(1)
                    showToast("已跳过：${autoSkipSegment.playbackLabel()}（约 ${durationSeconds} 秒）")
                }
            }
            return
        }

        val autoMuteSegment = segments.firstOrNull {
            it.actionType == SponsorBlockClient.ACTION_MUTE &&
                preferences.categoryMode(it.category) == CategoryMode.AUTO_SKIP &&
                positionMs >= it.startMs && positionMs < it.endMs
        }
        if (autoMuteSegment != null) {
            clearManualSkipNotice()
            val player = playerRef?.get()
            val visitKey = muteVisitKey(key, autoMuteSegment)
            if (player == null) {
                restoreMutedPlayback("播放器引用为空")
                reportPlayerFailure("播放器实例", detail = "已进入静音片段，但播放器引用为空")
                return
            }
            if (playbackMute.isHolding(player, visitKey)) return
            val enteredContinuously = segmentEnteredContinuously(
                previousPositionMs = previousCheckedPositionMs,
                currentPositionMs = positionMs,
                segmentStartMs = autoMuteSegment.startMs,
                elapsedMs = elapsedSincePreviousCheckMs,
            )
            if (!shouldAutoSkipSegment(
                    skipOnSeek = preferences.skipOnSeek,
                    positionMs = positionMs,
                    segmentStartMs = autoMuteSegment.startMs,
                    enteredContinuously = enteredContinuously,
                )
            ) return
            if (!muteGuard.tryAcquire(autoMuteSegment.uuid, autoMuteSegment.startMs, autoMuteSegment.endMs)) return
            if (playbackMute.mute(player, visitKey)) {
                Log.d("muted ${autoMuteSegment.startMs}..${autoMuteSegment.endMs} (${autoMuteSegment.uuid})")
                if (preferences.notifySkipped) {
                    val durationSeconds = ((autoMuteSegment.endMs - autoMuteSegment.startMs) / 1000.0)
                        .toInt().coerceAtLeast(1)
                    showToast("已静音：${autoMuteSegment.category.categoryLabel()}（约 ${durationSeconds} 秒）")
                }
            } else {
                reportPlayerFailure("静音", detail = "当前播放器未提供可用的音量接口或设置音量失败")
            }
            return
        }

        restoreMutedPlayback("离开静音片段")
        val manualPoint = selectUpcomingPoint(
            segments,
            positionMs,
            CategoryMode.MANUAL_SKIP,
            preferences,
        )
        if (manualPoint != null) {
            showManualPointNotice(key, manualPoint)
            return
        }
        val manualSegment = segments.firstOrNull {
            preferences.categoryMode(it.category) == CategoryMode.MANUAL_SKIP &&
                positionMs >= it.startMs && positionMs < it.endMs
        }
        val manualSegmentEnteredContinuously = segmentEnteredContinuously(
            previousPositionMs = previousCheckedPositionMs,
            currentPositionMs = positionMs,
            segmentStartMs = manualSegment?.startMs,
            elapsedMs = elapsedSincePreviousCheckMs,
        )
        val noticeAlreadyActive = manualSegment != null &&
            activeManualNoticeKey == manualNoticeKey(key, manualSegment)
        if (manualSegment == null || !shouldPresentManualSkipNotice(
                skipOnSeek = preferences.skipOnSeek,
                positionMs = positionMs,
                segmentStartMs = manualSegment.startMs,
                noticeAlreadyActive = noticeAlreadyActive,
                enteredContinuously = manualSegmentEnteredContinuously,
            )
        ) {
            clearManualSkipNotice()
        } else {
            showManualSegmentNotice(key, manualSegment)
        }
    }

    private fun restoreMutedPlayback(reason: String) {
        if (playbackMute.activeVisitKey() == null) return
        if (playbackMute.restore()) {
            Log.d("unmuted playback ($reason)")
        } else {
            reportPlayerFailure("恢复音量", detail = "无法恢复静音前的播放器音量（$reason）")
        }
    }

    private fun muteVisitKey(key: VideoKey, segment: SponsorBlockClient.Segment): String =
        "${key.bvid}:${key.cid}:${segment.actionType}:${segment.uuid}:${segment.startMs}:${segment.endMs}"

    private fun pointKey(key: VideoKey, segment: SponsorBlockClient.Segment): String =
        "${key.bvid}:${key.cid}:${segment.uuid}:${segment.startMs}"

    private fun showManualPointNotice(key: VideoKey, segment: SponsorBlockClient.Segment) {
        val noticeKey = manualNoticeKey(key, segment)
        if (activeManualNoticeKey == noticeKey) return
        clearManualSkipNotice()
        activeManualNoticeKey = noticeKey
        val label = segment.category.categoryLabel()
        val shown = playerNotice?.showAction(
            message = "要跳到${label}吗？",
            actionText = "跳转",
            durationMs = PERSISTENT_PLAYER_NOTICE_DURATION_MS,
            onAction = { jumpToManualPoint(key, segment) },
            onDismiss = {},
        ) == true
        if (shown) {
            Log.d("manual highlight notice shown for ${segment.startMs} (${segment.uuid})")
        } else {
            Log.e("interactive player notice unavailable for manual highlight: ${segment.uuid}")
            showToast("检测到可跳转的${label}片段")
        }
    }

    private fun jumpToManualPoint(key: VideoKey, segment: SponsorBlockClient.Segment) {
        mainHandler.post {
            if (activeVideo.get() != key || currentPositionMs >= segment.startMs || !settings.current.enabled) return@post
            val player = playerRef?.get() ?: run {
                reportPlayerFailure("播放器实例", detail = "手动跳转精彩时刻时播放器引用为空")
                return@post
            }
            val attemptKey = pointKey(key, segment)
            if (pointJumpGuardKey == attemptKey) return@post
            pointJumpGuardKey = attemptKey
            val position = currentPositionMs
            restoreMutedPlayback("手动跳转精彩时刻")
            suppressUntil = System.currentTimeMillis() + SEEK_COOLDOWN_MS
            if (seek(player, segment.startMs, segment)) {
                suppressUntil = System.currentTimeMillis() + SEEK_COOLDOWN_MS
                recordLocalSkip((segment.startMs - position).coerceAtLeast(0))
                Log.d("manually jumped to highlight ${segment.startMs} (${segment.uuid})")
                if (settings.current.notifySkipped) {
                    showToast("已跳至：${segment.category.categoryLabel()}")
                }
            }
            activeManualNoticeKey = null
        }
    }

    // 新版 TTL 缓存、刷新和投票只处理社区片段。AI 结果只混入当前分 P 的播放视图。
    private fun playbackSegments(
        key: VideoKey,
        preferences: SettingsSnapshot,
        community: List<SponsorBlockClient.Segment> = cachedSegments(key).orEmpty(),
    ): List<SponsorBlockClient.Segment> {
        val candidates = if (settings.ai.config.active) {
            ai.segments(key).filter { durationMs <= 0 || it.endMs <= durationMs }
        } else {
            emptyList()
        }
        return combineSegments(community, candidates).activeBy(preferences)
    }

    private fun showManualSegmentNotice(
        key: VideoKey,
        segment: SponsorBlockClient.Segment,
    ) {
        val noticeKey = manualNoticeKey(key, segment)
        if (activeManualNoticeKey == noticeKey) return
        clearManualSkipNotice()
        activeManualNoticeKey = noticeKey
        val label = segment.playbackLabel()
        val isMute = segment.actionType == SponsorBlockClient.ACTION_MUTE
        val shown = playerNotice?.showAction(
            message = if (isMute) "要静音${label}片段吗？" else "${label}片段",
            actionText = if (isMute) "静音" else "跳过",
            // PlayerToast measures duration using wall-clock time, while segment bounds use
            // playback time. Its 100000 ms sentinel disables native auto-expiry; the controller
            // still dismisses the notice as soon as playback leaves this segment.
            durationMs = PERSISTENT_PLAYER_NOTICE_DURATION_MS,
            onAction = {
                if (isMute) muteManualSegment(key, segment) else skipManualSegment(key, segment)
            },
            onDismiss = {},
        ) == true
        if (shown) {
            Log.d(
                "manual ${segment.actionType} notice shown for ${segment.startMs}..${segment.endMs}; " +
                    "lifetime=until-segment-exit",
            )
        }
        if (!shown) {
            Log.e("interactive player notice unavailable for manual segment: ${segment.category}/${segment.actionType}")
            showToast(if (isMute) "检测到可手动静音的${label}片段" else "检测到${label}片段，可手动跳过")
        }
    }

    private fun skipManualSegment(key: VideoKey, segment: SponsorBlockClient.Segment) {
        mainHandler.post {
            if (activeVideo.get() != key || currentPositionMs !in segment.startMs until segment.endMs) return@post
            if (!settings.current.enabled || (segment.isAi && segment !in playbackSegments(key, settings.current))) return@post
            val player = playerRef?.get() ?: run {
                reportPlayerFailure("播放器实例", detail = "手动跳过时播放器引用为空")
                return@post
            }
            val position = currentPositionMs
            restoreMutedPlayback("手动跳过")
            if (!skipGuard.tryAcquire(segment.uuid, segment.startMs, segment.endMs)) return@post
            suppressUntil = System.currentTimeMillis() + SEEK_COOLDOWN_MS
            if (seek(player, segment.endMs, segment)) {
                suppressUntil = System.currentTimeMillis() + SEEK_COOLDOWN_MS
                recordLocalSkip((segment.endMs - position).coerceAtLeast(0))
                Log.d("manually skipped ${segment.startMs}..${segment.endMs} (${segment.uuid})")
                if (settings.current.notifySkipped) {
                    val durationSeconds = ((segment.endMs - segment.startMs) / 1000.0).toInt().coerceAtLeast(1)
                    showToast("已手动跳过：${segment.playbackLabel()}（约 ${durationSeconds} 秒）")
                }
            }
            activeManualNoticeKey = null
        }
    }

    private fun muteManualSegment(key: VideoKey, segment: SponsorBlockClient.Segment) {
        mainHandler.post {
            if (activeVideo.get() != key || currentPositionMs !in segment.startMs until segment.endMs) return@post
            if (!settings.current.muteSegments || !settings.current.enabled) return@post
            val player = playerRef?.get() ?: run {
                reportPlayerFailure("播放器实例", detail = "手动静音时播放器引用为空")
                return@post
            }
            val visitKey = muteVisitKey(key, segment)
            if (playbackMute.isHolding(player, visitKey)) {
                activeManualNoticeKey = null
                return@post
            }
            if (!muteGuard.tryAcquire(segment.uuid, segment.startMs, segment.endMs)) return@post
            if (playbackMute.mute(player, visitKey)) {
                Log.d("manually muted ${segment.startMs}..${segment.endMs} (${segment.uuid})")
                if (settings.current.notifySkipped) {
                    val durationSeconds = ((segment.endMs - segment.startMs) / 1000.0).toInt().coerceAtLeast(1)
                    showToast("已手动静音：${segment.category.categoryLabel()}（约 ${durationSeconds} 秒）")
                }
            } else {
                reportPlayerFailure("静音", detail = "手动静音失败：当前播放器未提供可用的音量接口或设置音量失败")
            }
            activeManualNoticeKey = null
        }
    }

    private fun clearManualSkipNotice() {
        if (activeManualNoticeKey == null) return
        activeManualNoticeKey = null
        playerNotice?.dismiss()
    }

    private fun manualNoticeKey(key: VideoKey, segment: SponsorBlockClient.Segment): String =
        "${key.bvid}:${key.cid}:${segment.actionType}:${segment.uuid}:${segment.startMs}:${segment.endMs}"

    private fun cachedSegments(key: VideoKey): List<SponsorBlockClient.Segment>? {
        val cached = segmentCache[key] ?: return null
        if (System.currentTimeMillis() < cached.expiresAt) return cached.segments
        segmentCache.remove(key, cached)
        return null
    }

    private fun storeSegments(key: VideoKey, segments: List<SponsorBlockClient.Segment>) {
        segmentCache[key] = VideoSegments(segments, System.currentTimeMillis() + SegmentResponseCache.TTL_MS)
    }

    fun clearSegmentCaches() {
        segmentCache.clear()
        responseCache.clear()
        restoreMutedPlayback("片段缓存已清除")
        notifyUiStateChanged()
        Log.d("segment caches cleared for ${application.packageName} (epoch=${settings.current.cacheEpoch})")
    }

    fun cacheStatusSnapshot(): HostCacheSnapshot {
        val stats = responseCache.stats()
        return HostCacheSnapshot(
            hostPackage = application.packageName,
            enabled = settings.current.cacheEnabled,
            entryCount = stats.entryCount,
            sizeBytes = stats.sizeBytes,
            maxEntries = stats.maxEntries,
            maxSizeBytes = stats.maxSizeBytes,
            dailyHits = stats.dailyHits,
            dailyBytesRead = stats.dailyBytesRead,
        )
    }

    fun publishCacheStatus(replyPackage: String) {
        if (replyPackage != SettingsContract.MODULE_PACKAGE && replyPackage !in SettingsContract.TARGET_PACKAGES) return
        val snapshot = cacheStatusSnapshot()
        runCatching {
            application.sendBroadcast(
                Intent(SettingsContract.ACTION_CACHE_STATUS)
                    .setPackage(replyPackage)
                    .addFlags(Intent.FLAG_INCLUDE_STOPPED_PACKAGES)
                    .putExtra(SettingsContract.EXTRA_CACHE_HOST_PACKAGE, snapshot.hostPackage)
                    .putExtra(SettingsContract.EXTRA_CACHE_ENABLED, snapshot.enabled)
                    .putExtra(SettingsContract.EXTRA_CACHE_ENTRIES, snapshot.entryCount)
                    .putExtra(SettingsContract.EXTRA_CACHE_SIZE_BYTES, snapshot.sizeBytes)
                    .putExtra(SettingsContract.EXTRA_CACHE_MAX_ENTRIES, snapshot.maxEntries)
                    .putExtra(SettingsContract.EXTRA_CACHE_MAX_SIZE_BYTES, snapshot.maxSizeBytes)
                    .putExtra(SettingsContract.EXTRA_CACHE_DAILY_HITS, snapshot.dailyHits)
                    .putExtra(SettingsContract.EXTRA_CACHE_DAILY_BYTES_READ, snapshot.dailyBytesRead),
            )
        }.onFailure { Log.e("failed to publish segment cache status", it) }
    }

    private fun fetchSponsorSegments(key: VideoKey, bypassCache: Boolean): SponsorBlockClient.Result {
        val preferences = settings.current
        val requestedServer = preferences.serverUrl
        val prefix = SponsorBlockClient.hashPrefix(key.bvid)
        if (preferences.cacheEnabled && requestedServer == configuredServer && !bypassCache) {
            responseCache.get(prefix, countAsHit = true)?.let { payload ->
                val parsed = client.parsePayload(payload, key.bvid, key.cid)
                if (parsed is SponsorBlockClient.Result.Success) {
                    Log.d("segment response cache hit for ${key.bvid}+${key.cid} (prefix=$prefix)")
                    return parsed
                }
                Log.e("discarding unreadable cached segment response for prefix=$prefix")
                responseCache.remove(prefix)
            }
        }
        return when (val raw = client.fetchRawSegments(key.bvid)) {
            is SponsorBlockClient.RawResult.Response -> {
                val current = settings.current
                if (current.cacheEnabled && current.serverUrl == requestedServer && current.serverUrl == configuredServer) {
                    responseCache.put(prefix, raw.payload)
                }
                client.parsePayload(raw.payload, key.bvid, key.cid)
            }
            is SponsorBlockClient.RawResult.Failure ->
                SponsorBlockClient.Result.Failure(raw.retryable, raw.message)
        }
    }

    private fun ensureLoaded(key: VideoKey, bypassCache: Boolean = false) {
        if (!bypassCache && System.currentTimeMillis() < (retryAfter[key] ?: 0L)) return
        if ((!bypassCache && cachedSegments(key) != null) || !loading.add(key)) return
        executor.execute {
            try {
                val requestedServer = settings.current.serverUrl
                var attempt = 0
                var result: SponsorBlockClient.Result
                do {
                    attempt++
                    result = fetchSponsorSegments(key, bypassCache)
                    if (result is SponsorBlockClient.Result.Failure && result.retryable && attempt < MAX_ATTEMPTS) {
                        Thread.sleep(RETRY_DELAY_MS * attempt)
                    }
                } while (result is SponsorBlockClient.Result.Failure && result.retryable && attempt < MAX_ATTEMPTS)

                if (requestedServer != settings.current.serverUrl) return@execute
                when (result) {
                    is SponsorBlockClient.Result.Success -> {
                        retryAfter.remove(key)
                        storeSegments(key, result.segments)
                        Log.d("loaded ${result.segments.size} special segment(s) for ${key.bvid}+${key.cid}")
                        notifySegmentsFound(key, result.segments, settings.current)
                        notifyUiStateChanged()
                    }

                    is SponsorBlockClient.Result.Failure -> {
                        retryAfter[key] = System.currentTimeMillis() +
                            if (result.retryable) TRANSIENT_FAILURE_COOLDOWN_MS else PERMANENT_FAILURE_COOLDOWN_MS
                        Log.e("segment request failed for ${key.bvid}+${key.cid}: ${result.message}")
                        if (key == activeVideo.get() && settings.current.notifyFetchFailure) {
                            showToast("特殊片段获取失败，请稍后重试")
                        }
                    }
                }
            } catch (error: Throwable) {
                retryAfter[key] = System.currentTimeMillis() + TRANSIENT_FAILURE_COOLDOWN_MS
                Log.e("unexpected segment request error", error)
            } finally {
                loading.remove(key)
            }
        }
    }

    private fun reloadSegments(key: VideoKey) {
        segmentCache.remove(key)
        retryAfter.remove(key)
        restoreMutedPlayback("刷新片段数据")
        notifyUiStateChanged()
        ensureLoaded(key, bypassCache = true)
    }

    private fun seek(player: Any, positionMs: Int, segment: SponsorBlockClient.Segment): Boolean {
        val publicSeek = player.javaClass.methods.firstOrNull { method ->
            method.name == "seekTo" &&
                method.parameterTypes.contentEquals(arrayOf(Int::class.javaPrimitiveType!!))
        }
        val selectedMethod = when {
            publicSeek != null -> publicSeek
            seekMethod != null -> seekMethod
            else -> null
        }
        return runCatching {
            when {
                publicSeek != null -> publicSeek.invokeUnwrapped(player, positionMs)
                seekMethod?.parameterTypes?.contentEquals(arrayOf(Int::class.javaPrimitiveType!!)) == true ->
                    seekMethod!!.invokeUnwrapped(player, positionMs)
                seekMethod?.parameterTypes?.contentEquals(
                    arrayOf(Int::class.javaPrimitiveType!!, Boolean::class.javaPrimitiveType!!),
                ) == true -> seekMethod!!.invokeUnwrapped(player, positionMs, false)
                else -> error("no compatible seek method")
            }
        }.onFailure { error ->
            val signature = selectedMethod?.let { "${it.declaringClass.name}.${it.name}${it.parameterTypes.contentToString()}" }
                ?: "未找到方法"
            reportPlayerFailure(
                stage = "seek",
                error = error,
                detail = "$signature，目标=${positionMs}ms，分类=${segment.category}",
            )
        }.isSuccess
    }

    private fun showToast(message: String, duration: Int = Toast.LENGTH_SHORT) {
        val application = AndroidAppHelper.currentApplication() ?: return
        mainHandler.post { Toast.makeText(application, message, duration).show() }
    }

    private fun recordLocalSkip(savedDurationMs: Int) {
        if (savedDurationMs <= 0) return
        statsExecutor.execute {
            runCatching {
                localStatsStore.record(savedDurationMs.toLong())?.let(::sendLocalStatsSnapshot)
            }.onFailure { Log.e("保存跳过统计失败", it) }
        }
    }

    fun syncLocalStats() {
        statsExecutor.execute {
            runCatching {
                localStatsStore.currentSnapshot()?.let(::sendLocalStatsSnapshot)
            }.onFailure { Log.e("同步跳过统计失败", it) }
        }
    }

    private fun sendLocalStatsSnapshot(snapshot: LocalSkipStatsSnapshot) {
        val application = AndroidAppHelper.currentApplication() ?: return
        runCatching {
            val intent = Intent(SettingsContract.ACTION_RECORD_LOCAL_SKIP)
                .setComponent(ComponentName(
                    SettingsContract.MODULE_PACKAGE,
                    "${SettingsContract.MODULE_PACKAGE}.SkipStatsReceiver",
                ))
                .addFlags(Intent.FLAG_INCLUDE_STOPPED_PACKAGES or Intent.FLAG_RECEIVER_FOREGROUND)
                .putExtra(SettingsContract.EXTRA_STATS_PACKAGE, snapshot.packageName)
                .putExtra(SettingsContract.EXTRA_STATS_PROCESS, snapshot.processName)
                .putExtra(SettingsContract.EXTRA_STATS_GENERATION, snapshot.generation)
                .putExtra(SettingsContract.EXTRA_STATS_COUNT, snapshot.count)
                .putExtra(SettingsContract.EXTRA_STATS_SAVED_MS, snapshot.savedMs)
            application.sendBroadcast(
                intent,
            )
            Log.d(
                "local skip statistics snapshot sent: source=${snapshot.packageName}/" +
                    "${snapshot.processName}, count=${snapshot.count}, savedMs=${snapshot.savedMs}",
            )
        }.onFailure { Log.e("failed to sync local skip statistics", it) }
    }

    private fun notifySegmentsFound(
        key: VideoKey,
        segments: List<SponsorBlockClient.Segment>,
        preferences: SettingsSnapshot,
    ) {
        val selected = segments.activeBy(preferences)
        if (key == activeVideo.get() && preferences.enabled && selected.isNotEmpty()) {
            schedulePlayerDiagnostic(key)
        }
        if (
            key != activeVideo.get() ||
            !preferences.enabled ||
            !preferences.notifyFound ||
            selected.isEmpty() ||
            !notifiedVideos.add(key)
        ) return
        val labels = selected.map { it.category.categoryLabel() }.distinct().joinToString("、")
        showToast("检测到 ${selected.size} 个特殊片段：$labels")
    }

    private fun schedulePlayerDiagnostic(key: VideoKey) {
        if (!diagnosticWatchdogs.add(key)) return
        mainHandler.postDelayed({
            if (key != activeVideo.get()) return@postDelayed
            when {
                !playerHookReady -> reportPlayerFailure(
                    "Hook",
                    detail = "检测到片段 ${DIAGNOSTIC_DELAY_MS / 1000} 秒后播放器 Hook 仍未安装",
                )
                playerRef?.get() == null -> reportPlayerFailure(
                    "播放器实例",
                    detail = "Hook 已安装，但状态回调/构造回调未提供播放器实例",
                )
                lastPositionAt == 0L -> reportPlayerFailure(
                    "播放进度",
                    detail = "已绑定播放器，但 getCurrentPosition 尚未返回有效结果",
                )
            }
        }, DIAGNOSTIC_DELAY_MS)
    }

    private fun diagnosticText(error: Throwable?, message: String): String {
        val type = error?.javaClass?.simpleName?.takeIf(String::isNotBlank)
        val text = if (type == null) message else "$type: $message"
        return text.replace('\n', ' ').take(MAX_DIAGNOSTIC_TEXT_LENGTH)
    }

    private fun List<SponsorBlockClient.Segment>.activeBy(
        preferences: SettingsSnapshot,
    ): List<SponsorBlockClient.Segment> = filterActiveSegments(this, preferences)

    private companion object {
        const val CHECK_INTERVAL_MS = 750L
        const val SEEK_COOLDOWN_MS = 3_000L
        const val SEGMENT_START_WINDOW_MS = 2_000
        const val PERSISTENT_PLAYER_NOTICE_DURATION_MS = 100_000L
        const val MAX_ATTEMPTS = 3
        const val RETRY_DELAY_MS = 1_000L
        const val TRANSIENT_FAILURE_COOLDOWN_MS = 30_000L
        const val PERMANENT_FAILURE_COOLDOWN_MS = 5 * 60_000L
        const val DIAGNOSTIC_DELAY_MS = 8_000L
        const val MAX_DIAGNOSTIC_TEXT_LENGTH = 180
    }
}

internal fun filterActiveSegments(
    segments: List<SponsorBlockClient.Segment>,
    preferences: SettingsSnapshot,
): List<SponsorBlockClient.Segment> {
    val minimumMs = preferences.minDurationSeconds * 1000
    return segments.filter { segment ->
        val actionEnabled = when (segment.actionType) {
            SponsorBlockClient.ACTION_SKIP -> true
            SponsorBlockClient.ACTION_MUTE -> preferences.muteSegments
            SponsorBlockClient.ACTION_POI, SponsorBlockClient.ACTION_FULL -> true
            else -> false
        }
        val durationMs = segment.endMs - segment.startMs
        val durationAllowed = segment.actionType == SponsorBlockClient.ACTION_POI ||
            segment.actionType == SponsorBlockClient.ACTION_FULL ||
            durationMs >= minimumMs
        actionEnabled &&
            preferences.categoryMode(segment.category) != CategoryMode.DISABLED &&
            durationAllowed
    }
}

/** Mirrors upstream highlight selection: the latest still-future point wins for the given policy. */
internal fun selectUpcomingPoint(
    segments: List<SponsorBlockClient.Segment>,
    positionMs: Int,
    mode: CategoryMode,
    preferences: SettingsSnapshot,
): SponsorBlockClient.Segment? = segments
    .filter { segment ->
        segment.actionType == SponsorBlockClient.ACTION_POI &&
            preferences.categoryMode(segment.category) == mode &&
            segment.startMs > positionMs
    }
    .maxByOrNull { it.startMs }

internal fun shouldPresentManualSkipNotice(
    skipOnSeek: Boolean,
    positionMs: Int,
    segmentStartMs: Int,
    noticeAlreadyActive: Boolean,
    enteredContinuously: Boolean = false,
): Boolean = noticeAlreadyActive || skipOnSeek || enteredContinuously ||
    positionMs <= segmentStartMs + 2_000

internal fun shouldAutoSkipSegment(
    skipOnSeek: Boolean,
    positionMs: Int,
    segmentStartMs: Int,
    enteredContinuously: Boolean,
): Boolean = skipOnSeek || enteredContinuously || positionMs <= segmentStartMs + 2_000

internal fun segmentEnteredContinuously(
    previousPositionMs: Int?,
    currentPositionMs: Int,
    segmentStartMs: Int?,
    elapsedMs: Long?,
): Boolean {
    if (
        previousPositionMs == null ||
        segmentStartMs == null ||
        elapsedMs == null ||
        elapsedMs !in 1..MAX_CONTINUOUS_SAMPLE_GAP_MS ||
        previousPositionMs >= segmentStartMs ||
        currentPositionMs < segmentStartMs
    ) return false

    val advancedMs = currentPositionMs.toLong() - previousPositionMs
    val maximumContinuousAdvanceMs =
        elapsedMs * MAX_CONTINUOUS_PLAYBACK_RATE + CONTINUOUS_PLAYBACK_TOLERANCE_MS
    return advancedMs in 0..maximumContinuousAdvanceMs
}

// Current pink and white clients select at most 3x for long-press playback.
// Keep a small timing allowance without treating an arbitrary seek as continuous playback.
private const val MAX_CONTINUOUS_PLAYBACK_RATE = 3L
private const val CONTINUOUS_PLAYBACK_TOLERANCE_MS = 750L
private const val MAX_CONTINUOUS_SAMPLE_GAP_MS = 5_000L

internal fun SponsorBlockClient.Segment.playbackLabel(): String =
    if (isAi) "AI 标记的${category.categoryLabel()}" else category.categoryLabel()
