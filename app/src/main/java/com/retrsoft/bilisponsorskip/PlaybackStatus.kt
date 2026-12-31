package com.retrsoft.bilisponsorskip

import org.json.JSONException
import java.io.IOException
import java.net.ConnectException
import java.net.SocketTimeoutException
import java.net.UnknownHostException
import javax.net.ssl.SSLException

internal class HttpFailure(val code: Int) : IOException()
internal class TaskFailure(code: String) : IOException() {
    val reason = when (code) {
        "video_unavailable" -> "视频不可见"
        "download_failed", "media_failed" -> "音频获取失败"
        "no_audio" -> "无可用音轨"
        "no_speech" -> "未识别到语音"
        "worker_timeout" -> "转录节点超时"
        "gpu_failed", "gpu_result_invalid" -> "批量转录失败"
        "analysis_failed" -> "模型分析失败"
        else -> "服务端任务失败"
    }
}

// 不向屏幕输出原始异常、网络响应、URL、任务号或令牌。
internal fun failureLabel(error: Throwable?): String = when (error) {
    is HttpFailure -> "HTTP ${error.code} " + when (error.code) {
        401 -> "未授权"
        403 -> "访问被拒绝"
        404 -> "资源不存在"
        422 -> "视频参数或可见性异常"
        429 -> "请求受限"
        502 -> "上游连接失败"
        503 -> "服务暂不可用"
        else -> "请求异常"
    }
    is TaskFailure -> error.reason
    is UnknownHostException -> "域名解析失败"
    is RelayUnavailable -> "中转不可用"
    is AiConnectTimeout -> "连接超时"
    is SocketTimeoutException -> "读取超时"
    is ConnectException -> "无法连接"
    is SSLException -> "TLS 连接或证书异常"
    is JSONException, is IllegalArgumentException, is ClassCastException -> "响应格式或视频校验失败"
    is IOException -> "网络读写异常"
    else -> "处理异常"
}

internal fun AiJob.summary(): String = when {
    community -> "服务端返回社区标记 · ${segments.size} 段"
    finished && segments.isEmpty() -> "分析完成 · 未检出广告"
    finished -> "分析完成 · 广告 ${segments.size} 段"
    status == "transcribing" -> "转录分析中 · 已处理 $progress% · ${segments.size} 段"
    else -> "已受理 · 等待处理"
}

internal data class PlaybackStatus(
    val active: Boolean,
    val player: String,
    val video: SkipController.VideoKey?,
    val community: String,
    val ai: String,
    val skip: String,
    val backup: Boolean = false,
    val line: String = "",
)

// 常驻一行只展示当前结果。完整视频标识、播放进度和重试信息留在详情里。
internal fun PlaybackStatus.brief(): String {
    val status = ai.removePrefix("查询中 · ")
    if (status.startsWith("服务端返回社区标记")) return "社区 · ${status.substringAfter(" · ")}"
    if (community.startsWith("已有 ") && !status.contains("失败")) {
        return "社区 · ${community.removePrefix("已有 ").removeSuffix("赞助标记")}"
    }
    val message = when {
        status.contains("失败 · ") -> status.substringAfter("失败 · ").substringBefore(" · ")
        status.startsWith("分析完成 · ") -> status.substringAfter(" · ")
        status.startsWith("转录分析中 · ") -> "分析 " + status.substringAfter("已处理 ").removeSuffix(" · 0 段")
        status == "已受理 · 等待处理" -> "排队中"
        status.endsWith("AI 开关已关闭") -> "已关闭"
        status.endsWith("等待 BV 号和 CID") -> when {
            player.startsWith("等待播放器") -> "等待播放器"
            else -> "等待视频信息"
        }
        status.endsWith("等待社区查询") -> "查询社区"
        status.contains("等待播放进度") -> "等待播放"
        else -> status.removePrefix("未提交 · ")
    }
    val prefix = when (line) {
        "Altare" -> "AI A"
        "ColoCrossing" -> "AI C"
        "RackNerd" -> "AI R"
        else -> if (backup) "AI 备" else "AI"
    }
    return "$prefix · $message"
}
