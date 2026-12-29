package com.retrsoft.bilisponsorskip

import de.robv.android.xposed.XC_MethodHook
import de.robv.android.xposed.XposedBridge
import de.robv.android.xposed.XposedHelpers
import java.lang.reflect.Method

internal fun selectHomeFeedParserMethods(methods: List<Method>): List<Method> = methods.filter { method ->
    method.name == "c" && method.parameterTypes.size == 1 &&
        method.parameterTypes[0].name == "com.alibaba.fastjson.JSONArray" &&
        List::class.java.isAssignableFrom(method.returnType)
}

internal fun readHomeFeedCardSignals(
    item: Any,
    reader: ReflectiveValueReader,
): HomeFeedCardSignals {
    fun call(target: Any, name: String): Any? = runCatching { reader.call(target, name) }.getOrNull()
    fun field(target: Any, name: String): Any? = runCatching { reader.field(target, name) }.getOrNull()

    val adInfo = call(item, "getAdInfo") ?: field(item, "adInfo")
    return HomeFeedCardSignals(
        ad = HomeFeedAdSignals(
            isAdCard = call(item, "isAdCard") == true,
            isAd = field(item, "isAd") == true || adInfo?.let { call(it, "isAd") } == true,
            isAdLoc = field(item, "isAdLoc") == true || adInfo?.let { call(it, "isAdLoc") } == true,
            cmMark = (field(item, "cmMark") as? Number)?.toInt()?.takeIf { it != 0 }
                ?: (adInfo?.let { call(it, "getCmMark") } as? Number)?.toInt()
                ?: 0,
            hasAdInfo = adInfo != null,
            adCallback = (field(item, "ad_cb") as? String)
                ?: (adInfo?.let { call(it, "getAdCb") } as? String),
        ),
        goTo = (call(item, "getGoto") as? String) ?: (field(item, "goTo") as? String),
        cardGoto = (call(item, "getCardGoto") as? String) ?: (field(item, "cardGoto") as? String),
        uri = (call(item, "getUri") as? String) ?: (field(item, "uri") as? String),
    )
}

// 粉版 9.18 和 9.25 的列表状态均为只读字段。给本次收集器构造新值，保留回调和刷新标志。
internal class FeedStateAdapter(type: Class<*>) {
    private val items = type.getDeclaredField("a").apply { isAccessible = true }
    private val flag = type.getDeclaredField("b").apply { isAccessible = true }
    private val first = type.getDeclaredField("c").apply { isAccessible = true }
    private val second = type.getDeclaredField("d").apply { isAccessible = true }
    private val constructor = type.getDeclaredConstructor(
        List::class.java, first.type, second.type, Boolean::class.javaPrimitiveType,
    ).apply {
        require(items.type == List::class.java && flag.type == Boolean::class.javaPrimitiveType)
        require(first.type.name == "kotlin.jvm.functions.Function1" && second.type == first.type)
        isAccessible = true
    }

    fun read(state: Any): List<*>? = items.get(state) as? List<*>

    fun replaceItems(state: Any, filtered: List<*>): Any =
        constructor.newInstance(filtered, first.get(state), second.get(state), flag.getBoolean(state))
}

internal class HomeFeedAdHook(
    private val settings: SettingsRepository,
    private val classLoader: ClassLoader,
) {
    fun install() {
        val parserInstalled = runCatching { installLegacyParserHook() }
            .onFailure { Log.e("failed to install home feed parser filter", it) }.isSuccess
        val adapterInstalled = runCatching { installAdapterSubmissionHook() }
            .onFailure { Log.e("failed to install home feed adapter filter", it) }.isSuccess
        if (!parserInstalled && !adapterInstalled) error("home feed filter entries not found")
    }

    private fun installLegacyParserHook() {
        val methods = PARSER_CLASSES.flatMap { className ->
            val parserClass = XposedHelpers.findClassIfExists(className, classLoader) ?: return@flatMap emptyList()
            selectHomeFeedParserMethods(parserClass.declaredMethods.asList())
        }
        if (methods.isEmpty()) error("Pegasus feed parser methods not found")
        methods.forEach { method ->
            XposedBridge.hookMethod(
                method,
                object : XC_MethodHook() {
                    override fun afterHookedMethod(param: MethodHookParam) {
                        val current = settings.current
                        if (!current.enabled || (!current.hideHomeFeedAds && !current.hideHomeFeedLiveCards)) return
                        val items = param.result as? List<*> ?: return
                        val filtered = filter(items, "parser", current) ?: return
                        if (method.returnType.isInstance(filtered)) param.result = filtered
                    }
                },
            )
            Log.d("home feed ad filter hook installed: ${method.declaringClass.name}.${method.name}")
        }
    }

    private fun installAdapterSubmissionHook() {
        val collectorClass = XposedHelpers.findClassIfExists(FEED_COLLECTOR_CLASS, classLoader)
            ?: error("Pegasus feed collector class not found")
        val method = collectorClass.declaredMethods.singleOrNull {
            it.name == "invoke" && it.parameterCount == 2 && !it.isBridge &&
                it.parameterTypes[0] != Any::class.java &&
                it.parameterTypes[1].name == "kotlin.coroutines.Continuation"
        } ?: error("首页收集器签名不匹配")
        val adapter = FeedStateAdapter(method.parameterTypes[0])
        XposedBridge.hookMethod(method, object : XC_MethodHook() {
            override fun beforeHookedMethod(param: MethodHookParam) {
                val current = settings.current
                if (!current.enabled || (!current.hideHomeFeedAds && !current.hideHomeFeedLiveCards)) return
                val state = param.args[0] ?: return
                runCatching {
                    val items = adapter.read(state) ?: return
                    val filtered = filter(items, "adapter", current) ?: return
                    param.args[0] = adapter.replaceItems(state, filtered)
                }.onFailure { Log.e("首页列表过滤失败，保留原始状态", it) }
            }
        })
        Log.d("home feed adapter filter hook installed: $FEED_COLLECTOR_CLASS.invoke")
    }

    private fun filter(items: List<*>, source: String, current: SettingsSnapshot): List<*>? {
        val outcome = filterHomeFeedResult(items, current.hideHomeFeedAds, current.hideHomeFeedLiveCards) { item ->
            if (item == null) HomeFeedCardSignals() else readHomeFeedCardSignals(item, XposedHomeFeedReader)
        }
        if (outcome.removedAds == 0 && outcome.removedLiveCards == 0) return null
        Log.d(
            "home feed cards filtered: source=$source; ads=${outcome.removedAds}; " +
                "live=${outcome.removedLiveCards}; remaining=${outcome.items.size}",
        )
        return outcome.items
    }

    private object XposedHomeFeedReader : ReflectiveValueReader {
        override fun call(target: Any, name: String): Any? = XposedHelpers.callMethod(target, name)

        override fun field(target: Any, name: String): Any? = when (name) {
            "isAd", "isAdLoc" -> XposedHelpers.getBooleanField(target, name)
            "cmMark" -> XposedHelpers.getIntField(target, name)
            else -> XposedHelpers.getObjectField(target, name)
        }
    }

    private companion object {
        val PARSER_CLASSES = listOf("com.bilibili.pegasus.api.i", "com.bilibili.pegasus.api.k")
        const val FEED_COLLECTOR_CLASS = "com.bilibili.pegasus.PegasusFragment\$initFeeds\$3\$1"
    }
}
