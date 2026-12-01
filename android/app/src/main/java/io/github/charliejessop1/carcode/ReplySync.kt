package io.github.charliejessop1.carcode

import android.content.Context
import android.os.SystemClock
import android.util.Log
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/**
 * The updates loop, run by the armed [CodeService]. It long-polls
 * `GET /api/updates?after=<cursor>&wait=25`, keeps the session list fresh, and downloads
 * each new reply's audio before handing it to [onReply].
 *
 * The cursor is the server's own timestamp (a naive ISO string, stored as is) from the previous
 * response, kept in prefs; it is only saved once every message in a response has been handled, so
 * a failed download is fetched again. When the loop (re)starts it first syncs without `after`,
 * which returns every unheard ready reply and every non-ended session at once, so the Unheard list
 * survives a restart. Those replies are queued silently (old news) and stale progress is skipped.
 *
 * Messages can be delivered again (e.g. once heard, `heard_at` is set): they are de-duplicated by
 * id, and one that arrives already heard is dropped from the queue if it is still waiting there.
 * Progress pings are only kept for the current session. All work happens on the main thread
 * except the network calls.
 */
class ReplySync(
    private val context: Context,
    /** A downloaded reply. [announce] is false for replies found by a resync (old news). */
    private val onReply: (reply: Reply, announce: Boolean) -> Unit,
    /** A reply without audio (TTS failed, or the file is gone): it can only be shown as text. */
    private val onUnplayable: (CodingMessage) -> Unit,
) {
    private val prefs = context.getSharedPreferences("sync", Context.MODE_PRIVATE)
    private val seen = HashSet<String>()
    private var job: Job? = null

    fun start(scope: CoroutineScope) {
        if (job?.isActive == true) return
        job = scope.launch { loop() }
    }

    fun stop() {
        job?.cancel()
        job = null
    }

    /**
     * Forgets that [id] was handled, for a reply dropped without being heard (skipped, or its
     * file would not play), so the next delivery or resync fetches it again.
     */
    fun forget(id: String) {
        seen.remove(id)
    }

    /** Starts over with a resync, e.g. right after signing in again. */
    fun restart(scope: CoroutineScope) {
        stop()
        start(scope)
    }

    private suspend fun loop() {
        var backoff = MIN_BACKOFF_MS
        var synced = false
        while (currentCoroutineContext().isActive) {
            if (Session.needsLogin()) {
                CodeState.syncProblem.value = SIGN_IN
                synced = false
                delay(5_000)
                continue
            }
            try {
                val first = !synced
                val after = if (first) null else prefs.getString(KEY_CURSOR, null)
                if (after == null) {
                    // A full resync re-lists every unheard reply: let anything that left the
                    // queue unheard come back. Queued replies stay seen, so they aren't redone.
                    val queued = CodeState.queue.value.mapTo(HashSet()) { it.id }
                    seen.retainAll(queued)
                }
                val started = SystemClock.elapsedRealtime()
                val updates = withContext(Dispatchers.IO) { Api.updates(after, WAIT_S) }
                CodeState.mergeSessions(updates.sessions, replaceAll = first)
                for (m in updates.messages.sortedBy { it.createdAt }) {
                    if (first && m.kind == KIND_PROGRESS) continue // stale by now
                    handle(m, announce = !first)
                }
                synced = true
                updates.cursor?.let { prefs.edit().putString(KEY_CURSOR, it).apply() }
                CodeState.syncProblem.value = null
                backoff = MIN_BACKOFF_MS
                // Never spin if the server answers instantly with nothing.
                if (updates.messages.isEmpty() && SystemClock.elapsedRealtime() - started < 1_000) delay(2_000)
            } catch (e: Exception) {
                if (e is CancellationException) throw e
                if (e is AuthRequiredException) {
                    Log.w(TAG, "Updates need a sign-in")
                    Session.markAuthFailed()
                    continue // the loop now waits on needsLogin()
                }
                Log.w(TAG, "Updates failed; retrying in ${backoff / 1000}s", e)
                CodeState.syncProblem.value = "Offline – retrying"
                delay(backoff)
                backoff = (backoff * 2).coerceAtMost(MAX_BACKOFF_MS)
            }
        }
    }

    private suspend fun handle(m: CodingMessage, announce: Boolean) {
        if (m.heardAt != null) {
            // Heard elsewhere (web, another device) or re-delivered after we marked it heard.
            seen.add(m.id)
            val playingId = CodeState.playback.value.reply?.id
            CodeState.dropFromQueue { it.id == m.id && it.id != playingId }
            return
        }
        if (!m.isPlayableReply || m.id in seen) return
        if (m.kind == KIND_PROGRESS && m.sessionId != CodeState.currentSessionId.value) return
        val url = m.audioUrl
        if (url == null) {
            seen.add(m.id)
            if (announce) onUnplayable(m)
            return
        }
        val file = Storage.replyFile(context, m.id)
        try {
            if (!file.exists()) withContext(Dispatchers.IO) { Api.download(url, file) }
        } catch (e: RejectedException) {
            // The audio is gone (404); nothing to retry.
            seen.add(m.id)
            if (announce) onUnplayable(m)
            return
        }
        seen.add(m.id)
        onReply(Reply(m.id, m.sessionId, m.kind, m.text, file, m.createdAt), announce)
    }

    companion object {
        private const val TAG = "CCSync"
        private const val KEY_CURSOR = "cursor"
        private const val WAIT_S = 25
        private const val MIN_BACKOFF_MS = 2_000L
        private const val MAX_BACKOFF_MS = 60_000L
        const val SIGN_IN = "Sign in to get replies"
    }
}
