package com.retrsoft.bilisponsorskip

internal data class BottomTabIdentity(
    val tabId: String? = null,
    val uri: String? = null,
    val publishType: Boolean = false,
    val label: String? = null,
)

// 粉版 9.25 的 o 为刷新提示，n 才是发布标志。不同宿主不能混读。
internal enum class ComposeTabLayout(val tabIdField: String, val publishField: String) {
    LEGACY("h", "o"),
    PINK_925("a", "n"),
}

internal fun readComposeBottomTabIdentity(
    state: Any,
    reader: ReflectiveValueReader,
    layout: ComposeTabLayout = ComposeTabLayout.LEGACY,
): BottomTabIdentity? = runCatching {
    val tabData = reader.field(state, "a") ?: return null
    BottomTabIdentity(
        tabId = reader.field(tabData, layout.tabIdField) as? String,
        uri = reader.field(tabData, "c") as? String,
        publishType = reader.field(state, layout.publishField) == true,
        label = if (layout == ComposeTabLayout.PINK_925) {
            runCatching { reader.field(tabData, "b") as? String }.getOrNull()
        } else null,
    )
}.getOrNull()

internal fun isMallBottomTab(tab: BottomTabIdentity): Boolean {
    // 9.25 的底栏资源用 203 标识会员购。只读底栏模型，不匹配页面中其他“会员购”文案。
    if (tab.tabId == MALL_TAB_NAME || tab.tabId == "203") return true
    if (tab.label?.trim() == "会员购" || tab.label?.trim() == "會員購") return true
    val path = tab.uri?.substringBefore('?')?.substringBefore('#')?.trimEnd('/') ?: return false
    return path in MALL_TAB_URIS
}

internal fun isPublishBottomTab(tab: BottomTabIdentity): Boolean =
    tab.tabId == PUBLISH_TAB_NAME ||
        tab.publishType ||
        tab.uri?.startsWith(PUBLISH_TAB_URI_PREFIX) == true

internal fun shouldHideBottomTab(
    tab: BottomTabIdentity,
    hideMall: Boolean,
    hidePublish: Boolean,
): Boolean = (hideMall && isMallBottomTab(tab)) || (hidePublish && isPublishBottomTab(tab))

internal fun <T> filterMallBottomTab(
    tabs: List<T>,
    identity: (T) -> BottomTabIdentity = { it as BottomTabIdentity },
): List<T> = tabs.filterNot { isMallBottomTab(identity(it)) }

internal fun <T> filterBottomTabs(
    tabs: List<T>,
    hideMall: Boolean,
    hidePublish: Boolean,
    identity: (T) -> BottomTabIdentity = { it as BottomTabIdentity },
): List<T> = tabs.filterNot { tab ->
    shouldHideBottomTab(identity(tab), hideMall, hidePublish)
}

internal const val MALL_TAB_NAME = "会员购Bottom"
internal val MALL_TAB_URIS = setOf(
    "bilibili://mall/home",
    "bilibili://mall/homepage",
    "bilibili://mall/home-main",
)
internal const val PUBLISH_TAB_NAME = "publish"
internal const val PUBLISH_TAB_URI_PREFIX = "bilibili://uper/center_plus"
