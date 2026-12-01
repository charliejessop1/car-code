package io.github.charliejessop1.carcode

import android.content.Context
import android.os.SystemClock
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

/** Which microphone a recording uses. CAR is the head unit's mic over Bluetooth hands-free. */
enum class MicInput(val label: String) {
    CAR("Car mic"),
    PHONE("Phone mic"),
}

/**
 * Recording state. [target] is the session a recording is for, or null for a new session.
 */
sealed interface RecState {
    data object Idle : RecState

    /** The microphone is being opened; for the car mic this includes the Bluetooth link setup. */
    data class Starting(val fileName: String, val input: MicInput, val target: String?) : RecState

    /**
     * A recording in progress. [segmentStart] is the elapsedRealtime at which the current
     * (unpaused) segment began, or null while paused. Paused time is never counted.
     */
    data class Active(
        val fileName: String,
        val accumulatedMs: Long,
        val segmentStart: Long?,
        val input: MicInput,
        val target: String?,
    ) : RecState {
        val paused: Boolean get() = segmentStart == null

        fun elapsedMs(now: Long = SystemClock.elapsedRealtime()): Long =
            accumulatedMs + (segmentStart?.let { now - it } ?: 0L)
    }

    /** Saved and queued for upload; shown briefly, then back to [Idle]. */
    data class Finished(val fileName: String, val elapsedMs: Long, val target: String?) : RecState
}

/** Reply playback. Paused keeps the player so resume carries on where it stopped. */
sealed interface PlayState {
    data object Idle : PlayState
    data class Playing(val reply: Reply) : PlayState
    data class Paused(val reply: Reply) : PlayState
}

val PlayState.reply: Reply?
    get() = when (this) {
        PlayState.Idle -> null
        is PlayState.Playing -> reply
        is PlayState.Paused -> reply
    }

/**
 * Process-wide state shared between [CodeService], the phone UI and the car session.
 */
object CodeState {
    private const val PREFS = "code_state"
    private const val KEY_CURRENT = "current_session"
    private const val KEY_PENDING_NEW = "pending_new_session"

    private lateinit var app: Context

    private val _rec = MutableStateFlow<RecState>(RecState.Idle)
    val rec: StateFlow<RecState> = _rec.asStateFlow()

    val playback = MutableStateFlow<PlayState>(PlayState.Idle)

    /** Active sessions, newest activity first. Ended sessions are dropped. */
    val sessions = MutableStateFlow<List<CodingSession>>(emptyList())

    /** The session Talk records into and whose progress is played. Null: Talk starts a new one. */
    private val _current = MutableStateFlow<String?>(null)
    val currentSessionId: StateFlow<String?> = _current.asStateFlow()

    /**
     * The file name of the newest "New session" recording whose upload has not landed yet, or
     * null. Until it lands, Talk continues that session (see [talkTarget]) rather than the
     * current one. Cleared when the session is created, or when the driver picks a session.
     */
    @Volatile
    var pendingNewFile: String? = null
        private set

    /** Downloaded replies not yet heard, oldest first. The Unheard tab in the car. */
    val queue = MutableStateFlow<List<Reply>>(emptyList())

    /**
     * True once the driver asked Car Code for audio (Play, Talk, a session item). New replies
     * then play by themselves; otherwise they become notifications. Off on a permanent
     * audio-focus loss, e.g. when an audiobook takes over.
     */
    val listening = MutableStateFlow(false)

    /**
     * True while [CodeService] is a foreground service. It is started in the foreground while
     * the app is visible ("armed") so the car can record and play with the app in the background.
     */
    val armed = MutableStateFlow(false)

    /** Problem with the updates connection, shown in the app; null when all is well. */
    val syncProblem = MutableStateFlow<String?>(null)

    /** A message for the car screen when a request could not be carried out. */
    private val _error = MutableStateFlow<String?>(null)
    val error: StateFlow<String?> = _error.asStateFlow()

    fun init(context: Context) {
        app = context.applicationContext
        val prefs = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        _current.value = prefs.getString(KEY_CURRENT, null)
        pendingNewFile = prefs.getString(KEY_PENDING_NEW, null)
    }

    /** Called from any thread (orphan recovery runs on IO). */
    fun setPendingNew(fileName: String?) {
        pendingNewFile = fileName
        app.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().putString(KEY_PENDING_NEW, fileName).apply()
    }

    /**
     * Where Talk records when no session was named: the new session still being created, if
     * any (as [UploadWorker.PENDING_NEW_PREFIX] + its recording's file name), else the current
     * session, else null for a new session.
     */
    fun talkTarget(): String? {
        val pending = pendingNewFile?.takeIf { Storage.file(app, it).exists() }
        return pending?.let { UploadWorker.PENDING_NEW_PREFIX + it } ?: _current.value
    }

    /** The driver picked [id]: it becomes current, and Talk no longer follows a pending new session. */
    fun selectSession(id: String) {
        if (pendingNewFile != null) setPendingNew(null)
        setCurrent(id)
    }

    fun setRec(value: RecState) {
        _rec.value = value
        _error.value = null
    }

    fun setError(message: String) {
        _error.value = message
    }

    fun clearError() {
        _error.value = null
    }

    fun session(id: String?): CodingSession? = id?.let { sid -> sessions.value.firstOrNull { it.id == sid } }

    fun currentSession(): CodingSession? = session(_current.value)

    /** Makes [id] current. Progress pings only matter for the current session, so others go. */
    fun setCurrent(id: String?) {
        if (_current.value == id) return
        _current.value = id
        app.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().putString(KEY_CURRENT, id).apply()
        val playingId = playback.value.reply?.id
        dropFromQueue { it.kind == KIND_PROGRESS && it.sessionId != id && it.id != playingId }
    }

    /** Merges sessions from the server; [replaceAll] when [incoming] is the full active list. */
    fun mergeSessions(incoming: List<CodingSession>, replaceAll: Boolean) {
        val byId = if (replaceAll) LinkedHashMap() else sessions.value.associateByTo(LinkedHashMap()) { it.id }
        incoming.forEach { byId[it.id] = it }
        sessions.value = byId.values.filterNot { it.isEnded }.sortedByDescending { it.lastActivityAt }
        if (_current.value != null && byId[_current.value]?.isEnded == true) setCurrent(null)
    }

    /** Adds a reply in time order. A newer progress ping replaces an older unplayed one. */
    fun enqueue(reply: Reply) {
        val playingId = playback.value.reply?.id
        val (gone, kept) = queue.value.partition {
            it.id == reply.id ||
                (reply.kind == KIND_PROGRESS && it.kind == KIND_PROGRESS &&
                    it.sessionId == reply.sessionId && it.id != playingId)
        }
        queue.value = (kept + reply).sortedBy { it.createdAt }
        gone.forEach { if (it.id != reply.id) it.file.delete() }
    }

    fun dropFromQueue(predicate: (Reply) -> Boolean) {
        val (gone, kept) = queue.value.partition(predicate)
        if (gone.isEmpty()) return
        queue.value = kept
        gone.forEach { if (!it.replay) it.file.delete() }
    }
}

fun formatElapsed(ms: Long): String {
    val total = ms / 1000
    val h = total / 3600
    val m = (total % 3600) / 60
    val s = total % 60
    return if (h > 0) "%d:%02d:%02d".format(h, m, s) else "%d:%02d".format(m, s)
}
