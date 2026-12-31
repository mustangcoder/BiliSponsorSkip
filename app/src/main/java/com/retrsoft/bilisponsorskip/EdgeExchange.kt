package com.retrsoft.bilisponsorskip

import android.util.Base64
import org.json.JSONArray
import org.json.JSONObject
import java.net.SocketTimeoutException
import java.net.URI
import java.security.KeyFactory
import java.security.SecureRandom
import java.security.spec.MGF1ParameterSpec
import java.security.spec.X509EncodedKeySpec
import javax.crypto.Cipher
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.OAEPParameterSpec
import javax.crypto.spec.PSource
import javax.crypto.spec.SecretKeySpec
import javax.net.ssl.HttpsURLConnection

private const val FLAGS = Base64.NO_WRAP or Base64.URL_SAFE or Base64.NO_PADDING
private fun encode(bytes: ByteArray) = Base64.encodeToString(bytes, FLAGS)
private val random = SecureRandom()
private val publicKey by lazy {
    val der = Base64.decode(BuildConfig.AI_EDGE_PUBLIC, Base64.DEFAULT)
    KeyFactory.getInstance("RSA").generatePublic(X509EncodedKeySpec(der))
}

// JWE 紧凑格式。每次请求独立生成两把临时密钥，回执只能由持有对应私钥的设备入口生成。
internal class EdgeExchange {
    private val reply = ByteArray(32).also(random::nextBytes)

    fun seal(token: String, job: String?, video: ByteArray?, metrics: JSONArray? = null): ByteArray {
        val data = JSONObject().put("at", System.currentTimeMillis() / 1000)
            .put("reply", encode(reply)).put("token", token).put("device", "")
        if (metrics != null) data.put("metrics", metrics)
        else if (job != null) data.put("job", job)
        else data.put("video", JSONObject(requireNotNull(video).decodeToString()))
        val header = encode("""{"alg":"RSA-OAEP-256","enc":"A256GCM"}""".toByteArray())
        val secret = ByteArray(32).also(random::nextBytes)
        val rsa = Cipher.getInstance("RSA/ECB/OAEPWithSHA-256AndMGF1Padding")
        val params = OAEPParameterSpec("SHA-256", "MGF1", MGF1ParameterSpec.SHA256, PSource.PSpecified.DEFAULT)
        rsa.init(Cipher.ENCRYPT_MODE, publicKey, params)
        val wrapped = rsa.doFinal(secret)
        val aes = Cipher.getInstance("AES/GCM/NoPadding")
        val iv = ByteArray(12).also(random::nextBytes)
        aes.init(Cipher.ENCRYPT_MODE, SecretKeySpec(secret, "AES"), GCMParameterSpec(128, iv))
        aes.updateAAD(header.toByteArray())
        val bytes = aes.doFinal(data.toString().toByteArray())
        val end = bytes.size - 16
        return listOf(header, encode(wrapped), encode(iv), encode(bytes.copyOfRange(0, end)),
            encode(bytes.copyOfRange(end, bytes.size))).joinToString(".").toByteArray()
    }

    fun open(raw: String): JSONObject {
        val parts = raw.split('.', limit = 6)
        require(parts.size == 5 && parts[1].isEmpty())
        require(parts[0] == encode("""{"alg":"dir","enc":"A256GCM"}""".toByteArray()))
        val iv = Base64.decode(parts[2], FLAGS)
        val tag = Base64.decode(parts[4], FLAGS)
        require(iv.size == 12 && tag.size == 16)
        val aes = Cipher.getInstance("AES/GCM/NoPadding")
        aes.init(Cipher.DECRYPT_MODE, SecretKeySpec(reply, "AES"), GCMParameterSpec(128, iv))
        aes.updateAAD(parts[0].toByteArray())
        return JSONObject(aes.doFinal(Base64.decode(parts[3], FLAGS) + tag).decodeToString())
    }
}

internal fun AiConfig.relay(job: String?, video: ByteArray?, metrics: JSONArray? = null): String {
    require(active && url == BuildConfig.AI_EDGE_URL && url.isNotEmpty())
    // 外层只发密文，凭证和设备类型都不进入中转请求头或 URL。
    val result = try {
        val exchange = EdgeExchange()
        val body = exchange.seal(token, job, video, metrics)
        val connection = URI("$url/v1/edge").toURL().openConnection() as HttpsURLConnection
        connection.instanceFollowRedirects = false
        connection.useCaches = false
        connection.setRequestProperty("User-Agent", "BiliSponsorSkip/1.5.0 (Android)")
        exchange.open(connection.exchangeAi(body, envelope = true))
    } catch (e: SocketTimeoutException) {
        throw e
    } catch (e: java.net.SocketException) {
        throw e
    } catch (e: java.net.UnknownHostException) {
        throw e
    } catch (_: Exception) {
        // 网关拦截、异常页面或回执校验失败只影响当前线路。
        throw RelayUnavailable()
    }
    // 只认设备入口加密的业务状态码，真实鉴权错误不能通过换线规避。
    val code = result.getInt("code")
    if (code != 200) throw HttpFailure(code)
    return result.getString("body")
}
