package com.retrsoft.bilisponsorskip

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class AiSponsorTest {
    private val key = SkipController.VideoKey("BV1pXUrzZETB", "44675957702")
    private val sample = """
        {"jobId":"0123456789abcdef0123456789abcdef","status":"transcribing",
        "videoId":"BV1pXUrzZETB","cid":"44675957702","durationMs":1838858,"processedMs":366840,
        "segments":[{"startMs":261850,"endMs":351960,"category":"sponsor"}]}
    """.trimIndent()

    @Test
    fun disabledUnlessConfiguredAndEnabled() {
        assertFalse(AiConfig().active)
        val cfg = AiConfig(false, "https://service.example", "a".repeat(32))
        assertFalse(cfg.active)
        assertTrue(cfg.copy(enabled = true).active)
        assertFalse(cfg.toString().contains(cfg.token))
        val invalid = listOf("http://a.example", "https://me@host", "https://host?a=b", "https://host#token", "file:///x")
        invalid.forEach { assertFalse(cfg.copy(enabled = true, url = it).active) }
    }

    @Test
    fun communityReplyDoesNotWearAiBadge() {
        val raw = sample.replace("transcribing", "ready").replace("366840", "1838858")
            .replaceFirst("{", "{\"source\":\"community\",")
        val segments = parseAiJob(raw, key).segments
        assertFalse(segments.single().isAi)
        assertEquals("赞助/恰饭", promotionBadge(segments)?.label)
        assertTrue(runCatching { parseAiJob(raw.replace("community", "unknown"), key) }.isFailure)
    }

    @Test
    fun acceptsOnlyMatchingValidatedIntervals() {
        val job = parseAiJob(sample, key)
        assertFalse(job.finished)
        assertEquals(261850, job.segments.single().startMs)
        assertEquals(351960, job.segments.single().endMs)
        assertTrue(job.segments.single().isAi)
        val final = parseAiJob(sample.replace("transcribing", "ready").replace("366840", "1838858"), key)
        assertTrue(final.finished)
        assertEquals(job.segments, final.segments)
    }

    @Test
    fun rejectsInvalidRangesAndStaleResults() {
        val changes = listOf(
            "44675957702" to "2",
            "BV1pXUrzZETB" to "BV1YjSTzEEnb",
            "261850" to "-5",
            "351960" to "1900000",
            "351960" to "10000",
            "351960" to "351960.2",
            "sponsor" to "intro",
            "transcribing" to "unknown",
            "transcribing" to "queued",
            "transcribing" to "ready",
            "transcribing" to "failed",
            "366840" to "100000",
        )
        changes.forEach { (from, to) ->
            assertTrue(runCatching { parseAiJob(sample.replace(from, to), key) }.isFailure)
        }
    }

    @Test
    fun communityHasPriorityButEmptyCommunityDoesNotBlockAi() {
        val ai = parseAiJob(sample, key).segments
        val official = SponsorBlockClient.Segment(250000, 269000, "community", "sponsor")
        assertEquals(ai, combineSegments(emptyList(), ai))
        assertEquals(listOf(official), combineSegments(listOf(official), ai))
        val before = official.copy(endMs = 261850)
        assertEquals(listOf(before) + ai, combineSegments(listOf(before), ai))
    }

    @Test
    fun fullLabelsAndHighlightsDoNotHideAnAiInterval() {
        val ai = parseAiJob(sample, key).segments.single()
        val full = SponsorBlockClient.Segment(0, 0, "full", "exclusive_access", actionType = "full")
        val point = SponsorBlockClient.Segment(300000, 300000, "point", "poi_highlight", actionType = "poi")
        val combined = combineSegments(listOf(full, point), listOf(ai))
        assertEquals(listOf(full, ai, point), combined)
        assertEquals("AI 标记 · 赞助/恰饭 +1", promotionBadge(combined)?.label)
        assertEquals("独家访问/抢先体验", promotionBadge(listOf(full))?.label)
        assertEquals(point, selectUpcomingPoint(combined, 100, CategoryMode.MANUAL_SKIP, SettingsSnapshot()))
    }

    @Test
    fun titleReflectsOnlyVisibleSponsorSources() {
        val ai = parseAiJob(sample, key).segments.single()
        val community = SponsorBlockClient.Segment(100, 2000, "community", "sponsor")
        val promo = community.copy(category = "selfpromo")
        assertEquals("AI 标记 · 赞助/恰饭", promotionBadge(listOf(ai))?.label)
        assertEquals("社区 + AI · 赞助/恰饭", promotionBadge(listOf(ai, community))?.label)
        assertEquals("社区 + AI · 赞助/恰饭", promotionBadge(listOf(community, ai))?.label)
        assertEquals("赞助/恰饭", promotionBadge(listOf(community))?.label)
        assertEquals("赞助/恰饭 +1", promotionBadge(listOf(promo, community))?.label)
        assertEquals("无偿/自我推广", promotionBadge(listOf(promo))?.label)
        assertEquals("AI 标记 · 赞助/恰饭 +1", promotionBadge(listOf(promo, ai))?.label)
        assertEquals(null, promotionBadge(emptyList()))
        assertEquals(null, promotionBadge(listOf(community.copy(category = "intro"))))
        val overlap = community.copy(endMs = ai.startMs + 1)
        assertEquals("赞助/恰饭", promotionBadge(combineSegments(listOf(overlap), listOf(ai)))?.label)
    }

    @Test
    fun skipMessagesUseTheIndividualSegmentsSource() {
        val ai = parseAiJob(sample, key).segments.single()
        assertEquals("AI 标记的赞助/恰饭", ai.playbackLabel())
        assertEquals("赞助/恰饭", ai.copy(isAi = false).playbackLabel())
    }

    @Test
    fun noAdvertisingIsAnExplicitFinishedResult() {
        val raw = """
            {"jobId":"432156789abcdef00123456789abcdef","videoId":"BV1YjSTzEEnb","cid":"44797657797",
             "durationMs":1505164,"processedMs":1505164,"status":"ready","segments":[],"error":null}
        """.trimIndent()
        val job = parseAiJob(raw, SkipController.VideoKey("BV1YjSTzEEnb", "44797657797"))
        assertTrue(job.finished)
        assertTrue(job.segments.isEmpty())
    }
}
