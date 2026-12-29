package com.retrsoft.bilisponsorskip

import de.robv.android.xposed.XC_MethodHook
import de.robv.android.xposed.XposedBridge
import de.robv.android.xposed.XposedHelpers
import java.lang.reflect.ParameterizedType

internal fun isComposeBottomStateClass(
    type: Class<*>,
    layout: ComposeTabLayout = ComposeTabLayout.LEGACY,
): Boolean = runCatching {
    if (type.declaredConstructors.none { constructor ->
            constructor.parameterTypes.size >= 4 &&
                constructor.parameterTypes.take(4).all { List::class.java.isAssignableFrom(it) }
        }
    ) return false
    val field = type.getDeclaredField("a")
    if (!List::class.java.isAssignableFrom(field.type)) return false
    val tabState = (field.genericType as? ParameterizedType)?.actualTypeArguments?.singleOrNull() as? Class<*>
        ?: return false
    val tabData = tabState.getDeclaredField("a").type
    tabState.getDeclaredField(layout.publishField).type == Boolean::class.javaPrimitiveType &&
        tabState.getDeclaredField("o").type == Boolean::class.javaPrimitiveType &&
        tabData.getDeclaredField(layout.tabIdField).type == String::class.java &&
        tabData.getDeclaredField("c").type == String::class.java
}.getOrDefault(false)

internal fun <T> filterComposeBottomTabs(
    tabs: List<T>,
    settings: SettingsSnapshot,
    identity: (T) -> BottomTabIdentity?,
): List<T>? {
    if (!settings.enabled || (!settings.hideBottomMallTab && !settings.hideBottomPublishTab)) return null
    return tabs.filterNot { tab ->
        val tabIdentity = identity(tab) ?: return@filterNot false
        shouldHideBottomTab(
            tab = tabIdentity,
            hideMall = settings.hideBottomMallTab,
            hidePublish = settings.hideBottomPublishTab,
        )
    }
}

internal class ComposeBottomTabHook(
    private val settings: SettingsRepository,
    private val classLoader: ClassLoader,
) {
    fun install() {
        val stateClasses = COMPOSE_STATE_CLASSES.mapNotNull { (name, layout) ->
            val type = XposedHelpers.findClassIfExists(name, classLoader) ?: return@mapNotNull null
            if (isComposeBottomStateClass(type, layout)) type to layout else null
        }
        if (stateClasses.isEmpty()) error("compatible compose bottom tab state class not found")
        var hookCount = 0
        stateClasses.forEach { (stateClass, layout) ->
            val hooks = XposedBridge.hookAllConstructors(
                stateClass,
                object : XC_MethodHook() {
                    override fun beforeHookedMethod(param: MethodHookParam) {
                        val tabs = param.args.firstOrNull() as? List<*> ?: return
                        val filtered = runCatching {
                            filterComposeBottomTabs(tabs, settings.current) { state ->
                                state?.let { readComposeBottomTabIdentity(it, XposedComposeTabReader, layout) }
                            }
                        }.onFailure {
                            Log.e("failed to filter compose bottom tabs", it)
                        }.getOrNull() ?: return

                        val removed = tabs.size - filtered.size
                        if (removed > 0 && filtered.isNotEmpty()) {
                            param.args[0] = filtered
                            Log.d("compose bottom tabs filtered: removed=$removed; remaining=${filtered.size}")
                        }
                    }
                },
            )
            hookCount += hooks.size
        }
        if (hookCount == 0) error("compose bottom tab state constructors not found")
        Log.d("compose bottom tab data hooks installed: count=$hookCount; classes=${stateClasses.joinToString { it.first.name }}")
    }

    private object XposedComposeTabReader : ReflectiveValueReader {
        override fun call(target: Any, name: String): Any? = XposedHelpers.callMethod(target, name)

        override fun field(target: Any, name: String): Any? = when (name) {
            "n", "o" -> XposedHelpers.getBooleanField(target, name)
            else -> XposedHelpers.getObjectField(target, name)
        }
    }

    private companion object {
        val COMPOSE_STATE_CLASSES = mapOf(
            "Qo1.e" to ComposeTabLayout.LEGACY,
            "Yu1.e" to ComposeTabLayout.LEGACY,
            "zvr0" to ComposeTabLayout.PINK_925,
        )
    }
}
