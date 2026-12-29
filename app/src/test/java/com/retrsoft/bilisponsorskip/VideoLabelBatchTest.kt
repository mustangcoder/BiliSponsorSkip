package com.retrsoft.bilisponsorskip

import java.io.File
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class VideoLabelBatchTest {
    @get:Rule
    val temp = TemporaryFolder()

    @Test
    fun batchUsesOneTimestampAndRejectsStaleServerResults() {
        val file = File(temp.root, "labels.json")
        var now = 1000L
        val cache = VideoLabelCache(file, "https://a", "1", clock = { now++ }, ttlMs = 1000)
        val labels = (1..100).associate { "BV$it" to if (it == 1) "sponsor" else null }
        val start = now
        cache.putAll(labels, "https://a", "1")
        assertEquals(start + 1, now)
        val reopened = VideoLabelCache(file, "https://a", "1", clock = { now })
        assertEquals(100, reopened.entryCount())
        assertEquals(CachedVideoLabel(null), reopened.get("BV2"))
        assertEquals("sponsor", reopened.get("BV1")?.category)
        cache.rebind("https://b", "2")
        cache.putAll(labels, "https://a", "1")
        assertEquals(0, cache.entryCount())
    }

    @Test
    fun parsesBatchAndUsesUpstreamWholeVideoCategoryPriority() {
        val labels = SponsorBlockClient().parseVideoLabelsBatch(
            """
            [
              {"videoID":"BV1aaaaaaaaa","segments":[{"category":"aigc_voiceover"},{"category":"exclusive_access"}]},
              {"videoID":"BV1bbbbbbbbb","segments":[{"category":"aigc_script"},{"category":"aigc_video"}]},
              {"videoID":"BV1ccccccccc","segments":[]}
            ]
            """.trimIndent(),
        )
        assertEquals("exclusive_access", labels["BV1aaaaaaaaa"])
        assertEquals("aigc_script", labels["BV1bbbbbbbbb"])
        assertEquals(3, labels.size) // third item is present and maps to the explicit null value
        assertTrue(labels.containsKey("BV1ccccccccc"))
        assertNull(labels["BV1ccccccccc"])
    }

    @Test
    fun prefersOrdinaryFullVideoLabelsOverAigcGroup() {
        assertEquals("exclusive_access", pickPreferredFullVideoCategory(listOf("aigc_video", "exclusive_access")))
        assertEquals("aigc_overall", pickPreferredFullVideoCategory(listOf("", "aigc_overall")))
        assertNull(pickPreferredFullVideoCategory(listOf("", "  ")))
    }

    @Test
    fun parsesPegasusAidUriAndDirectBvidUri() {
        val fromAid = parseThumbnailVideoUri("bilibili://video/117456702087067?cid=42824632769&player_height=1080")
        assertNotNull(fromAid)
        assertEquals(BvId.fromAid(117456702087067L), fromAid!!.bvid)
        assertEquals("42824632769", fromAid.cid)
        assertEquals("BV1iaUoztEWS", parseThumbnailVideoUri("bilibili://video/BV1iaUoztEWS?cid=1")?.bvid)
        assertNull(parseThumbnailVideoUri("bilibili://bangumi/play/123"))
        assertNull(parseThumbnailVideoUri(null))
    }

    @Test
    fun cachePersistsPositiveAndNegativeLabelsAndExpiresByTtl() {
        val file = File(temp.root, "video-label-cache.json")
        var now = 1000L
        val cache = VideoLabelCache(file, "https://a", "epoch", clock = { now }, ttlMs = 100)
        cache.putAll(mapOf("BV1aaaaaaaaa" to "exclusive_access", "BV1bbbbbbbbb" to null), "https://a", "epoch")
        assertEquals(CachedVideoLabel("exclusive_access"), cache.get("BV1aaaaaaaaa"))
        assertEquals(CachedVideoLabel(null), cache.get("BV1bbbbbbbbb"))
        assertNull(cache.get("BV1ccccccccc"))

        val reopened = VideoLabelCache(file, "https://a", "epoch", clock = { now }, ttlMs = 100)
        assertEquals("exclusive_access", reopened.get("BV1aaaaaaaaa")?.category)
        assertTrue(reopened.get("BV1bbbbbbbbb") != null)
        now += 101
        assertNull(reopened.get("BV1aaaaaaaaa"))
        assertNull(reopened.get("BV1bbbbbbbbb"))
    }

    @Test
    fun cacheIsScopedByServerEpochAndHonorsCapacity() {
        val file = File(temp.root, "video-label-cache.json")
        val cache = VideoLabelCache(file, "https://a", "1", clock = { 1000L }, maxEntries = 2)
        cache.putAll(mapOf("BV1aaaaaaaaa" to "sponsor", "BV1bbbbbbbbb" to "selfpromo"), "https://a", "1")
        cache.putAll(mapOf("BV1ccccccccc" to "exclusive_access"), "https://a", "1")
        assertEquals(2, cache.entryCount())
        assertNull(cache.get("BV1aaaaaaaaa"))
        cache.rebind("https://b", "1")
        assertEquals(0, cache.entryCount())

        val reopened = VideoLabelCache(file, "https://b", "2", clock = { 1000L })
        assertEquals(0, reopened.entryCount())
    }

    @Test
    fun thumbnailSettingDefaultsOnAndIsPushedInSettingsBundle() {
        val snapshot = SettingsSnapshot()
        assertTrue(snapshot.thumbnailLabels)
        assertTrue(SettingsContract.KEY_THUMBNAIL_LABELS in SettingsContract.BOOLEAN_SETTING_KEYS)
        assertFalse(snapshot.copy(thumbnailLabels = false).thumbnailLabels)
    }
}
