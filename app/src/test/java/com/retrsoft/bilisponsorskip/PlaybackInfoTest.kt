package com.retrsoft.bilisponsorskip

import org.junit.Assert.*
import org.junit.Test

class PlaybackInfoTest {
    @Test fun preloadDoesNotReplaceActiveVideoAndUnknownFieldsAreOmitted() {
        PlaybackInfo.remember("BV1test00001", " 旅行 ", "作者", 42)
        PlaybackInfo.remember("BV1test00002", "预加载", null, null)
        val body = PlaybackInfo.payload("BV1test00001", "1")
        assertEquals("旅行", body.getString("title"))
        assertEquals("作者", body.getString("author"))
        assertEquals("42", body.getString("mid"))
        assertEquals(2, PlaybackInfo.payload("BV1test00003", "1").length())
        assertFalse(PlaybackInfo.payload("BV1test00002", "2").has("author"))
    }
}
