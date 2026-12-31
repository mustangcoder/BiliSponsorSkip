package com.retrsoft.bilisponsorskip

import android.app.Activity
import android.os.Handler
import android.os.Looper
import android.view.View
import android.view.ViewGroup
import android.view.ViewTreeObserver
import android.widget.TextView
import java.lang.ref.WeakReference
import java.util.WeakHashMap

internal class DetailAdBannerUiController(
    private val controller: SkipController,
) {
    private data class HiddenState(val originalVisibility: Int)

    private data class ScanResult(
        val hasAdLabel: Boolean,
        val hasDetailAction: Boolean,
        val candidate: ViewGroup?,
    )

    private val mainHandler = Handler(Looper.getMainLooper())
    private val hiddenViews = WeakHashMap<ViewGroup, HiddenState>()
    private var resumedActivity: WeakReference<Activity>? = null
    private var observedDecor: WeakReference<View>? = null
    private var globalLayoutListener: ViewTreeObserver.OnGlobalLayoutListener? = null
    private var renderScheduled = false
    private var cachedSlot = WeakReference<ViewGroup>(null)
    private var slotId = 0
    private var frameId = 0
    private var buttonId = 0
    private val refreshBanner = Runnable {
        renderScheduled = false
        runCatching(::render).onFailure { Log.e("failed to update detail ad banner", it) }
    }

    fun start() {
        controller.addUiStateListener(::requestRender)
        Log.d("detail ad banner controller started")
    }

    fun onActivityResumed(activity: Activity) {
        if (resumedActivity?.get() === activity) return
        if (activity.javaClass.name !in TARGET_ACTIVITY_CLASSES) {
            resumedActivity = null
            stopObservingLayout()
            return
        }
        resumedActivity = WeakReference(activity)
        observeLayout(activity)
        requestRender()
    }

    fun onActivityPaused(activity: Activity) {
        if (resumedActivity?.get() !== activity) return
        resumedActivity = null
        stopObservingLayout()
    }

    fun onActivityDestroyed(activity: Activity) {
        if (resumedActivity?.get() !== activity) return
        resumedActivity = null
        stopObservingLayout()
        restoreAll()
    }

    private fun requestRender() {
        if (renderScheduled || resumedActivity?.get() == null) return
        renderScheduled = true
        mainHandler.postDelayed(refreshBanner, RENDER_DELAY_MS)
    }

    private fun render() {
        val activity = resumedActivity?.get() ?: return
        val enabled = controller.hideDetailBanner()
        if (!enabled) {
            restoreAll()
            return
        }
        if (activity.javaClass.name !in TARGET_ACTIVITY_CLASSES) return
        val decor = activity.window?.decorView as? ViewGroup ?: return
        val banner = findBannerContainer(decor, activity) ?: return
        when (detailAdBannerAction(
            enabled = true,
            matches = true,
            currentlyHidden = banner.visibility == View.GONE,
        )) {
            DetailAdBannerAction.HIDE -> {
                hiddenViews.putIfAbsent(banner, HiddenState(banner.visibility))
                banner.visibility = View.GONE
                Log.d("detail ad banner hidden: ${banner.javaClass.name}")
            }
            DetailAdBannerAction.NONE,
            DetailAdBannerAction.RESTORE,
            -> Unit
        }
    }

    private fun findBannerContainer(decor: ViewGroup, activity: Activity): ViewGroup? {
        // 先限定在播放器下方，避免把推荐列表、简介或评论中的按钮当作横幅。
        val slot = cachedSlot.get()?.takeIf { it.isAttachedToWindow && it.rootView === decor }
            ?: if (slotId != 0) (decor.findViewById<View>(slotId) as? ViewGroup)?.also {
                cachedSlot = WeakReference(it)
            } else null
        // 9.25 的广告位存在固定 ID。未装载时等待下一次布局，不递归扫描评论和推荐区。
        if (slotId != 0 && slot == null) return null
        val root = slot ?: decor
        val knownFrame = if (frameId == 0) null else root.findViewById<View>(frameId) as? ViewGroup
        if (knownFrame != null) {
            val hasAdButton = buttonId != 0 && knownFrame.findViewById<View>(buttonId) != null
            if (isKnownDetailAdFrame(
                    resourceName(knownFrame),
                    hasDetailAction = !hasAdButton && scan(knownFrame).hasDetailAction,
                    hasAdButton = hasAdButton,
                )
            ) {
                val path = generateSequence(knownFrame as View?) { it.parent as? View }.toList().asReversed()
                val targetResource = detailAdBannerContainerResource(path.map(::resourceName))
                if (targetResource != null) {
                    return path.lastOrNull { resourceName(it) == targetResource } as? ViewGroup
                }
            }
        }
        // 宿主复用同一容器展示非广告内容时，撤销本模块之前的隐藏。
        val commonAncestor = scan(root).candidate
        if (commonAncestor == null) {
            if (slot != null && slot.childCount > 0) {
                hiddenViews.remove(slot)?.let { slot.visibility = it.originalVisibility }
            }
            return null
        }
        return slot ?: collapsibleContainer(commonAncestor, decor, activity.dp(MAX_BANNER_HEIGHT_DP))
    }

    private fun scan(view: View): ScanResult {
        val text = (view as? TextView)?.text?.toString()?.trim().orEmpty()
        val description = view.contentDescription?.toString()?.trim().orEmpty()
        var hasAdLabel = text == "广告" || description == "广告"
        var hasDetailAction = text.contains("查看详情") || description.contains("查看详情")
        var candidate: ViewGroup? = null
        if (view is ViewGroup) {
            for (index in 0 until view.childCount) {
                val child = scan(view.getChildAt(index))
                hasAdLabel = hasAdLabel || child.hasAdLabel
                hasDetailAction = hasDetailAction || child.hasDetailAction
                if (candidate == null) candidate = child.candidate
            }
            if (candidate == null && hasAdLabel && hasDetailAction) {
                candidate = view
            }
        }
        return ScanResult(hasAdLabel, hasDetailAction, candidate)
    }

    private fun resourceName(view: View): String {
        if (view.id == View.NO_ID) return ""
        return runCatching { view.resources.getResourceEntryName(view.id) }.getOrDefault("")
    }

    private fun collapsibleContainer(
        commonAncestor: ViewGroup,
        decor: ViewGroup,
        maxHeight: Int,
    ): ViewGroup {
        var result = commonAncestor
        var parent = result.parent as? ViewGroup
        while (parent != null && parent !== decor) {
            val fullWidth = parent.width >= decor.width * MIN_WIDTH_RATIO
            val compactHeight = parent.height in 1..maxHeight
            if (!fullWidth || !compactHeight) break
            result = parent
            parent = parent.parent as? ViewGroup
        }
        return result
    }

    private fun restoreAll() {
        hiddenViews.entries.toList().forEach { (view, state) ->
            view.visibility = state.originalVisibility
        }
        hiddenViews.clear()
    }

    private fun observeLayout(activity: Activity) {
        val decor = activity.window?.decorView ?: return
        if (observedDecor?.get() === decor) return
        stopObservingLayout()
        slotId = activity.resources.getIdentifier(UNDER_PLAYER_CONTAINER_RESOURCE, "id", activity.packageName)
        frameId = activity.resources.getIdentifier(AD_FRAME_RESOURCE, "id", activity.packageName)
        buttonId = activity.resources.getIdentifier(AD_BUTTON_RESOURCE, "id", activity.packageName)
        val listener = ViewTreeObserver.OnGlobalLayoutListener(::requestRender)
        decor.viewTreeObserver.addOnGlobalLayoutListener(listener)
        observedDecor = WeakReference(decor)
        globalLayoutListener = listener
    }

    private fun stopObservingLayout() {
        mainHandler.removeCallbacks(refreshBanner)
        renderScheduled = false
        cachedSlot.clear()
        val decor = observedDecor?.get()
        val listener = globalLayoutListener
        if (decor != null && listener != null && decor.viewTreeObserver.isAlive) {
            decor.viewTreeObserver.removeOnGlobalLayoutListener(listener)
        }
        observedDecor = null
        globalLayoutListener = null
    }

    private fun Activity.dp(value: Int): Int = (value * resources.displayMetrics.density + 0.5f).toInt()

    private companion object {
        const val RENDER_DELAY_MS = 500L
        const val MAX_BANNER_HEIGHT_DP = 180
        const val MIN_WIDTH_RATIO = 0.8f
        val TARGET_ACTIVITY_CLASSES = setOf(
            "com.bilibili.ship.theseus.detail.UnitedBizDetailsActivity",
            "com.bilibili.video.videodetail.VideoDetailsActivity",
        )
    }
}
