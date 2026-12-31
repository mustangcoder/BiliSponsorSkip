package com.retrsoft.bilisponsorskip

import org.junit.Assert.*
import org.junit.Test

class PhoneStabilityTest {
    private val reader = object : ReflectiveValueReader {
        override fun call(target: Any, name: String) = null
        override fun field(target: Any, name: String) = (target as Map<*, *>)[name]
    }

    @Test fun pinkMallVariantsAreHiddenInBothLayouts() {
        for ((id, uri) in listOf(
            "203" to null,
            "mall" to "bilibili://mall/home-main",
            "mall" to "bilibili://mall/home?from=bottom",
            "mall" to "bilibili://mall/homepage/?tab=1#entry",
            "mall" to "bilibili://mall/home/",
        )) {
            val classic = readBottomTabIdentity(mapOf("a" to id, "d" to uri), reader)
            val compose = readComposeBottomTabIdentity(
                mapOf("a" to mapOf("a" to id, "c" to uri)), reader, ComposeTabLayout.PINK_925,
            )!!
            for (tab in listOf(classic, compose)) {
                assertTrue("$id $uri", shouldHideBottomTab(tab, hideMall = true, hidePublish = false))
                assertFalse(shouldHideBottomTab(tab, hideMall = false, hidePublish = true))
            }
        }
    }

    @Test fun dynamicMallTabWithReplacedUriUsesExactLabel() {
        val classic = readBottomTabIdentity(mapOf("a" to "experiment", "b" to "会员购", "d" to "other"), reader)
        val compose = readComposeBottomTabIdentity(
            mapOf("a" to mapOf("a" to "experiment", "b" to "会员购", "c" to "other")),
            reader, ComposeTabLayout.PINK_925,
        )!!
        assertTrue(isMallBottomTab(classic))
        assertTrue(isMallBottomTab(compose))
        assertFalse(shouldHideBottomTab(compose, hideMall = false, hidePublish = true))
        assertFalse(isMallBottomTab(BottomTabIdentity(label = "会员购订单")))
    }

    @Test fun unrelatedRoutesArePreserved() {
        for (uri in listOf("bilibili://mall/home-extra", "bilibili://mall/detail?from=home",
            "bilibili://mall/home/product", "bilibili://main/home?url=bilibili://mall/home")) {
            assertFalse(isMallBottomTab(BottomTabIdentity(tabId = "home", uri = uri)))
        }
    }
}
