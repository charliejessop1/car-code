package io.github.charliejessop1.carcode

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.media.MediaPlayer
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.util.Log

/**
 * Plays downloaded replies (local MP3 files) with [MediaPlayer] and owns playback audio focus.
 * Lives inside [CodeService]; all calls and callbacks happen on the main thread.
 *
 * Focus: question and final replies ask for GAIN_TRANSIENT (other media pauses), progress pings
 * for GAIN_TRANSIENT_MAY_DUCK (other media may just get quieter). A transient loss (navigation
 * prompt, call) pauses and the matching gain resumes; a permanent loss (another media app
 * started) is reported through [Listener.onFocusLost], which ends listening mode.
 */
class ReplyPlayer(private val context: Context, private val listener: Listener) {

    interface Listener {
        fun onCompleted(reply: Reply)
        fun onFailed(reply: Reply)
        fun onFocusLost()
    }

    private val audioManager = context.getSystemService(AudioManager::class.java)
    private val mainHandler = Handler(Looper.getMainLooper())
    private val attrs = AudioAttributes.Builder()
        .setUsage(AudioAttributes.USAGE_MEDIA)
        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
        .build()

    private var player: MediaPlayer? = null
    private var reply: Reply? = null
    private var focusRequest: AudioFocusRequest? = null
    private var pausedByFocus = false

    // One listener instance for every request, so a new request replaces the old one rather
    // than making the old one lose focus.
    private val focusListener = AudioManager.OnAudioFocusChangeListener { change ->
        when (change) {
            AudioManager.AUDIOFOCUS_LOSS -> {
                pausedByFocus = false
                listener.onFocusLost()
            }
            AudioManager.AUDIOFOCUS_LOSS_TRANSIENT,
            AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK -> {
                val p = player
                if (p != null && p.isPlaying) {
                    p.pause()
                    pausedByFocus = true
                    reply?.let { CodeState.playback.value = PlayState.Paused(it) }
                }
            }
            AudioManager.AUDIOFOCUS_GAIN -> {
                if (pausedByFocus) {
                    pausedByFocus = false
                    player?.start()
                    reply?.let { CodeState.playback.value = PlayState.Playing(it) }
                }
            }
        }
    }

    /** Why [play] did or did not start. */
    enum class PlayResult {
        STARTED,

        /** Audio focus was refused (e.g. a call): the reply is fine, try again later. */
        NO_FOCUS,

        /** The file is missing or MediaPlayer could not prepare it: retrying will not help. */
        BAD_FILE,
    }

    /** Starts [next] from the beginning. */
    fun play(next: Reply): PlayResult {
        releasePlayer()
        if (!requestFocus(next.kind)) {
            Log.w(TAG, "Audio focus refused for ${next.id}")
            stop()
            return PlayResult.NO_FOCUS
        }
        val mp = MediaPlayer()
        try {
            mp.setAudioAttributes(attrs)
            mp.setWakeMode(context, PowerManager.PARTIAL_WAKE_LOCK)
            mp.setDataSource(next.file.absolutePath)
            mp.setOnCompletionListener { done(next, ok = true) }
            mp.setOnErrorListener { _, what, extra ->
                Log.w(TAG, "Playback error $what/$extra for ${next.id}")
                done(next, ok = false)
                true
            }
            mp.prepare()
            mp.start()
        } catch (e: Exception) {
            Log.e(TAG, "Could not play ${next.file}", e)
            mp.release()
            stop()
            return PlayResult.BAD_FILE
        }
        player = mp
        reply = next
        pausedByFocus = false
        CodeState.playback.value = PlayState.Playing(next)
        return PlayResult.STARTED
    }

    /** Pause on request: other media may continue meanwhile. */
    fun pause() {
        val p = player ?: return
        val r = reply ?: return
        if (p.isPlaying) p.pause()
        pausedByFocus = false
        abandonFocus()
        CodeState.playback.value = PlayState.Paused(r)
    }

    fun resume() {
        val p = player ?: return
        val r = reply ?: return
        if (p.isPlaying) return
        if (!requestFocus(r.kind)) return
        p.start()
        pausedByFocus = false
        CodeState.playback.value = PlayState.Playing(r)
    }

    /** Stops playback and gives up audio focus. The reply stays wherever the caller keeps it. */
    fun stop() {
        releasePlayer()
        abandonFocus()
        pausedByFocus = false
        CodeState.playback.value = PlayState.Idle
    }

    private fun done(finished: Reply, ok: Boolean) {
        if (reply?.id != finished.id) return
        // Keep focus: the listener usually starts the next reply straight away (same focus
        // listener, so no gap for other media to jump in) or calls stop().
        releasePlayer()
        if (ok) listener.onCompleted(finished) else listener.onFailed(finished)
    }

    private fun releasePlayer() {
        player?.let {
            it.setOnCompletionListener(null)
            it.setOnErrorListener(null)
            runCatching { it.stop() }
            it.release()
        }
        player = null
        reply = null
    }

    private fun requestFocus(kind: String): Boolean {
        val gain = if (kind == KIND_PROGRESS) AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK
        else AudioManager.AUDIOFOCUS_GAIN_TRANSIENT
        val req = AudioFocusRequest.Builder(gain)
            .setAudioAttributes(attrs)
            .setWillPauseWhenDucked(true) // speech is unintelligible ducked; pause instead
            .setOnAudioFocusChangeListener(focusListener, mainHandler)
            .build()
        val result = runCatching { audioManager.requestAudioFocus(req) }
            .getOrDefault(AudioManager.AUDIOFOCUS_REQUEST_FAILED)
        if (result != AudioManager.AUDIOFOCUS_REQUEST_GRANTED) return false
        focusRequest = req
        return true
    }

    private fun abandonFocus() {
        focusRequest?.let { runCatching { audioManager.abandonAudioFocusRequest(it) } }
        focusRequest = null
    }

    companion object {
        private const val TAG = "CCPlayer"
    }
}
