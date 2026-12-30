package com.retrsoft.bilisponsorskip

import java.io.IOException
import java.net.SocketTimeoutException
import org.junit.Assert.*
import org.junit.Test

class PlaybackStatusTest {
    private val key = SkipController.VideoKey("BV1aaaaaaaaa", "123")
    private fun job(status: String, processed: Int, source: String = "ai") = parseAiJob(
        """{"videoId":"BV1aaaaaaaaa","cid":"123","status":"$status",
         "jobId":"0123456789abcdef0123456789abcdef","processedMs":$processed,
         "durationMs":100000,"segments":[],"source":"$source"}""", key,
    )

    @Test fun queuedPartialFinalAndCommunityCanBeDistinguished() {
        assertTrue(job("queued", 0).summary().contains("等待"))
        assertTrue(job("transcribing", 12999).summary().contains("12%"))
        assertTrue(job("ready", 100000).summary().contains("未检出广告"))
        assertTrue(job("ready", 100000, "community").summary().contains("社区标记"))
    }

    @Test fun failuresNeverExposeCredentialsOrServerText() {
        assertTrue(failureLabel(HttpFailure(403)).contains("403"))
        assertTrue(failureLabel(SocketTimeoutException()).contains("超时"))
        assertTrue(failureLabel(TaskFailure("analysis_failed")).contains("模型分析失败"))
        assertFalse(failureLabel(IOException("private")).contains("private"))
        assertFalse(failureLabel(TaskFailure("private")).contains("private"))
    }
}
