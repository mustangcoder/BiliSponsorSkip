package com.retrsoft.bilisponsorskip

import android.app.ApplicationExitInfo
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35], manifest = Config.NONE)
class ExitDiagnosticsTest {
    @Test fun distinguishesDeathsAndKeepsDetailsLocal() {
        assertEquals("Java 崩溃", ExitDiagnostics.reason(ApplicationExitInfo.REASON_CRASH))
        assertEquals("原生崩溃", ExitDiagnostics.reason(ApplicationExitInfo.REASON_CRASH_NATIVE))
        assertEquals("系统内存不足", ExitDiagnostics.reason(ApplicationExitInfo.REASON_LOW_MEMORY))
        assertTrue(ExitDiagnostics.reason(ApplicationExitInfo.REASON_ANR).contains("ANR"))
        assertEquals("应用更新", ExitDiagnostics.reason(ApplicationExitInfo.REASON_PACKAGE_UPDATED))
        val error = IllegalStateException("含敏感地址", NullPointerException("不记录原文"))
        val log = ExitDiagnostics.javaSummary(error, true)
        assertTrue(log.contains("主线程"))
        assertTrue(log.contains("NullPointerException"))
        assertFalse(log.contains("含敏感地址"))
        assertFalse(log.contains("不记录原文"))
        assertTrue(ExitDiagnostics.report(RuntimeEnvironment.getApplication()).contains("系统退出记录"))
    }

    @Config(sdk = [28])
    @Test fun legacyAndroidCanStillReadLastJavaFailure() {
        val context = RuntimeEnvironment.getApplication()
        val report = ExitDiagnostics.report(context)
        assertTrue(report.contains("Android 11"))
        assertTrue(report.contains("最近一次 Java 异常"))
    }

    @Test fun crashRecordDelegatesAndOmitsMessages() {
        val app = RuntimeEnvironment.getApplication()
        val old = Thread.getDefaultUncaughtExceptionHandler()
        val failure = IllegalStateException("private message")
        var delivered: Throwable? = null
        try {
            Thread.setDefaultUncaughtExceptionHandler { _, error -> delivered = error }
            ExitDiagnostics.install(app)
            Thread.getDefaultUncaughtExceptionHandler()!!.uncaughtException(Thread.currentThread(), failure)
            assertSame(failure, delivered)
            val report = ExitDiagnostics.report(app)
            assertTrue(report.contains("IllegalStateException"))
            assertFalse(report.contains("private message"))
        } finally {
            Thread.setDefaultUncaughtExceptionHandler(old)
            app.noBackupFilesDir.resolve("bss-last-crash.txt").delete()
        }
    }
}
