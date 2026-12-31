package com.retrsoft.bilisponsorskip

import android.app.Activity
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import de.robv.android.xposed.XC_MethodHook
import de.robv.android.xposed.XposedBridge
import org.luckypray.dexkit.DexKitBridge
import org.luckypray.dexkit.result.MethodData
import java.lang.ref.WeakReference
import java.lang.reflect.Method
import java.lang.reflect.Modifier
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

internal class PlayerHook(
    private val classLoader: ClassLoader,
    private val controller: SkipController,
    private val scanner: DexKitScanner,
    private val cache: DexMethodCache,
) {
    private data class Resolution(
        val seekMethod: Method,
        val positionMethods: List<Method>,
        val durationMethods: List<Method>,
        val stateMethods: List<Method>,
    )

    private data class PollTarget(
        val player: WeakReference<Any>,
        val positionMethod: Method,
        val durationMethod: Method?,
    )

    private val mainHandler = Handler(Looper.getMainLooper())
    private val pollTarget = AtomicReference<PollTarget?>()
    private val pollScheduled = AtomicBoolean(false)
    @Volatile private var foreground = WeakReference<Activity>(null)
    @Volatile private var lastHostPosition = -1L
    private var pollingPlayer: Any? = null
    private var durationVideo: SkipController.VideoKey? = null
    private var durationReadAt = -1L
    private val firstPositionLogged = AtomicBoolean(false)
    private val lastBoundIdentity = AtomicInteger(0)

    fun install() {
        val startedAt = SystemClock.elapsedRealtime()
        // 命中缓存时只做反射还原，完全不触发 DexKit，避免每次启动都重新扫描整个 dex。
        val cached = readCachedResolution()
        if (cached != null) {
            Log.d(
                "player methods restored from dex cache in " +
                    "${SystemClock.elapsedRealtime() - startedAt} ms; dex scan skipped",
            )
            installResolution(cached)
            return
        }
        val resolution = resolveKnownPlayerMethods() ?: scanner.query { bridge ->
            resolvePlayerMethods(bridge)
        }.also {
            Log.d("player methods resolved by dex scan in ${SystemClock.elapsedRealtime() - startedAt} ms")
        }
        cacheResolution(resolution)
        installResolution(resolution)
    }

    private fun readCachedResolution(): Resolution? = runCatching {
        val seekMethod = requireCachedMethods(KEY_SEEK).single()
        require(!Modifier.isStatic(seekMethod.modifiers))
        val positionMethods = requireCachedMethods(KEY_POSITION)
        require(positionMethods.isNotEmpty())
        Resolution(
            seekMethod = seekMethod,
            positionMethods = positionMethods,
            durationMethods = requireCachedMethods(KEY_DURATION),
            stateMethods = requireCachedMethods(KEY_STATE),
        )
    }.onFailure {
        Log.d("player methods not reusable from dex cache (${it.javaClass.simpleName}); rescanning")
    }.getOrNull()

    /** 没有缓存记录时返回空列表；有记录但已无法还原时抛出，让调用方整体重新扫描。 */
    private fun requireCachedMethods(key: String): List<Method> {
        val signatures = cache.read(SECTION, key) ?: return emptyList()
        return signatures.resolveAll(classLoader) ?: error("cached $key methods no longer match the host")
    }

    private fun cacheResolution(resolution: Resolution) {
        runCatching {
            cache.write(SECTION, KEY_SEEK, listOf(DexMethodSignature.of(resolution.seekMethod)))
            cache.write(SECTION, KEY_POSITION, resolution.positionMethods.map(DexMethodSignature::of))
            cache.write(SECTION, KEY_DURATION, resolution.durationMethods.map(DexMethodSignature::of))
            cache.write(SECTION, KEY_STATE, resolution.stateMethods.map(DexMethodSignature::of))
        }.onFailure { Log.e("failed to cache player methods", it) }
    }

    private fun installResolution(resolution: Resolution) {
        val seekMethod = resolution.seekMethod
        val positionMethods = resolution.positionMethods
        val durationMethods = resolution.durationMethods
        val stateMethods = resolution.stateMethods
        val playerClass = seekMethod.declaringClass
        HookHealthRuntime.report(
            HookHealthItem.PLAYER_RESOLVE,
            true,
            "播放器=${playerClass.name}; 进度=${positionMethods.size}; 时长=${durationMethods.size}; 状态=${stateMethods.size}",
        )
        HookHealthRuntime.report(
            HookHealthItem.SEEK_CONTROL,
            true,
            "${playerClass.name}.${seekMethod.name}${seekMethod.parameterTypes.contentToString()}",
        )
        val volumeSupported = PlayerVolumeBinding.supports(playerClass)
        HookHealthRuntime.report(
            HookHealthItem.MUTE_CONTROL,
            volumeSupported,
            if (volumeSupported) "播放器公开 setVolume 音量接口" else "播放器未公开 setVolume(float, float) 或 setVolume(float)",
        )

        positionMethods.forEach { positionMethod ->
            XposedBridge.hookMethod(positionMethod, object : XC_MethodHook() {
                override fun afterHookedMethod(param: MethodHookParam) {
                    // 反射补查也会经过同一个 Hook，不能再次绑定并重复分发。
                    if (Looper.myLooper() === Looper.getMainLooper() && pollingPlayer === param.thisObject) return
                    val position = (param.result as? Number)?.toInt() ?: return
                    if (position >= 0) lastHostPosition = SystemClock.uptimeMillis()
                    bindAndPoll(param.thisObject, seekMethod, positionMethod, durationMethods.firstOrNull())
                    if (firstPositionLogged.compareAndSet(false, true)) {
                        Log.d("first player position received: $position ms")
                    }
                    controller.onPosition(position)
                }
            })
        }

        stateMethods.forEach { stateMethod ->
            XposedBridge.hookMethod(stateMethod, object : XC_MethodHook() {
                override fun afterHookedMethod(param: MethodHookParam) {
                    bindAndPoll(
                        param.thisObject,
                        seekMethod,
                        positionMethods.first(),
                        durationMethods.firstOrNull(),
                    )
                }
            })
        }

        var constructorHooked = false
        if (!playerClass.isInterface && !Modifier.isAbstract(playerClass.modifiers)) {
            XposedBridge.hookAllConstructors(playerClass, object : XC_MethodHook() {
                override fun afterHookedMethod(param: MethodHookParam) {
                    bindAndPoll(
                        param.thisObject,
                        seekMethod,
                        positionMethods.first(),
                        durationMethods.firstOrNull(),
                    )
                }
            })
            constructorHooked = true
        }
        HookHealthRuntime.report(
            HookHealthItem.PLAYER_PROGRESS_HOOK,
            true,
            "Hook ${positionMethods.size} 个进度方法；状态方法 ${stateMethods.size} 个；构造绑定=$constructorHooked",
        )
        Log.d(
            "player resolved: ${playerClass.name}; seek=${seekMethod.name}${seekMethod.parameterTypes.contentToString()}; " +
                "position=${positionMethods.joinToString { "${it.declaringClass.simpleName}.${it.name}" }}; " +
                "duration=${durationMethods.joinToString { "${it.declaringClass.simpleName}.${it.name}" }.ifEmpty { "none" }}; " +
                "state=${stateMethods.joinToString { it.name }.ifEmpty { "none" }}",
        )
        controller.onPlayerHookInstalled(
            "${playerClass.name}; seek=${seekMethod.name}; state=" +
                stateMethods.joinToString { it.name }.ifEmpty { "none" },
        )
    }

    private fun resolveKnownPlayerMethods(): Resolution? {
        val playerName = if (cache.pink925) "iw32" else KNOWN_940_PLAYER_CLASS
        val stateName = if (cache.pink925) "t" else KNOWN_940_STATE_METHOD
        val playerClass = runCatching {
            Class.forName(playerName, false, classLoader)
        }.getOrNull() ?: return null
        val seekMethod = declaredMethodsInHierarchy(playerClass).firstOrNull { method ->
            method.name == "seekTo" &&
                method.returnType == Void.TYPE &&
                !Modifier.isStatic(method.modifiers) &&
                method.parameterTypes.contentEquals(
                    arrayOf(Int::class.javaPrimitiveType!!, Boolean::class.javaPrimitiveType!!),
                )
        } ?: return null
        val positionMethods = findPositionMethods(playerClass)
        if (positionMethods.isEmpty()) return null
        val stateMethods = declaredMethodsInHierarchy(playerClass).filter { method ->
            method.name == stateName &&
                method.returnType == Void.TYPE &&
                !Modifier.isStatic(method.modifiers) &&
                method.parameterTypes.contentEquals(arrayOf(Int::class.javaPrimitiveType!!))
        }
        val durationMethods = findDurationMethods(playerClass)
        if (cache.pink925 && (stateMethods.size != 1 || durationMethods.isEmpty())) return null
        Log.d("using known player resolution without DexKit: ${playerClass.name}")
        return Resolution(
            seekMethod,
            positionMethods,
            durationMethods,
            stateMethods,
        )
    }

    private fun resolvePlayerMethods(bridge: DexKitBridge): Resolution {
        val logMethods = bridge.findMethod {
            matcher {
                returnType = "void"
                usingStrings("[player]seek to")
            }
        }

        val candidates = LinkedHashMap<String, MethodData>()
        logMethods.filter(::isCompatibleSeek).forEach { logMethod ->
            // Newer Bilibili versions put the log in an internal doSeek(int, boolean)
            // method. BiliRoaming follows its same-class invokes to the public
            // player-core seekTo(int); preserve the log method as the final fallback.
            logMethod.invokes
                .filter { it.className == logMethod.className && isCompatibleSeek(it) }
                .forEach { candidates[it.descriptor] = it }
            candidates[logMethod.descriptor] = logMethod
        }

        val diagnostics = mutableListOf<String>()
        val resolutions = candidates.values.mapNotNull { data ->
            val method = runCatching { data.getMethodInstance(classLoader) }
                .onFailure { diagnostics += "${data.descriptor}: ${it.javaClass.simpleName}" }
                .getOrNull() ?: return@mapNotNull null
            if (Modifier.isStatic(method.modifiers)) return@mapNotNull null
            val positions = findPositionMethods(method.declaringClass)
            if (positions.isEmpty()) {
                diagnostics += "${data.descriptor}: no concrete getCurrentPosition()"
                null
            } else {
                Resolution(
                    method,
                    positions,
                    findDurationMethods(method.declaringClass),
                    findStateMethods(bridge, method.declaringClass),
                )
            }
        }

        return resolutions.minWithOrNull(
            compareBy<Resolution> { it.seekMethod.parameterCount }
                .thenByDescending { Modifier.isPublic(it.seekMethod.modifiers) },
        ) ?: error(
            "player methods not found; log=${logMethods.joinToString { it.descriptor }}; " +
                "checked=${diagnostics.joinToString()}",
        )
    }

    private fun isCompatibleSeek(method: MethodData): Boolean =
        method.returnTypeName == "void" &&
            (method.paramTypeNames == listOf("int") || method.paramTypeNames == listOf("int", "boolean"))

    private fun findPositionMethods(playerClass: Class<*>): List<Method> {
        return findTimeMethods(playerClass, "getCurrentPosition")
    }

    private fun findDurationMethods(playerClass: Class<*>): List<Method> =
        findTimeMethods(playerClass, "getDuration")

    private fun findTimeMethods(playerClass: Class<*>, name: String): List<Method> {
        return declaredMethodsInHierarchy(playerClass).filter { method ->
            method.name == name &&
                method.parameterCount == 0 &&
                !Modifier.isAbstract(method.modifiers) &&
                (method.returnType == Int::class.javaPrimitiveType ||
                    method.returnType == Long::class.javaPrimitiveType)
        }
    }

    private fun declaredMethodsInHierarchy(playerClass: Class<*>): List<Method> {
        val result = LinkedHashSet<Method>()
        var current: Class<*>? = playerClass
        while (current != null && current != Any::class.java) {
            result += current.declaredMethods
            current = current.superclass
        }
        return result.toList()
    }

    private fun findStateMethods(bridge: DexKitBridge, playerClass: Class<*>): List<Method> =
        bridge.findMethod {
            matcher {
                declaredClass = playerClass.name
                returnType = "void"
                paramTypes = listOf("int")
                usingStrings("state change, target state")
            }
        }.mapNotNull { data ->
            runCatching { data.getMethodInstance(classLoader) }.getOrNull()
        }

    private fun bindAndPoll(
        player: Any,
        seekMethod: Method,
        positionMethod: Method,
        durationMethod: Method?,
    ) {
        val current = pollTarget.get()
        if (current?.player?.get() === player && current.positionMethod == positionMethod &&
            current.durationMethod == durationMethod
        ) return
        controller.bindPlayer(player, seekMethod, positionMethod)
        pollTarget.set(PollTarget(WeakReference(player), positionMethod, durationMethod))
        val identity = System.identityHashCode(player)
        if (lastBoundIdentity.getAndSet(identity) != identity) {
            Log.d(
                "player instance bound: ${player.javaClass.name}@$identity via " +
                    "${positionMethod.declaringClass.name}.${positionMethod.name}",
            )
        }
        if (foreground.get() != null && controller.canPollPlayer() && pollScheduled.compareAndSet(false, true)) {
            mainHandler.post(pollRunnable)
        }
    }

    fun onActivityResumed(activity: Activity) {
        if (cache.pink925 && !DiagnosticOverlay.supports(activity.javaClass.name)) {
            foreground.clear()
        } else {
            foreground = WeakReference(activity)
        }
        refreshPolling()
    }

    fun onActivityPaused(activity: Activity) {
        if (foreground.get() !== activity) return
        foreground.clear()
        refreshPolling()
    }

    fun refreshPolling() {
        if (foreground.get() == null || !controller.canPollPlayer() || pollTarget.get()?.player?.get() == null) {
            mainHandler.removeCallbacks(pollRunnable)
            pollScheduled.set(false)
            durationVideo = null
        } else if (pollScheduled.compareAndSet(false, true)) {
            mainHandler.post(pollRunnable)
        }
    }

    private val pollRunnable = object : Runnable {
        override fun run() {
            pollScheduled.set(false)
            val target = pollTarget.get() ?: return
            val player = target.player.get() ?: return
            val activity = foreground.get() ?: return
            val video = controller.currentVideo() ?: return
            if (!controller.canPollPlayer() || activity.isFinishing || activity.isDestroyed) return
            val now = SystemClock.uptimeMillis()
            pollingPlayer = player
            try {
                if (durationVideo != video || now - durationReadAt >= 10_000L) {
                    val duration = (target.durationMethod?.invokeUnwrapped(player) as? Number)?.toInt()
                    if (duration != null && duration > 0) {
                        durationVideo = video
                        durationReadAt = now
                        controller.updateDuration(duration)
                    }
                }
                // 宿主主动上报进度时无需重复读取。暂停或离开页面只停止补查。
                if (lastHostPosition < 0L || now - lastHostPosition >= 1000L) {
                    val position = (target.positionMethod.invokeUnwrapped(player) as? Number)?.toInt()
                    if (position != null && pollTarget.get() === target && controller.currentVideo() == video) {
                        controller.onPosition(position)
                    }
                }
            } catch (error: Throwable) {
                pollTarget.compareAndSet(target, null)
                controller.reportPlayerFailure(
                    stage = "播放进度",
                    error = error,
                    detail = "${target.positionMethod.declaringClass.name}.${target.positionMethod.name}()",
                )
                return
            } finally {
                pollingPlayer = null
            }
            if (foreground.get() === activity && controller.canPollPlayer() && pollScheduled.compareAndSet(false, true)) {
                mainHandler.postDelayed(this, POLL_INTERVAL_MS)
            }
        }
    }

    private companion object {
        const val POLL_INTERVAL_MS = 500L
        const val KNOWN_940_PLAYER_CLASS = "Nk1.S"
        const val KNOWN_940_STATE_METHOD = "q"

        const val SECTION = "player"
        const val KEY_SEEK = "seek"
        const val KEY_POSITION = "position"
        const val KEY_DURATION = "duration"
        const val KEY_STATE = "state"
    }
}
