package com.retrsoft.bilisponsorskip

import de.robv.android.xposed.XC_MethodHook
import de.robv.android.xposed.XposedBridge
import de.robv.android.xposed.XposedHelpers
import java.lang.reflect.ParameterizedType

internal fun readBottomTabIdentity(
    tab: Any,
    reader: ReflectiveValueReader,
): BottomTabIdentity {
    fun field(name: String): Any? = runCatching { reader.field(tab, name) }.getOrNull()

    return BottomTabIdentity(
        tabId = field("a") as? String,
        uri = field("d") as? String,
        publishType = field("k") == true,
        label = field("b") as? String,
    )
}

internal class BottomMallTabHook(
    private val settings: SettingsRepository,
    private val classLoader: ClassLoader,
) {
    fun install() {
        val providers = RESOURCE_PROVIDERS + RESOLVED_TAB_PROVIDERS
        var hookCount = 0
        for (name in providers) {
            val type = XposedHelpers.findClassIfExists(name, classLoader) ?: continue
            val resolved = name in RESOLVED_TAB_PROVIDERS
            val target = if (resolved) "a" else "c"
            for (method in type.declaredMethods) {
                if (method.name != target || method.parameterCount != 0 ||
                    !List::class.java.isAssignableFrom(method.returnType)
                ) continue
                // 9.25 的新入口位于顶层混淆类，必须核实返回的底栏包装类型。
                if (name == PINK_925_PROVIDER) {
                    val valid = runCatching {
                        val result = method.genericReturnType as ParameterizedType
                        val wrapper = result.actualTypeArguments.single() as Class<*>
                        wrapper.name == "tv.danmaku.bili.ui.main2.basic.BaseMainFrameFragment\$o" &&
                            wrapper.getDeclaredField("c").type.name == "tv.danmaku.bili.ui.main2.resource.o"
                    }.getOrDefault(false)
                    if (!valid) continue
                }
                XposedBridge.hookMethod(method, object : XC_MethodHook() {
                    override fun afterHookedMethod(param: MethodHookParam) {
                        val current = settings.current
                        if (!current.enabled || (!current.hideBottomMallTab && !current.hideBottomPublishTab)) return
                        val tabs = param.result as? List<*> ?: return
                        val filtered = tabs.filterNot { entry ->
                            val tab = if (resolved) entry?.objectFieldOrNull("c") else entry
                            tab != null && shouldHideBottomTab(
                                tab.identity(), current.hideBottomMallTab, current.hideBottomPublishTab,
                            )
                        }
                        if (filtered.isEmpty() || filtered.size == tabs.size || !method.returnType.isInstance(filtered)) return
                        param.result = filtered
                        Log.d("bottom tabs filtered: provider=$name; mall=${current.hideBottomMallTab}; removed=${tabs.size - filtered.size}; remaining=${filtered.size}")
                    }
                })
                hookCount++
            }
        }
        if (hookCount == 0) error("bottom tab resource providers not found")
        Log.d("bottom mall tab data hooks installed: count=$hookCount")
    }

    private fun Any.identity() = readBottomTabIdentity(this, XposedBottomTabReader)

    private fun Any.objectFieldOrNull(name: String): Any? =
        runCatching { XposedHelpers.getObjectField(this, name) }.getOrNull()

    private object XposedBottomTabReader : ReflectiveValueReader {
        override fun call(target: Any, name: String): Any? = XposedHelpers.callMethod(target, name)

        override fun field(target: Any, name: String): Any? = when (name) {
            "k" -> XposedHelpers.getBooleanField(target, name)
            else -> XposedHelpers.getObjectField(target, name)
        }
    }

    private companion object {
        val RESOURCE_PROVIDERS = listOf(
            "tv.danmaku.bili.ui.main2.resource.a",
            "tv.danmaku.bili.ui.main2.resource.C",
            "tv.danmaku.bili.ui.main2.resource.k",
        )
        const val PINK_925_PROVIDER = "k2l1"
        val RESOLVED_TAB_PROVIDERS = listOf(
            "tv.danmaku.bili.ui.main2.Z",
            "tv.danmaku.bili.ui.main2.e0",
            PINK_925_PROVIDER,
        )
    }
}
