package io.github.charliejessop1.carcode.car

import android.app.PendingIntent
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.os.Bundle
import android.os.Process
import android.os.SystemClock
import android.support.v4.media.MediaBrowserCompat
import android.support.v4.media.MediaDescriptionCompat
import android.support.v4.media.MediaMetadataCompat
import android.support.v4.media.session.MediaSessionCompat
import android.support.v4.media.session.PlaybackStateCompat
import androidx.core.content.ContextCompat
import androidx.media.MediaBrowserServiceCompat
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.drop
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.launch
import io.github.charliejessop1.carcode.CodeService
import io.github.charliejessop1.carcode.CodeState
import io.github.charliejessop1.carcode.CodingSession
import io.github.charliejessop1.carcode.KIND_ERROR
import io.github.charliejessop1.carcode.KIND_FINAL
import io.github.charliejessop1.carcode.KIND_PROGRESS
import io.github.charliejessop1.carcode.KIND_QUESTION
import io.github.charliejessop1.carcode.MainActivity
import io.github.charliejessop1.carcode.MicInput
import io.github.charliejessop1.carcode.PlayState
import io.github.charliejessop1.carcode.R
import io.github.charliejessop1.carcode.RecState
import io.github.charliejessop1.carcode.Reply
import io.github.charliejessop1.carcode.formatElapsed
import io.github.charliejessop1.carcode.kindLabel

/**
 * Presents Car Code to Android Auto as a media app. The head unit draws the now-playing card from
 * the session's playback state and metadata; steering-wheel buttons arrive as media session
 * callbacks, which are forwarded to [CodeService] as intents. "Playing" means either playing a
 * reply or recording a prompt (shown as "Listening… 0:12").
 *
 * Browse tree: two tabs. Sessions has a playable "New session" item and one item per active
 * session; Unheard lists downloaded replies not yet heard. Custom actions: Talk (record into the
 * current session, or a new one), Finish (send the recording), End session. Skip-next plays the
 * next unheard reply.
 *
 * A bare play() while idle is ignored on purpose, because head units and Android Auto send one
 * automatically on connect; idle states therefore never advertise ACTION_PLAY.
 */
class CarMediaService : MediaBrowserServiceCompat() {

    private lateinit var session: MediaSessionCompat
    private val scope = CoroutineScope(Dispatchers.Main.immediate + SupervisorJob())
    private val artCache = HashMap<Pair<Long, Int>, Bitmap>()

    private val talkAction =
        PlaybackStateCompat.CustomAction.Builder(CUSTOM_TALK, "Talk", R.drawable.ic_talk).build()
    private val finishAction =
        PlaybackStateCompat.CustomAction.Builder(CUSTOM_FINISH, "Send", R.drawable.ic_finish).build()
    private val endAction =
        PlaybackStateCompat.CustomAction.Builder(CUSTOM_END, "End session", R.drawable.ic_end).build()

    private data class Snapshot(
        val rec: RecState,
        val play: PlayState,
        val error: String?,
        val current: CodingSession?,
        val queue: List<Reply>,
    )

    override fun onCreate() {
        super.onCreate()
        session = MediaSessionCompat(this, "CarCode").apply {
            setCallback(Callback())
            setSessionActivity(
                PendingIntent.getActivity(
                    this@CarMediaService, 0,
                    Intent(this@CarMediaService, MainActivity::class.java),
                    PendingIntent.FLAG_IMMUTABLE,
                )
            )
            isActive = true
        }
        sessionToken = session.sessionToken

        val activity = combine(CodeState.rec, CodeState.playback, CodeState.error) { r, p, e -> Triple(r, p, e) }
        val sessionState = combine(CodeState.currentSessionId, CodeState.sessions, CodeState.queue) { id, list, q ->
            list.firstOrNull { it.id == id } to q
        }
        scope.launch {
            combine(activity, sessionState) { (r, p, e), (cur, q) -> Snapshot(r, p, e, cur, q) }
                .collectLatest { snap ->
                    publish(snap)
                    // Keep the elapsed time ticking while recording (an error shown meanwhile
                    // does not stop it), and clear an error after a while.
                    val rec = snap.rec
                    val ticking = rec is RecState.Active && !rec.paused
                    val shownAt = SystemClock.elapsedRealtime()
                    while (ticking || snap.error != null) {
                        delay(1_000)
                        if (snap.error != null && SystemClock.elapsedRealtime() - shownAt >= ERROR_VISIBLE_MS) {
                            CodeState.clearError() // a new snapshot follows and replaces this one
                            return@collectLatest
                        }
                        if (ticking) publish(snap)
                    }
                }
        }
        scope.launch {
            CodeState.sessions
                .map { list -> list.map { listOf(it.id, it.label, it.status, it.latestText) } }
                .distinctUntilChanged()
                .drop(1)
                .collect {
                    notifyChildrenChanged(TAB_SESSIONS)
                    notifyChildrenChanged(TAB_UNHEARD) // labels come from the sessions
                }
        }
        scope.launch {
            CodeState.queue
                .map { q -> q.map { it.id } }
                .distinctUntilChanged()
                .drop(1)
                .collect { notifyChildrenChanged(TAB_UNHEARD) }
        }
    }

    override fun onDestroy() {
        scope.cancel()
        session.isActive = false
        session.release()
        super.onDestroy()
    }

    // --- Browse tree ------------------------------------------------------------------------

    override fun onGetRoot(clientPackageName: String, clientUid: Int, rootHints: Bundle?): BrowserRoot? {
        if (clientUid != Process.SYSTEM_UID && clientPackageName != packageName &&
            clientPackageName !in ALLOWED_PACKAGES
        ) {
            return null
        }
        if (clientPackageName == GEARHEAD && !CodeState.armed.value && CodeService.hasRecordPermission(this)) {
            // The car has connected but the phone app has not been opened since boot, so a
            // recording started from here would be refused the microphone. Ask for one tap.
            CodeService.postArmPrompt(this)
        }
        val recent = rootHints?.getBoolean(BrowserRoot.EXTRA_RECENT) == true
        val extras = Bundle().apply {
            putBoolean(CONTENT_STYLE_SUPPORTED, true)
            putInt(CONTENT_STYLE_BROWSABLE_HINT, CONTENT_STYLE_LIST)
            putInt(CONTENT_STYLE_PLAYABLE_HINT, CONTENT_STYLE_LIST)
        }
        return BrowserRoot(if (recent) ROOT_RECENT else ROOT_ID, extras)
    }

    override fun onLoadChildren(parentId: String, result: Result<MutableList<MediaBrowserCompat.MediaItem>>) {
        val items = when (parentId) {
            ROOT_ID -> listOf(
                item(TAB_SESSIONS, "Sessions", null, glyph(R.drawable.ic_list), BROWSABLE),
                item(TAB_UNHEARD, "Unheard", null, glyph(R.drawable.ic_unheard), BROWSABLE),
            )
            TAB_SESSIONS -> buildList {
                add(item(NEW_ID, "New session", "Record a prompt for a new session", art(RED, R.drawable.ic_mic), PLAYABLE))
                CodeState.sessions.value.forEach { s ->
                    val subtitle = listOfNotNull(s.statusLabel, s.latestText?.takeIf { it.isNotBlank() })
                        .joinToString(" · ")
                    add(item(SESSION_PREFIX + s.id, s.label, subtitle, statusArt(s.status), PLAYABLE))
                }
            }
            TAB_UNHEARD -> CodeState.queue.value.map { r ->
                val label = CodeState.session(r.sessionId)?.label ?: "Session"
                val subtitle = kindLabel(r.kind) + (r.text?.takeIf { it.isNotBlank() }?.let { " · $it" } ?: "")
                item(MESSAGE_PREFIX + r.id, label, subtitle, kindArt(r.kind), PLAYABLE)
            }
            else -> emptyList() // ROOT_RECENT: nothing to resume into
        }
        result.sendResult(items.toMutableList())
    }

    private fun item(id: String, title: String, subtitle: String?, icon: Bitmap, flags: Int) =
        MediaBrowserCompat.MediaItem(
            MediaDescriptionCompat.Builder()
                .setMediaId(id)
                .setTitle(title)
                .setSubtitle(subtitle)
                .setIconBitmap(icon)
                .build(),
            flags,
        )

    // --- Session state ----------------------------------------------------------------------

    /**
     * Nothing to show: no playback UI at all, so the car's media card is not taken over and
     * keeps showing whatever was playing. The browse list still offers "New session".
     */
    private fun presentIdle() {
        session.setMetadata(null)
        session.setPlaybackState(
            PlaybackStateCompat.Builder()
                .setState(PlaybackStateCompat.STATE_NONE, 0, 0f)
                .setActions(IDLE_ACTIONS)
                .build()
        )
    }

    private fun publish(snap: Snapshot) {
        val rec = snap.rec
        val play = snap.play
        val current = snap.current
        if (snap.error == null && rec is RecState.Idle && play is PlayState.Idle && current == null && snap.queue.isEmpty()) {
            presentIdle()
            return
        }
        val now = SystemClock.elapsedRealtime()
        val pb = PlaybackStateCompat.Builder()
        val skip = if (snap.queue.any { it.id != play.replyId() }) PlaybackStateCompat.ACTION_SKIP_TO_NEXT else 0L
        val title: String
        var subtitle: String
        val art: Bitmap
        when {
            rec is RecState.Starting -> {
                title = if (rec.input == MicInput.CAR) "Connecting car mic…" else "Starting…"
                subtitle = CodeService.targetLabel(rec.target)
                art = art(BLUE, R.drawable.ic_mic)
                pb.setState(PlaybackStateCompat.STATE_BUFFERING, 0, 0f)
                    .setActions(PlaybackStateCompat.ACTION_STOP)
                    .addCustomAction(finishAction)
            }
            rec is RecState.Active && rec.paused -> {
                title = "Paused · ${formatElapsed(rec.accumulatedMs)}"
                subtitle = CodeService.targetLabel(rec.target)
                art = art(AMBER, R.drawable.ic_mic)
                pb.setState(PlaybackStateCompat.STATE_PAUSED, rec.accumulatedMs, 0f)
                    .setActions(PlaybackStateCompat.ACTION_PLAY or PlaybackStateCompat.ACTION_PLAY_PAUSE or PlaybackStateCompat.ACTION_STOP)
                    .addCustomAction(finishAction)
            }
            rec is RecState.Active -> {
                title = "Listening… ${formatElapsed(rec.elapsedMs(now))}"
                subtitle = "${CodeService.targetLabel(rec.target)} · ${rec.input.label}"
                art = art(RED, R.drawable.ic_mic)
                pb.setState(PlaybackStateCompat.STATE_PLAYING, rec.elapsedMs(now), 1f)
                    .setActions(PlaybackStateCompat.ACTION_PAUSE or PlaybackStateCompat.ACTION_PLAY_PAUSE or PlaybackStateCompat.ACTION_STOP)
                    .addCustomAction(finishAction)
            }
            play is PlayState.Playing || play is PlayState.Paused -> {
                val r = play.replyOrNull()!!
                title = CodeState.session(r.sessionId)?.label ?: "Reply"
                subtitle = kindLabel(r.kind) + (r.text?.takeIf { it.isNotBlank() }?.let { " · $it" } ?: "")
                art = kindArt(r.kind)
                if (play is PlayState.Playing) {
                    pb.setState(PlaybackStateCompat.STATE_PLAYING, PlaybackStateCompat.PLAYBACK_POSITION_UNKNOWN, 1f)
                        .setActions(PlaybackStateCompat.ACTION_PAUSE or PlaybackStateCompat.ACTION_PLAY_PAUSE or PlaybackStateCompat.ACTION_STOP or skip)
                } else {
                    pb.setState(PlaybackStateCompat.STATE_PAUSED, PlaybackStateCompat.PLAYBACK_POSITION_UNKNOWN, 0f)
                        .setActions(PlaybackStateCompat.ACTION_PLAY or PlaybackStateCompat.ACTION_PLAY_PAUSE or PlaybackStateCompat.ACTION_STOP or skip)
                }
                pb.addCustomAction(talkAction)
                if (current != null) pb.addCustomAction(endAction)
            }
            rec is RecState.Finished -> {
                title = "Sent · ${formatElapsed(rec.elapsedMs)}"
                subtitle = if (rec.target == null) "Starting a new session" else "To ${CodeService.targetLabel(rec.target)}"
                art = art(GREEN, R.drawable.ic_finish)
                pb.setState(PlaybackStateCompat.STATE_STOPPED, 0, 0f)
                    .setActions(IDLE_ACTIONS or skip)
                    .addCustomAction(talkAction)
            }
            current != null -> {
                title = current.label
                subtitle = current.latestText?.takeIf { it.isNotBlank() } ?: current.statusLabel
                art = statusArt(current.status)
                pb.setState(PlaybackStateCompat.STATE_STOPPED, 0, 0f)
                    .setActions(IDLE_ACTIONS or skip)
                    .addCustomAction(talkAction)
                    .addCustomAction(endAction)
            }
            else -> {
                title = if (snap.queue.isEmpty()) "Car Code" else "${snap.queue.size} unheard"
                subtitle = if (snap.queue.isEmpty()) "Talk to start a new session" else "Skip to hear the next reply"
                art = art(GREY, R.drawable.ic_code)
                pb.setState(PlaybackStateCompat.STATE_STOPPED, 0, 0f)
                    .setActions(IDLE_ACTIONS or skip)
                    .addCustomAction(talkAction)
            }
        }
        // While recording or playing, an error must not replace the real state: Android Auto
        // hides the transport controls in STATE_ERROR. Show it as the subtitle instead.
        val busy = rec is RecState.Starting || rec is RecState.Active || play !is PlayState.Idle
        if (snap.error != null && busy) {
            subtitle = snap.error
        } else if (snap.error != null) {
            pb.setState(PlaybackStateCompat.STATE_ERROR, 0, 0f)
                .setErrorMessage(PlaybackStateCompat.ERROR_CODE_APP_ERROR, snap.error)
        }
        session.setPlaybackState(pb.build())
        session.setMetadata(
            MediaMetadataCompat.Builder()
                .putString(MediaMetadataCompat.METADATA_KEY_MEDIA_ID, MEDIA_ID)
                .putString(MediaMetadataCompat.METADATA_KEY_TITLE, title)
                .putString(MediaMetadataCompat.METADATA_KEY_DISPLAY_TITLE, title)
                .putString(MediaMetadataCompat.METADATA_KEY_ARTIST, subtitle)
                .putString(MediaMetadataCompat.METADATA_KEY_DISPLAY_SUBTITLE, subtitle)
                .putBitmap(MediaMetadataCompat.METADATA_KEY_ART, art)
                .putBitmap(MediaMetadataCompat.METADATA_KEY_ALBUM_ART, art)
                .putLong(MediaMetadataCompat.METADATA_KEY_DURATION, -1L)
                .build()
        )
    }

    private fun PlayState.replyOrNull(): Reply? = when (this) {
        PlayState.Idle -> null
        is PlayState.Playing -> reply
        is PlayState.Paused -> reply
    }

    private fun PlayState.replyId(): String? = replyOrNull()?.id

    // --- Callbacks from the car -------------------------------------------------------------

    private inner class Callback : MediaSessionCompat.Callback() {
        override fun onPlay() {
            val rec = CodeState.rec.value
            val paused = (rec is RecState.Active && rec.paused) || CodeState.playback.value is PlayState.Paused
            if (paused) send(CodeService.ACTION_RESUME)
            // Idle: ignored on purpose, see the class comment.
        }

        override fun onPause() = send(CodeService.ACTION_PAUSE)

        override fun onStop() = send(CodeService.ACTION_STOP)

        override fun onSkipToNext() = send(CodeService.ACTION_SKIP_NEXT)

        override fun onPlayFromMediaId(mediaId: String?, extras: Bundle?) {
            when {
                mediaId == NEW_ID -> send(CodeService.ACTION_NEW_SESSION)
                mediaId?.startsWith(SESSION_PREFIX) == true -> CodeService.send(
                    this@CarMediaService, CodeService.ACTION_PLAY_SESSION,
                    sessionId = mediaId.removePrefix(SESSION_PREFIX), recordIfEmpty = true,
                )
                mediaId?.startsWith(MESSAGE_PREFIX) == true -> CodeService.send(
                    this@CarMediaService, CodeService.ACTION_PLAY_MESSAGE,
                    messageId = mediaId.removePrefix(MESSAGE_PREFIX),
                )
            }
        }

        /** "Hey Google, play Car Code" is an explicit request, unlike a bare play(). */
        override fun onPlayFromSearch(query: String?, extras: Bundle?) = send(CodeService.ACTION_PLAY_NEXT_OR_TALK)

        override fun onCustomAction(action: String?, extras: Bundle?) {
            when (action) {
                CUSTOM_TALK -> send(CodeService.ACTION_TALK)
                CUSTOM_FINISH -> send(CodeService.ACTION_FINISH)
                CUSTOM_END -> send(CodeService.ACTION_END_SESSION)
            }
        }
    }

    private fun send(action: String) = CodeService.send(this, action)

    // --- Artwork ----------------------------------------------------------------------------

    private fun statusArt(status: String): Bitmap = when (status) {
        "starting" -> art(BLUE, R.drawable.ic_code)
        "working" -> art(AMBER, R.drawable.ic_code)
        "needs_answer" -> art(ORANGE, R.drawable.ic_talk)
        "done" -> art(GREEN, R.drawable.ic_finish)
        "error" -> art(DARK_RED, R.drawable.ic_end)
        else -> art(GREY, R.drawable.ic_code) // ending, ended
    }

    private fun kindArt(kind: String): Bitmap = when (kind) {
        KIND_QUESTION -> art(ORANGE, R.drawable.ic_play)
        KIND_FINAL -> art(GREEN, R.drawable.ic_play)
        KIND_ERROR -> art(DARK_RED, R.drawable.ic_play)
        KIND_PROGRESS -> art(AMBER, R.drawable.ic_play)
        else -> art(GREY, R.drawable.ic_play)
    }

    /** A coloured disc with a white glyph, rendered once per colour/glyph so the host sees the same bitmap. */
    private fun art(background: Long, icon: Int): Bitmap = artCache.getOrPut(background to icon) {
        val size = 320
        val bmp = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888)
        val canvas = Canvas(bmp)
        canvas.drawCircle(size / 2f, size / 2f, size / 2f, Paint(Paint.ANTI_ALIAS_FLAG).apply {
            color = background.toInt()
        })
        val inset = size / 4
        ContextCompat.getDrawable(this, icon)!!.mutate().apply {
            setTint(Color.WHITE)
            setBounds(inset, inset, size - inset, size - inset)
            draw(canvas)
        }
        bmp
    }

    /** A plain white glyph on a transparent background, for monochrome tab icons. */
    private fun glyph(resId: Int): Bitmap {
        val size = 96
        val bmp = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888)
        ContextCompat.getDrawable(this, resId)!!.mutate().apply {
            setTint(Color.WHITE)
            setBounds(0, 0, size, size)
            draw(Canvas(bmp))
        }
        return bmp
    }

    companion object {
        private const val ROOT_ID = "root"
        private const val ROOT_RECENT = "root-recent"
        private const val TAB_SESSIONS = "sessions"
        private const val TAB_UNHEARD = "unheard"
        private const val NEW_ID = "new"
        private const val SESSION_PREFIX = "s:"
        private const val MESSAGE_PREFIX = "m:"
        private const val MEDIA_ID = "sbcode"
        private const val CUSTOM_TALK = "io.github.charliejessop1.carcode.car.TALK"
        private const val CUSTOM_FINISH = "io.github.charliejessop1.carcode.car.FINISH"
        private const val CUSTOM_END = "io.github.charliejessop1.carcode.car.END_SESSION"
        private const val ERROR_VISIBLE_MS = 8_000L
        private const val GEARHEAD = "com.google.android.projection.gearhead"

        private const val BROWSABLE = MediaBrowserCompat.MediaItem.FLAG_BROWSABLE
        private const val PLAYABLE = MediaBrowserCompat.MediaItem.FLAG_PLAYABLE

        private const val CONTENT_STYLE_SUPPORTED = "android.media.browse.CONTENT_STYLE_SUPPORTED"
        private const val CONTENT_STYLE_BROWSABLE_HINT = "android.media.browse.CONTENT_STYLE_BROWSABLE_HINT"
        private const val CONTENT_STYLE_PLAYABLE_HINT = "android.media.browse.CONTENT_STYLE_PLAYABLE_HINT"
        private const val CONTENT_STYLE_LIST = 1

        private const val RED = 0xFFE53935
        private const val DARK_RED = 0xFFB71C1C
        private const val BLUE = 0xFF1E88E5
        private const val AMBER = 0xFFFFB300
        private const val ORANGE = 0xFFFB8C00
        private const val GREEN = 0xFF43A047
        private const val GREY = 0xFF616161

        private const val IDLE_ACTIONS =
            PlaybackStateCompat.ACTION_PLAY_FROM_MEDIA_ID or PlaybackStateCompat.ACTION_PLAY_FROM_SEARCH

        private val ALLOWED_PACKAGES = setOf(
            GEARHEAD,
            "com.google.android.googlequicksearchbox", // Google Assistant
            "com.google.android.carassistant",
            "com.google.android.apps.bard", // Gemini
            "com.android.bluetooth", // car's own Bluetooth browsing
        )
    }
}
