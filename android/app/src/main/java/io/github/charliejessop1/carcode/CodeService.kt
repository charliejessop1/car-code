package io.github.charliejessop1.carcode

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.media.MediaRecorder
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File

/**
 * The foreground service behind everything: it records voice prompts (ogg/opus, car mic over
 * Bluetooth hands-free when available), runs the updates loop ([ReplySync]) and plays replies
 * ([ReplyPlayer]). Controlled via intents with the ACTION_* constants, from the phone UI and
 * from [io.github.charliejessop1.carcode.car.CarMediaService].
 *
 * Standby: Android only lets a foreground service use the microphone if it was started while
 * the app was visible. A recording started from the car screen happens with the app in the
 * background, so [MainActivity] "arms" the service (ACTION_ARM) whenever it is shown and the
 * service then stays in the foreground with a quiet notification, polling for replies.
 *
 * Listening mode ([CodeState.listening]) is switched on by Play, Talk or a session item and off
 * by a permanent audio-focus loss. In it, new replies play by themselves; outside it they become
 * notifications ([Notifier]).
 */
class CodeService : Service(), ReplyPlayer.Listener {

    private val scope = CoroutineScope(Dispatchers.Main.immediate + SupervisorJob())
    private val audioManager by lazy { getSystemService(AudioManager::class.java) }
    private lateinit var player: ReplyPlayer
    private lateinit var sync: ReplySync

    private var recorder: MediaRecorder? = null
    private var file: File? = null
    private var startJob: Job? = null
    private var finishedJob: Job? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var recFocus: AudioFocusRequest? = null
    private var inForeground = false
    private var micForeground = false
    private var carMicOpen = false
    private var destroying = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        player = ReplyPlayer(this, this)
        sync = ReplySync(this, ::onReply, ::onUnplayable)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val action = intent?.action
        if (action == null) {
            restartedBySystem()
            return START_NOT_STICKY
        }
        if (action == ACTION_DISARM) {
            disarm()
            return START_NOT_STICKY
        }
        // Every other action needs the foreground (we may have been started for it).
        if (!inForeground && !enterForeground(standbyNotification())) return START_NOT_STICKY

        val sessionId = intent.getStringExtra(EXTRA_SESSION_ID)
        when (action) {
            ACTION_ARM -> arm()
            ACTION_SYNC -> sync.restart(scope)
            ACTION_NEW_SESSION -> {
                CodeState.listening.value = true
                startRecording(null)
            }
            ACTION_TALK -> {
                CodeState.listening.value = true
                if (sessionId != null) CodeState.selectSession(sessionId)
                // Without a named session: a new session still uploading, else the current one.
                startRecording(sessionId ?: CodeState.talkTarget())
            }
            ACTION_FINISH -> finishRecording()
            ACTION_PAUSE -> pause()
            ACTION_RESUME -> resume()
            ACTION_STOP -> stop()
            ACTION_PLAY_SESSION -> sessionId?.let {
                playSession(it, intent.getBooleanExtra(EXTRA_RECORD_IF_EMPTY, false))
            }
            ACTION_PLAY_MESSAGE -> intent.getStringExtra(EXTRA_MESSAGE_ID)?.let { playMessage(it) }
            ACTION_SKIP_NEXT -> skipNext()
            ACTION_PLAY_NEXT_OR_TALK -> {
                CodeState.listening.value = true
                if (!playNext()) startRecording(CodeState.talkTarget())
            }
            ACTION_END_SESSION -> (sessionId ?: CodeState.currentSessionId.value)?.let { endSession(it) }
        }
        return if (inForeground) START_STICKY else START_NOT_STICKY
    }

    // --- Arming -------------------------------------------------------------------------------

    private fun arm() {
        // Sent from MainActivity.onResume, i.e. while visible: the moment to (re)gain the
        // microphone type if we went into the foreground without it.
        if (!micForeground && hasRecordPermission(this)) {
            startForegroundTyped(currentNotification(), withMic = true)
        }
        sync.start(scope)
    }

    private fun disarm() {
        if (recorder != null || CodeState.rec.value is RecState.Starting) return
        player.stop()
        sync.stop()
        stopSelfCleanly()
    }

    /**
     * After the process was killed while armed, the system restarts us in the background, where
     * the microphone can no longer be granted. Ask the user to re-arm with a tap instead.
     */
    private fun restartedBySystem() {
        if (inForeground) return
        postArmPrompt(this)
        stopSelf()
    }

    /** Puts the service in the foreground, or updates its notification if it already is. */
    private fun enterForeground(n: Notification): Boolean {
        if (inForeground) {
            getSystemService(NotificationManager::class.java).notify(NOTIFICATION_ID, n)
            return true
        }
        // With the microphone type when allowed (app visible); otherwise playback only, so
        // replies still work and recording asks for a tap on the phone.
        val ok = (hasRecordPermission(this) && startForegroundTyped(n, withMic = true)) ||
            startForegroundTyped(n, withMic = false)
        if (!ok) {
            CodeState.setError(ERROR_NOT_ARMED)
            postArmPrompt(this)
            stopSelf()
            return false
        }
        inForeground = true
        CodeState.armed.value = true
        getSystemService(NotificationManager::class.java).cancel(ARM_PROMPT_ID)
        sync.start(scope)
        return true
    }

    private fun startForegroundTyped(n: Notification, withMic: Boolean): Boolean = try {
        val type = if (withMic && Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE or ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
        } else {
            ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
        }
        startForeground(NOTIFICATION_ID, n, type)
        // Before Android 11 there is no while-in-use rule for the microphone.
        micForeground = withMic || Build.VERSION.SDK_INT < Build.VERSION_CODES.R
        true
    } catch (e: Exception) {
        // SecurityException / ForegroundServiceStartNotAllowedException: in the background.
        Log.w(TAG, "Could not enter the foreground (mic=$withMic)", e)
        false
    }

    // --- Recording ----------------------------------------------------------------------------

    private fun isRecording(): Boolean = CodeState.rec.value.let { it is RecState.Active || it is RecState.Starting }

    /**
     * Records a prompt for [target]: a session id, [UploadWorker.PENDING_NEW_PREFIX] + file name
     * for a new session still being created, or null for a new session.
     */
    private fun startRecording(target: String?) {
        if (isRecording()) return
        if (!hasRecordPermission(this)) {
            CodeState.setError(ERROR_NO_PERMISSION)
            return
        }
        if (!micForeground) {
            CodeState.setError(ERROR_NOT_ARMED)
            postArmPrompt(this)
            return
        }
        finishedJob?.cancel()
        // Talking over a reply stops it; it stays in the queue to hear later.
        player.stop()
        val out = Storage.newRecordingFile(this, target)
        val name = out.name.removeSuffix(".recording")
        val wantCar = !MicRouting.preferPhone(this) && MicRouting.handsFreeInput(audioManager) != null
        val starting = RecState.Starting(name, if (wantCar) MicInput.CAR else MicInput.PHONE, target)
        file = out
        CodeState.setRec(starting)
        updateNotification()

        startJob = scope.launch {
            var input = starting.input
            if (input == MicInput.CAR) {
                carMicOpen = MicRouting.open(this@CodeService, audioManager)
                if (!carMicOpen) input = MicInput.PHONE
            }
            if (CodeState.rec.value != starting) {
                // Finished (or disarmed) while the car mic was connecting.
                releaseCarMic()
                return@launch
            }
            var device = if (input == MicInput.CAR) MicRouting.handsFreeInput(audioManager) else null
            var rec = openRecorder(out, device)
            if (rec == null && device != null) {
                Log.w(TAG, "Car mic failed; falling back to the phone mic")
                releaseCarMic()
                device = null
                input = MicInput.PHONE
                rec = openRecorder(out, null)
            }
            if (rec == null) {
                out.delete()
                Storage.forgetTarget(this@CodeService, name)
                file = null
                CodeState.setRec(RecState.Idle)
                CodeState.setError("Could not start recording")
                afterRecording()
                return@launch
            }
            recorder = rec
            requestRecordingFocus()
            acquireWakeLock()
            CodeState.setRec(RecState.Active(name, 0L, SystemClock.elapsedRealtime(), input, target))
            updateNotification()
        }
    }

    private fun openRecorder(out: File, device: AudioDeviceInfo?): MediaRecorder? {
        val rec = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            MediaRecorder(this)
        } else {
            @Suppress("DEPRECATION") MediaRecorder()
        }
        return try {
            rec.setAudioSource(
                if (device != null) MediaRecorder.AudioSource.VOICE_COMMUNICATION
                else MediaRecorder.AudioSource.MIC
            )
            rec.setOutputFormat(MediaRecorder.OutputFormat.OGG)
            rec.setAudioEncoder(MediaRecorder.AudioEncoder.OPUS)
            rec.setAudioChannels(1)
            rec.setAudioSamplingRate(16_000)
            rec.setAudioEncodingBitRate(24_000)
            rec.setOutputFile(out)
            if (device != null) rec.setPreferredDevice(device)
            rec.prepare()
            rec.start()
            rec
        } catch (e: Exception) {
            Log.e(TAG, "Failed to start recording (device=${device?.type})", e)
            rec.release()
            null
        }
    }

    private fun finishRecording() {
        startJob?.cancel()
        startJob = null
        val state = CodeState.rec.value
        if (state !is RecState.Active && state !is RecState.Starting) return
        val rec = recorder
        val part = file
        recorder = null
        file = null
        if (rec != null) {
            try {
                rec.stop()
            } catch (e: RuntimeException) {
                // Thrown when almost nothing was recorded; keep whatever reached the file.
                Log.w(TAG, "stop() failed", e)
            }
            rec.release()
        }
        releaseCarMic()
        abandonRecordingFocus()
        wakeLock?.let { if (it.isHeld) it.release() }
        wakeLock = null

        val finalName = if (rec != null) part?.let { Storage.finalize(this, it) } else {
            part?.let {
                it.delete()
                Storage.forgetTarget(this, it.name.removeSuffix(".recording"))
            }
            null
        }
        if (finalName != null && state is RecState.Active) {
            val done = RecState.Finished(finalName, state.elapsedMs(), state.target)
            CodeState.setRec(done)
            finishedJob = scope.launch {
                delay(FINISHED_VISIBLE_MS)
                if (CodeState.rec.value == done) CodeState.setRec(RecState.Idle)
            }
        } else {
            CodeState.setRec(RecState.Idle)
        }
        afterRecording()
    }

    /**
     * Back to standby if armed, otherwise shut down. In listening mode, replies that arrived
     * while recording (or the one the recording talked over) play now.
     */
    private fun afterRecording() {
        if (!inForeground) {
            stopSelfCleanly()
            return
        }
        if (!destroying && CodeState.listening.value && CodeState.playback.value == PlayState.Idle) playNext()
        updateNotification()
    }

    // --- Transport: pause / resume / stop apply to whatever is going on -----------------------

    private fun pause() {
        val state = CodeState.rec.value
        if (state is RecState.Active) {
            if (state.paused) return
            recorder?.pause()
            CodeState.setRec(state.copy(accumulatedMs = state.elapsedMs(), segmentStart = null))
            updateNotification()
        } else if (CodeState.playback.value is PlayState.Playing) {
            player.pause()
            updateNotification()
        }
    }

    private fun resume() {
        val state = CodeState.rec.value
        if (state is RecState.Active) {
            if (!state.paused) return
            recorder?.resume()
            CodeState.setRec(state.copy(segmentStart = SystemClock.elapsedRealtime()))
            updateNotification()
        } else if (CodeState.playback.value is PlayState.Paused) {
            CodeState.listening.value = true
            player.resume()
            updateNotification()
        }
    }

    private fun stop() {
        if (isRecording()) {
            finishRecording()
        } else if (CodeState.playback.value != PlayState.Idle) {
            CodeState.listening.value = false
            player.stop()
            updateNotification()
        }
    }

    // --- Replies ------------------------------------------------------------------------------

    private fun onReply(reply: Reply, announce: Boolean) {
        CodeState.enqueue(reply)
        if (!announce) return
        if (CodeState.listening.value) {
            if (CodeState.playback.value == PlayState.Idle && !isRecording()) playNext()
            // Otherwise it waits in the queue and plays after the current reply.
        } else {
            Notifier.notifyReply(this, reply.sessionId, reply.kind, reply.text)
        }
    }

    private fun onUnplayable(m: CodingMessage) {
        Notifier.notifyReply(this, m.sessionId, m.kind, m.text)
    }

    /**
     * Starts [reply]. When focus is refused it stays queued for later; when its file is missing
     * or unplayable it is discarded (see [discardUnheard]) so it cannot block the queue.
     */
    private fun playReply(reply: Reply): Boolean {
        if (isRecording()) return false
        return when (player.play(reply)) {
            ReplyPlayer.PlayResult.STARTED -> {
                Notifier.cancel(this, reply.sessionId)
                updateNotification()
                true
            }
            ReplyPlayer.PlayResult.NO_FOCUS -> {
                CodeState.setError("Could not play the reply")
                false
            }
            ReplyPlayer.PlayResult.BAD_FILE -> {
                discardUnheard(reply)
                CodeState.setError("Could not play the reply")
                false
            }
        }
    }

    /**
     * Plays the oldest unheard reply, passing over any whose file will not play. False when there
     * is none, or it could not start (recording, or focus refused).
     */
    private fun playNext(): Boolean {
        while (true) {
            val next = CodeState.queue.value.firstOrNull() ?: return false
            if (playReply(next)) return true
            // Still at the head: kept on purpose (recording, focus refused). Otherwise it was
            // discarded, so try the one after it.
            if (CodeState.queue.value.firstOrNull()?.id == next.id) return false
        }
    }

    /**
     * Drops [reply] from the queue without marking it heard, deletes its file, and lets
     * [ReplySync] fetch it again on a later delivery or resync.
     */
    private fun discardUnheard(reply: Reply) {
        CodeState.dropFromQueue { it.id == reply.id }
        reply.file.delete()
        sync.forget(reply.id)
    }

    private fun playSession(id: String, recordIfEmpty: Boolean) {
        CodeState.selectSession(id)
        CodeState.listening.value = true
        while (true) {
            val next = CodeState.queue.value.firstOrNull { it.sessionId == id } ?: break
            if (playReply(next)) return
            // Kept (focus refused, recording): stop here. Discarded (bad file): try the next.
            if (CodeState.queue.value.any { it.id == next.id }) return
        }
        // Nothing unheard: replay the newest reply, if the session has one with audio.
        scope.launch {
            val latest = runCatching { latestReply(id) }
            latest.exceptionOrNull()?.let { e ->
                Log.w(TAG, "Could not load session $id", e)
                if (e is AuthRequiredException) Session.markAuthFailed()
                CodeState.setError("Could not load the session")
                return@launch
            }
            val reply = latest.getOrNull()
            when {
                reply != null -> playReply(reply)
                recordIfEmpty -> startRecording(id)
                else -> CodeState.setError("Nothing to play yet")
            }
        }
    }

    private suspend fun latestReply(sessionId: String): Reply? {
        val (session, messages) = withContext(Dispatchers.IO) { Api.getSession(sessionId) }
        CodeState.mergeSessions(listOf(session), replaceAll = false)
        val m = messages.lastOrNull { it.isPlayableReply && it.audioUrl != null } ?: return null
        val f = Storage.replyFile(this, m.id)
        if (!f.exists()) withContext(Dispatchers.IO) { Api.download(m.audioUrl!!, f) }
        return Reply(m.id, m.sessionId, m.kind, m.text, f, m.createdAt, replay = m.heardAt != null)
    }

    private fun playMessage(id: String) {
        val reply = CodeState.queue.value.firstOrNull { it.id == id }
        if (reply == null) {
            CodeState.setError("Already heard")
            return
        }
        CodeState.selectSession(reply.sessionId)
        CodeState.listening.value = true
        playReply(reply)
    }

    /**
     * Skips to the next unheard reply. The skipped one leaves the queue without being marked
     * heard, so it stays unheard on the server (and returns after the next resync).
     */
    private fun skipNext() {
        CodeState.listening.value = true
        val playing = CodeState.playback.value.reply
        if (playing != null) discardUnheard(playing)
        if (!playNext()) {
            player.stop()
            updateNotification()
            if (playing == null) CodeState.setError("Nothing unheard")
        }
    }

    override fun onCompleted(reply: Reply) {
        CodeState.dropFromQueue { it.id == reply.id }
        if (reply.replay) reply.file.delete()
        if (reply.needsHeard) {
            scope.launch(Dispatchers.IO) {
                runCatching { Api.markHeard(reply.id) }
                    .onFailure { Log.w(TAG, "Could not mark ${reply.id} heard", it) }
            }
        }
        continueAfter()
    }

    override fun onFailed(reply: Reply) {
        discardUnheard(reply)
        CodeState.setError("Could not play the reply")
        continueAfter()
    }

    private fun continueAfter() {
        if (CodeState.listening.value && !isRecording() && playNext()) return
        player.stop()
        updateNotification()
    }

    override fun onFocusLost() {
        // Another media app took over: leave listening mode; new replies become notifications.
        CodeState.listening.value = false
        player.stop()
        updateNotification()
    }

    private fun endSession(id: String) {
        scope.launch {
            try {
                withContext(Dispatchers.IO) { Api.endSession(id) }
                CodeState.session(id)?.let {
                    CodeState.mergeSessions(listOf(it.copy(status = STATUS_ENDING)), replaceAll = false)
                }
                if (CodeState.currentSessionId.value == id) CodeState.setCurrent(null)
            } catch (e: Exception) {
                Log.w(TAG, "Could not end session $id", e)
                if (e is AuthRequiredException) Session.markAuthFailed()
                CodeState.setError("Could not end the session")
            }
        }
    }

    // --- Lifecycle ----------------------------------------------------------------------------

    private fun stopSelfCleanly() {
        wakeLock?.let { if (it.isHeld) it.release() }
        wakeLock = null
        inForeground = false
        micForeground = false
        CodeState.armed.value = false
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        // If the system tears us down mid-recording, finalize so the audio isn't stranded.
        destroying = true
        if (isRecording()) finishRecording()
        player.stop()
        sync.stop()
        scope.cancel()
        inForeground = false
        CodeState.armed.value = false
        super.onDestroy()
    }

    // --- Audio routing, focus, wake lock ------------------------------------------------------

    private fun releaseCarMic() {
        if (!carMicOpen) return
        carMicOpen = false
        MicRouting.close(audioManager)
    }

    /** Pauses the car's media while recording so it isn't picked up; never stops on focus loss. */
    private fun requestRecordingFocus() {
        val attrs = AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
            .build()
        val req = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT)
            .setAudioAttributes(attrs)
            .setOnAudioFocusChangeListener { /* keep recording whatever happens to focus */ }
            .build()
        runCatching { audioManager.requestAudioFocus(req) }
        recFocus = req
    }

    private fun abandonRecordingFocus() {
        recFocus?.let { runCatching { audioManager.abandonAudioFocusRequest(it) } }
        recFocus = null
    }

    private fun acquireWakeLock() {
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "sbcode:recording").apply {
            setReferenceCounted(false)
            acquire(2 * 60 * 60 * 1000L)
        }
    }

    // --- Notifications ------------------------------------------------------------------------

    private fun updateNotification() {
        if (inForeground) {
            getSystemService(NotificationManager::class.java).notify(NOTIFICATION_ID, currentNotification())
        }
    }

    private fun currentNotification(): Notification {
        val state = CodeState.rec.value
        return if (state is RecState.Active || state is RecState.Starting) recordingNotification(state)
        else standbyNotification()
    }

    private fun builder(channel: String, name: String, importance: Int): Notification.Builder {
        val nm = getSystemService(NotificationManager::class.java)
        if (nm.getNotificationChannel(channel) == null) {
            nm.createNotificationChannel(NotificationChannel(channel, name, importance))
        }
        val open = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE
        )
        return Notification.Builder(this, channel)
            .setSmallIcon(R.drawable.ic_code)
            .setContentIntent(open)
            .setCategory(Notification.CATEGORY_SERVICE)
    }

    /**
     * The quietest notification Android allows for a foreground service: silent, and since
     * Android 13 the user can swipe it away without stopping the service.
     */
    private fun standbyNotification(): Notification {
        val playing = CodeState.playback.value.reply
        val title = if (playing != null) "Playing · ${CodeState.session(playing.sessionId)?.label ?: "reply"}"
        else "Ready for the car"
        val text = when {
            playing != null -> playing.text ?: kindLabel(playing.kind)
            CodeState.listening.value -> "Listening: replies play as they arrive"
            else -> "Replies arrive as notifications"
        }
        return builder(CHANNEL_STANDBY, "Ready for the car", NotificationManager.IMPORTANCE_LOW)
            .setContentTitle(title)
            .setContentText(text)
            .setOnlyAlertOnce(true)
            .setOngoing(true)
            .addAction(action("Stop", ACTION_DISARM))
            .build()
    }

    private fun recordingNotification(state: RecState): Notification {
        val builder = builder(CHANNEL_RECORDING, "Recording", NotificationManager.IMPORTANCE_LOW)
            .setOngoing(true)
        when (state) {
            is RecState.Starting -> builder
                .setContentTitle(if (state.input == MicInput.CAR) "Connecting car mic…" else "Starting…")
            is RecState.Active -> if (state.paused) {
                builder.setContentTitle("Paused · ${formatElapsed(state.accumulatedMs)}")
                    .setUsesChronometer(false)
                    .addAction(action("Resume", ACTION_RESUME))
            } else {
                // Let the system tick the timer; `when` is wall-clock time the chronometer counts from.
                builder.setContentTitle("Listening · ${targetLabel(state.target)}")
                    .setContentText(state.input.label)
                    .setUsesChronometer(true)
                    .setShowWhen(true)
                    .setWhen(System.currentTimeMillis() - state.elapsedMs())
                    .addAction(action("Pause", ACTION_PAUSE))
            }
            else -> builder
        }
        return builder.addAction(action("Send", ACTION_FINISH)).build()
    }

    private fun action(title: String, action: String): Notification.Action {
        val pi = PendingIntent.getService(
            this, action.hashCode(), intent(this, action), PendingIntent.FLAG_IMMUTABLE
        )
        return Notification.Action.Builder(null, title, pi).build()
    }

    companion object {
        private const val TAG = "CCCode"
        private const val CHANNEL_RECORDING = "recording"
        private const val CHANNEL_STANDBY = "standby"
        private const val CHANNEL_CAR = "car"
        private const val NOTIFICATION_ID = 1
        private const val ARM_PROMPT_ID = 2
        private const val FINISHED_VISIBLE_MS = 15_000L

        private const val P = "io.github.charliejessop1.carcode."
        const val ACTION_ARM = P + "ARM"
        const val ACTION_DISARM = P + "DISARM"
        const val ACTION_SYNC = P + "SYNC"
        const val ACTION_NEW_SESSION = P + "NEW_SESSION"
        const val ACTION_TALK = P + "TALK"
        const val ACTION_FINISH = P + "FINISH"
        const val ACTION_PAUSE = P + "PAUSE"
        const val ACTION_RESUME = P + "RESUME"
        const val ACTION_STOP = P + "STOP"
        const val ACTION_PLAY_SESSION = P + "PLAY_SESSION"
        const val ACTION_PLAY_MESSAGE = P + "PLAY_MESSAGE"
        const val ACTION_SKIP_NEXT = P + "SKIP_NEXT"
        const val ACTION_PLAY_NEXT_OR_TALK = P + "PLAY_NEXT_OR_TALK"
        const val ACTION_END_SESSION = P + "END_SESSION"

        const val EXTRA_SESSION_ID = "session_id"
        const val EXTRA_MESSAGE_ID = "message_id"
        const val EXTRA_RECORD_IF_EMPTY = "record_if_empty"

        const val ERROR_NOT_ARMED = "Open Car Code on your phone once to enable the car"
        const val ERROR_NO_PERMISSION = "Open Car Code on your phone and allow the microphone"

        fun targetLabel(target: String?): String = when {
            target == null -> "New session"
            target.startsWith(UploadWorker.PENDING_NEW_PREFIX) -> "New session"
            else -> CodeState.session(target)?.label ?: "Session"
        }

        fun intent(context: Context, action: String) =
            Intent(context, CodeService::class.java).setAction(action)

        fun send(
            context: Context,
            action: String,
            sessionId: String? = null,
            messageId: String? = null,
            recordIfEmpty: Boolean = false,
        ) {
            val i = intent(context, action).apply {
                sessionId?.let { putExtra(EXTRA_SESSION_ID, it) }
                messageId?.let { putExtra(EXTRA_MESSAGE_ID, it) }
                putExtra(EXTRA_RECORD_IF_EMPTY, recordIfEmpty)
            }
            if (!CodeState.armed.value && action in PASSIVE_ACTIONS) return
            runCatching {
                if (CodeState.armed.value) context.startService(i) else context.startForegroundService(i)
            }.onFailure {
                Log.w(TAG, "Could not send $action", it)
                CodeState.setError(ERROR_NOT_ARMED)
                postArmPrompt(context)
            }
        }

        /** Actions that mean nothing unless the service is already running. */
        private val PASSIVE_ACTIONS = setOf(ACTION_DISARM, ACTION_PAUSE, ACTION_STOP, ACTION_FINISH, ACTION_SYNC)

        fun hasRecordPermission(context: Context): Boolean =
            ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) ==
                PackageManager.PERMISSION_GRANTED

        /** A tappable notification; a tap counts as user interaction, so arming is allowed. */
        fun postArmPrompt(context: Context) {
            val nm = context.getSystemService(NotificationManager::class.java)
            if (nm.getNotificationChannel(CHANNEL_CAR) == null) {
                nm.createNotificationChannel(
                    NotificationChannel(CHANNEL_CAR, "Car", NotificationManager.IMPORTANCE_LOW)
                )
            }
            val arm = PendingIntent.getForegroundService(
                context, ACTION_ARM.hashCode(), intent(context, ACTION_ARM), PendingIntent.FLAG_IMMUTABLE
            )
            val n = Notification.Builder(context, CHANNEL_CAR)
                .setSmallIcon(R.drawable.ic_code)
                .setContentTitle("Enable Car Code in the car")
                .setContentText("Tap so Car Code can record and play while in the background")
                .setContentIntent(arm)
                .setAutoCancel(true)
                .setOnlyAlertOnce(true)
                .build()
            nm.notify(ARM_PROMPT_ID, n)
        }
    }
}
