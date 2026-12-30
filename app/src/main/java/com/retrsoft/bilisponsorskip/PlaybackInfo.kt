package com.retrsoft.bilisponsorskip

import org.json.JSONObject

// 元数据按稿件隔离，不能改变分 P 去重键。预加载相邻视频时只读取匹配的 BV 号。
internal object PlaybackInfo {
    private data class Info(val title: String?, val author: String?, val mid: String?)
    private val recent = LinkedHashMap<String, Info>(24, 0.75f, true)

    private fun clean(value: String?, limit: Int): String? = value?.trim()?.take(limit)
        ?.trimEnd { it.isHighSurrogate() }?.takeIf { it.isNotBlank() }

    @Synchronized
    fun remember(bvid: String, title: String?, author: String?, mid: Long?) {
        val old = recent[bvid]
        val name = clean(author, 60)
        val uid = mid?.takeIf { it > 0 }?.toString()
        val info = Info(
            clean(title, 150) ?: old?.title,
            name ?: old?.author?.takeIf { uid == null || uid == old.mid },
            uid ?: old?.mid?.takeIf { name == null || name == old.author },
        )
        if (info.title == null && info.author == null && info.mid == null) return
        recent[bvid] = info
        if (recent.size > 24) recent.remove(recent.keys.first())
    }

    @Synchronized
    fun payload(bvid: String, cid: String): JSONObject {
        val body = JSONObject().put("videoId", bvid).put("cid", cid)
        val info = recent[bvid] ?: return body
        info.title?.let { body.put("title", it) }
        info.author?.let { body.put("author", it) }
        info.mid?.let { body.put("mid", it) }
        return body
    }
}
