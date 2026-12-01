package io.github.charliejessop1.carcode

import androidx.compose.animation.animateColorAsState
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import kotlinx.coroutines.delay

/**
 * The phone screen. Deliberately modest: the car is the main surface. [onAction] takes a
 * [CodeService] action and an optional session id.
 */
@Composable
fun CodeScreen(onAction: (String, String?) -> Unit, onSettings: () -> Unit) {
    val rec by CodeState.rec.collectAsStateWithLifecycle()
    val playback by CodeState.playback.collectAsStateWithLifecycle()
    val sessions by CodeState.sessions.collectAsStateWithLifecycle()
    val currentId by CodeState.currentSessionId.collectAsStateWithLifecycle()
    val queue by CodeState.queue.collectAsStateWithLifecycle()
    val listening by CodeState.listening.collectAsStateWithLifecycle()
    val error by CodeState.error.collectAsStateWithLifecycle()
    val syncProblem by CodeState.syncProblem.collectAsStateWithLifecycle()
    val authFailed by Session.authFailed.collectAsStateWithLifecycle()

    val recording = rec is RecState.Active || rec is RecState.Starting
    val bg by animateColorAsState(if (recording) RecordingBg else Background, label = "bg")

    Column(Modifier.fillMaxSize().background(bg).safeDrawingPadding().padding(16.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text("Car Code", color = Color.White, fontSize = 22.sp, fontWeight = FontWeight.Black)
            Spacer(Modifier.weight(1f))
            if (authFailed || !Session.configured()) {
                TextButton(onClick = onSettings) { Text("Set up", color = Amber, fontSize = 16.sp) }
            } else {
                syncProblem?.let { Text(it, color = Amber, fontSize = 13.sp) }
                TextButton(onClick = onSettings) { Text("Settings", color = Color.Gray, fontSize = 14.sp) }
            }
        }
        if (listening) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text("Listening: replies play as they arrive", color = Green, fontSize = 14.sp, modifier = Modifier.weight(1f))
                TextButton(onClick = { CodeState.listening.value = false }) { Text("Stop", color = Color.Gray) }
            }
        }
        error?.let { Text(it, color = Red, fontSize = 14.sp) }
        Spacer(Modifier.height(8.dp))

        when (val r = rec) {
            is RecState.Starting, is RecState.Active -> RecordingPanel(r, onAction)
            else -> {
                playback.replyOrNullForUi()?.let { PlaybackPanel(it, playback is PlayState.Playing, queue.size, onAction) }
                if (r is RecState.Finished) {
                    UploadStatus(r.fileName)
                    Spacer(Modifier.height(8.dp))
                }
                BigButton("NEW SESSION", Red, { onAction(CodeService.ACTION_NEW_SESSION, null) })
                Spacer(Modifier.height(8.dp))
                MicChip()
            }
        }
        Spacer(Modifier.height(12.dp))

        if (sessions.isEmpty()) {
            Text("No active sessions", color = Color.Gray, fontSize = 15.sp)
        }
        LazyColumn(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            items(sessions, key = { it.id }) { s ->
                SessionRow(
                    session = s,
                    isCurrent = s.id == currentId,
                    unheard = queue.count { it.sessionId == s.id },
                    onSelect = { CodeState.selectSession(s.id) },
                    onTalk = { onAction(CodeService.ACTION_TALK, s.id) },
                    onPlay = { onAction(CodeService.ACTION_PLAY_SESSION, s.id) },
                    onEnd = { onAction(CodeService.ACTION_END_SESSION, s.id) },
                )
            }
        }
    }
}

private fun PlayState.replyOrNullForUi(): Reply? = when (this) {
    PlayState.Idle -> null
    is PlayState.Playing -> reply
    is PlayState.Paused -> reply
}

@Composable
private fun RecordingPanel(state: RecState, onAction: (String, String?) -> Unit) {
    val target = when (state) {
        is RecState.Starting -> state.target
        is RecState.Active -> state.target
        else -> null
    }
    Column(Modifier.fillMaxWidth(), horizontalAlignment = Alignment.CenterHorizontally) {
        Text(
            formatElapsed(elapsedOf(state)), color = Color.White, fontSize = 72.sp,
            fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold,
        )
        RecLabel(state)
        Text(CodeService.targetLabel(target), color = Color.LightGray, fontSize = 16.sp)
        Spacer(Modifier.height(12.dp))
        if (state is RecState.Active) {
            if (state.paused) BigButton("RESUME", Red, { onAction(CodeService.ACTION_RESUME, null) }, height = 72)
            else BigButton("PAUSE", Amber, { onAction(CodeService.ACTION_PAUSE, null) }, textColor = Color.Black, height = 72)
            Spacer(Modifier.height(8.dp))
            BigButton("SEND", Green, { onAction(CodeService.ACTION_FINISH, null) })
        } else {
            BigButton("CANCEL", Color.DarkGray, { onAction(CodeService.ACTION_FINISH, null) })
        }
    }
}

@Composable
private fun PlaybackPanel(reply: Reply, playing: Boolean, queued: Int, onAction: (String, String?) -> Unit) {
    Column(Modifier.fillMaxWidth().background(CurrentBg).padding(12.dp)) {
        Text(
            "${kindLabel(reply.kind)} · ${CodeState.session(reply.sessionId)?.label ?: "Session"}",
            color = Color.White, fontWeight = FontWeight.Bold, maxLines = 1, overflow = TextOverflow.Ellipsis,
        )
        reply.text?.let { Text(it, color = Color.LightGray, fontSize = 14.sp, maxLines = 4, overflow = TextOverflow.Ellipsis) }
        Row(horizontalArrangement = Arrangement.spacedBy(4.dp)) {
            if (playing) TextButton(onClick = { onAction(CodeService.ACTION_PAUSE, null) }) { Text("Pause", color = Amber) }
            else TextButton(onClick = { onAction(CodeService.ACTION_RESUME, null) }) { Text("Resume", color = Green) }
            if (queued > 1) TextButton(onClick = { onAction(CodeService.ACTION_SKIP_NEXT, null) }) { Text("Skip", color = Color.White) }
            TextButton(onClick = { onAction(CodeService.ACTION_STOP, null) }) { Text("Stop", color = Color.Gray) }
        }
    }
    Spacer(Modifier.height(8.dp))
}

/** Elapsed time for display, re-read several times a second while recording. */
@Composable
private fun elapsedOf(state: RecState): Long {
    var now by remember { mutableLongStateOf(android.os.SystemClock.elapsedRealtime()) }
    LaunchedEffect(state) {
        while (state is RecState.Active && !state.paused) {
            now = android.os.SystemClock.elapsedRealtime()
            delay(200)
        }
    }
    return when (state) {
        is RecState.Active -> state.elapsedMs(maxOf(now, state.segmentStart ?: now))
        is RecState.Finished -> state.elapsedMs
        else -> 0L
    }
}
