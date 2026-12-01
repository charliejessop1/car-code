package io.github.charliejessop1.carcode

import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/** A coding session, as returned by `/api/sessions` (the shared API contract). */
data class CodingSession(
    val id: String,
    val title: String,
    val projectDir: String?,
    val branch: String?,
    val status: String,
    val progressIntervalS: Int,
    val lastActivityAt: String,
    val unheardCount: Int,
    val latestText: String?,
    val updatedAt: String,
) {
    /** The project's folder name; the runner may send a bare name or a full path. */
    val project: String? get() = projectDir?.trimEnd('/')?.substringAfterLast('/')?.takeIf { it.isNotBlank() }

    /** "project · title", or just the title while the project is still unknown. */
    val label: String get() = project?.let { "$it · $title" } ?: title

    val statusLabel: String get() = statusLabel(status)

    /** Ending counts as ended: the server already refuses new messages (409) for both. */
    val isEnded: Boolean get() = status == STATUS_ENDED || status == STATUS_ENDING

    companion object {
        fun from(o: JSONObject) = CodingSession(
            id = o.getString("id"),
            title = o.str("title")?.takeIf { it.isNotBlank() } ?: "New session",
            projectDir = o.str("project_dir"),
            branch = o.str("branch"),
            status = o.str("status") ?: "starting",
            progressIntervalS = o.optInt("progress_interval_s", 60),
            lastActivityAt = o.str("last_activity_at") ?: o.str("updated_at") ?: "",
            unheardCount = o.optInt("unheard_count", 0),
            latestText = o.str("latest_text"),
            updatedAt = o.str("updated_at") ?: "",
        )
    }
}

/** A message in a session, as returned by the car-code API. Only `to_driver` ones are played. */
data class CodingMessage(
    val id: String,
    val sessionId: String,
    val direction: String,
    val kind: String,
    val text: String?,
    val audioUrl: String?,
    val state: String,
    val heardAt: String?,
    val createdAt: String,
) {
    val isPlayableReply: Boolean
        get() = direction == "to_driver" && state == "ready"

    companion object {
        fun from(o: JSONObject) = CodingMessage(
            id = o.getString("id"),
            sessionId = o.getString("session_id"),
            direction = o.str("direction") ?: "",
            kind = o.str("kind") ?: "",
            text = o.str("text"),
            audioUrl = o.str("audio_url"),
            state = o.str("state") ?: "",
            heardAt = o.str("heard_at"),
            createdAt = o.str("created_at") ?: "",
        )
    }
}

/** The body of `GET /api/updates`. */
data class Updates(val cursor: String?, val messages: List<CodingMessage>, val sessions: List<CodingSession>)

/** A reply downloaded to the cache, ready to play. */
data class Reply(
    val id: String,
    val sessionId: String,
    val kind: String,
    val text: String?,
    val file: File,
    val createdAt: String,
    /** True for a reply that was already heard and is only being played again. */
    val replay: Boolean = false,
) {
    /** Question and final replies are marked heard on the server once played. */
    val needsHeard: Boolean get() = !replay && kind != KIND_PROGRESS
}

const val KIND_PROGRESS = "progress"
const val KIND_QUESTION = "question"
const val KIND_FINAL = "final"
const val KIND_ERROR = "error"
const val STATUS_ENDING = "ending"
const val STATUS_ENDED = "ended"

fun statusLabel(status: String): String = when (status) {
    "starting" -> "Starting"
    "working" -> "Working"
    "needs_answer" -> "Needs answer"
    "done" -> "Done"
    "ending" -> "Ending"
    "ended" -> "Ended"
    "error" -> "Error"
    else -> status
}

fun kindLabel(kind: String): String = when (kind) {
    KIND_PROGRESS -> "Progress"
    KIND_QUESTION -> "Question"
    KIND_FINAL -> "Done"
    KIND_ERROR -> "Error"
    else -> kind
}

/** JSON null and missing keys both read as null (optString would return "null"). */
fun JSONObject.str(name: String): String? = if (isNull(name)) null else optString(name)

fun <T> JSONArray.mapObjects(f: (JSONObject) -> T): List<T> = (0 until length()).map { f(getJSONObject(it)) }
