package io.github.charliejessop1.carcode

import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.asRequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.util.concurrent.TimeUnit

/** Thrown for responses that retrying won't fix (recording too large, unknown session). */
class RejectedException(message: String) : Exception(message)

/** 409 from the messages route: the session is ending or ended, so the message is dropped. */
class SessionEndedException : Exception("Session has ended")

/** The server refused the token, or Cloudflare Access wants a login. */
class AuthRequiredException : Exception("Sign-in required")

/**
 * Client for the car-code server's `/api` routes, authenticated with the bearer token (and,
 * behind Cloudflare Access, the Access cookie) from [Session].
 */
object Api {
    val baseUrl: String get() = Session.serverUrl.trimEnd('/')

    private val client = OkHttpClient.Builder()
        .connectTimeout(20, TimeUnit.SECONDS)
        .writeTimeout(5, TimeUnit.MINUTES)
        .readTimeout(2, TimeUnit.MINUTES)
        // An auth proxy (such as Cloudflare Access) answers an unauthenticated request with a
        // redirect to its login page; following it would look like a 200, so a redirect means
        // "sign in".
        .followRedirects(false)
        .followSslRedirects(false)
        .build()

    /** The updates long-poll holds the request for up to `wait` seconds before answering. */
    private val pollClient = client.newBuilder()
        .readTimeout(40, TimeUnit.SECONDS)
        .build()

    private val JSON = "application/json".toMediaType()

    private fun url(path: String) = "$baseUrl/api$path"

    private fun Request.Builder.session(): Request.Builder = apply {
        if (Session.token.isNotEmpty()) header("Authorization", "Bearer ${Session.token}")
        Session.cookie()?.let { header("Cookie", "${Session.COOKIE_NAME}=$it") }
        header("Accept", "application/json")
    }

    private fun <T> call(request: Request, what: String, http: OkHttpClient = client, parse: (Response) -> T): T =
        http.newCall(request).execute().use { res ->
            checkRejected(res.code, what)
            if (!res.isSuccessful) throw IOException("$what failed: ${res.code}")
            parse(res)
        }

    private fun Response.json(): JSONObject = JSONObject(body!!.string())

    /** Checks the server URL and token. Throws [AuthRequiredException] when they are refused. */
    fun me() {
        val request = Request.Builder().url(url("/me")).session().get().build()
        call(request, "Sign-in check") { }
    }

    fun listSessions(): List<CodingSession> {
        val request = Request.Builder().url(url("/sessions?include_ended=false")).session().get().build()
        return call(request, "List sessions") { res ->
            JSONArray(res.body!!.string()).mapObjects { CodingSession.from(it) }
        }
    }

    /** One session plus its messages in chronological order. */
    fun getSession(id: String): Pair<CodingSession, List<CodingMessage>> {
        val request = Request.Builder().url(url("/sessions/$id")).session().get().build()
        return call(request, "Load session") { res ->
            val o = res.json()
            CodingSession.from(o) to (o.optJSONArray("messages")?.mapObjects { CodingMessage.from(it) } ?: emptyList())
        }
    }

    /** Starts a session from a voice prompt; returns it with status `starting`. */
    fun createSession(file: File): CodingSession {
        val request = Request.Builder().url(url("/sessions")).session().post(audioForm(file)).build()
        return call(request, "Create session") { CodingSession.from(it.json()) }
    }

    /** Adds a voice message to a session (a prompt, or an interrupt while it is working). */
    fun sendMessage(sessionId: String, file: File): CodingMessage {
        val request = Request.Builder()
            .url(url("/sessions/$sessionId/messages"))
            .session()
            .post(audioForm(file))
            .build()
        client.newCall(request).execute().use { res ->
            if (res.code == 409) throw SessionEndedException()
            checkRejected(res.code, "Send message")
            if (!res.isSuccessful) throw IOException("Send message failed: ${res.code}")
            return CodingMessage.from(res.json())
        }
    }

    fun endSession(sessionId: String) {
        val request = Request.Builder()
            .url(url("/sessions/$sessionId/end"))
            .session()
            .post("{}".toRequestBody(JSON))
            .build()
        call(request, "End session") { }
    }

    fun markHeard(messageId: String) {
        val request = Request.Builder()
            .url(url("/messages/$messageId/heard"))
            .session()
            .post("{}".toRequestBody(JSON))
            .build()
        call(request, "Mark heard") { }
    }

    /**
     * Long-polls for replies and session changes after [after] (the cursor from the previous
     * response). The server answers as soon as something changes, or empty after [wait] s.
     * Without [after] it answers at once with every unheard ready reply and every non-ended
     * session: the first sync.
     */
    fun updates(after: String?, wait: Int): Updates {
        val b = url("/updates").toHttpUrl().newBuilder()
        if (after != null) b.addQueryParameter("after", after)
        val u = b.addQueryParameter("wait", wait.toString()).build()
        val request = Request.Builder().url(u).session().get().build()
        return call(request, "Updates", pollClient) { res ->
            val o = res.json()
            Updates(
                cursor = o.str("cursor"),
                messages = o.optJSONArray("messages")?.mapObjects { CodingMessage.from(it) } ?: emptyList(),
                sessions = o.optJSONArray("sessions")?.mapObjects { CodingSession.from(it) } ?: emptyList(),
            )
        }
    }

    /** Downloads a reply's audio (`audio_url` is a server path such as /api/messages/…). */
    fun download(audioUrl: String, dest: File) {
        val full = if (audioUrl.startsWith("http")) audioUrl else baseUrl + audioUrl
        val request = Request.Builder().url(full).session().header("Accept", "audio/*").get().build()
        call(request, "Download audio") { res ->
            val tmp = File(dest.parentFile, dest.name + ".part")
            tmp.outputStream().use { out -> res.body!!.byteStream().use { it.copyTo(out) } }
            if (!tmp.renameTo(dest)) {
                tmp.delete()
                throw IOException("Could not save ${dest.name}")
            }
        }
    }

    private fun audioForm(file: File) = MultipartBody.Builder()
        .setType(MultipartBody.FORM)
        .addFormDataPart("upload", file.name, file.asRequestBody("audio/ogg".toMediaType()))
        .build()

    private fun checkRejected(code: Int, what: String) {
        when (code) {
            in 300..399, 401, 403 -> throw AuthRequiredException()
            404 -> throw RejectedException("$what: not found")
            413 -> throw RejectedException("Recording too large ($what)")
            400, 409, 422 -> throw RejectedException("$what refused by the server ($code)")
        }
    }
}
