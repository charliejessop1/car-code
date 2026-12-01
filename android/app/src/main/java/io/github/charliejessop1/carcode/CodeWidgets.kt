package io.github.charliejessop1.carcode

import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioManager
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FilterChipDefaults
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.work.WorkInfo
import androidx.work.WorkManager
import kotlinx.coroutines.flow.flowOf

val Background = Color(0xFF111111)
val RecordingBg = Color(0xFF4A0E0E)
val CardBg = Color(0xFF1C1C1C)
val CurrentBg = Color(0xFF1A2633)
val Red = Color(0xFFE53935)
val Amber = Color(0xFFFFB300)
val Green = Color(0xFF43A047)
val Blue = Color(0xFF1E88E5)

fun statusColor(status: String): Color = when (status) {
    "starting" -> Blue
    "working" -> Amber
    "needs_answer" -> Color(0xFFFB8C00)
    "done" -> Green
    "error" -> Color(0xFFB71C1C)
    else -> Color.DarkGray
}

@Composable
fun RecLabel(state: RecState) {
    val pulse by rememberInfiniteTransition(label = "pulse").animateFloat(
        initialValue = 1f,
        targetValue = 0.3f,
        animationSpec = infiniteRepeatable(tween(700), RepeatMode.Reverse),
        label = "pulse",
    )
    val (text, color, alpha) = when (state) {
        RecState.Idle -> Triple("READY", Color.Gray, 1f)
        is RecState.Starting ->
            Triple(if (state.input == MicInput.CAR) "CONNECTING CAR MIC…" else "STARTING…", Amber, pulse)
        is RecState.Active ->
            if (state.paused) Triple("PAUSED", Amber, 1f)
            else Triple("● LISTENING · ${state.input.label.uppercase()}", Red, pulse)
        is RecState.Finished -> Triple("SENT", Green, 1f)
    }
    Text(
        text, color = color, fontSize = 24.sp, fontWeight = FontWeight.Black,
        textAlign = TextAlign.Center, modifier = Modifier.alpha(alpha),
    )
}

@Composable
fun StatusChip(status: String) {
    Box(
        Modifier.background(statusColor(status), RoundedCornerShape(50)).padding(horizontal = 10.dp, vertical = 4.dp)
    ) {
        Text(statusLabel(status), color = Color.White, fontSize = 12.sp, fontWeight = FontWeight.Bold)
    }
}

@Composable
fun SessionRow(
    session: CodingSession,
    isCurrent: Boolean,
    unheard: Int,
    onSelect: () -> Unit,
    onTalk: () -> Unit,
    onPlay: () -> Unit,
    onEnd: () -> Unit,
) {
    Column(
        Modifier.fillMaxWidth()
            .background(if (isCurrent) CurrentBg else CardBg, RoundedCornerShape(12.dp))
            .clickable(onClick = onSelect)
            .padding(12.dp),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text(
                session.label, color = Color.White, fontSize = 17.sp, fontWeight = FontWeight.Bold,
                maxLines = 2, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f),
            )
            Spacer(Modifier.width(8.dp))
            StatusChip(session.status)
        }
        session.latestText?.takeIf { it.isNotBlank() }?.let {
            Spacer(Modifier.height(4.dp))
            Text(it, color = Color.LightGray, fontSize = 14.sp, maxLines = 3, overflow = TextOverflow.Ellipsis)
        }
        if (unheard > 0) {
            Spacer(Modifier.height(4.dp))
            Text("$unheard unheard", color = Amber, fontSize = 13.sp)
        }
        Spacer(Modifier.height(8.dp))
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
            Button(onClick = onTalk, colors = ButtonDefaults.buttonColors(containerColor = Red)) { Text("Talk") }
            Button(onClick = onPlay, colors = ButtonDefaults.buttonColors(containerColor = Blue)) { Text("Play latest") }
            Spacer(Modifier.weight(1f))
            if (session.status != "ending") TextButton(onClick = onEnd) { Text("End", color = Color.Gray) }
        }
    }
}

/** Car (Bluetooth hands-free) vs phone microphone. Only shown while such a device is connected. */
@Composable
fun MicChip() {
    val context = LocalContext.current
    val am = remember { context.getSystemService(AudioManager::class.java) }
    val hasCarMic by produceState(initialValue = MicRouting.handsFreeInput(am) != null, am) {
        val cb = object : AudioDeviceCallback() {
            override fun onAudioDevicesAdded(added: Array<out AudioDeviceInfo>) { value = MicRouting.handsFreeInput(am) != null }
            override fun onAudioDevicesRemoved(removed: Array<out AudioDeviceInfo>) { value = MicRouting.handsFreeInput(am) != null }
        }
        am.registerAudioDeviceCallback(cb, null)
        awaitDispose { am.unregisterAudioDeviceCallback(cb) }
    }
    var preferPhone by remember { mutableStateOf(MicRouting.preferPhone(context)) }
    if (!hasCarMic) return

    val colors = FilterChipDefaults.filterChipColors(
        selectedContainerColor = Red, selectedLabelColor = Color.White, labelColor = Color.LightGray,
    )
    Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
        Text("Mic", color = Color.Gray, fontSize = 16.sp)
        FilterChip(
            selected = !preferPhone,
            onClick = { preferPhone = false; MicRouting.setPreferPhone(context, false) },
            label = { Text("Car (Bluetooth)") },
            colors = colors,
        )
        FilterChip(
            selected = preferPhone,
            onClick = { preferPhone = true; MicRouting.setPreferPhone(context, true) },
            label = { Text("Phone") },
            colors = colors,
        )
    }
}

@Composable
fun UploadStatus(fileName: String) {
    val context = LocalContext.current
    val flow = remember(fileName) {
        runCatching {
            WorkManager.getInstance(context)
                .getWorkInfosForUniqueWorkFlow(UploadWorker.workName(fileName))
        }.getOrElse { flowOf(emptyList()) }
    }
    val infos by flow.collectAsStateWithLifecycle(initialValue = emptyList())
    val authFailed by Session.authFailed.collectAsStateWithLifecycle()
    val info = infos.firstOrNull()
    val pending = info?.state in setOf(WorkInfo.State.ENQUEUED, WorkInfo.State.BLOCKED, WorkInfo.State.RUNNING)
    val (text, color) = if (pending && authFailed) "Waiting for sign-in…" to Amber else when (info?.state) {
        WorkInfo.State.RUNNING -> "Sending…" to Color.White
        WorkInfo.State.SUCCEEDED -> "Sent ✓ – waiting for a reply" to Green
        WorkInfo.State.FAILED ->
            ("Not sent: " + (info.outputData.getString(UploadWorker.KEY_ERROR) ?: "unknown")) to Red
        WorkInfo.State.ENQUEUED, WorkInfo.State.BLOCKED ->
            (if (info.runAttemptCount > 0) "Retrying…" else "Waiting for network…") to Amber
        else -> "Saved to phone" to Color.Gray
    }
    Text(text, color = color, fontSize = 18.sp)
}

@Composable
fun BigButton(label: String, color: Color, onClick: () -> Unit, textColor: Color = Color.White, height: Int = 96) {
    Button(
        onClick = onClick,
        modifier = Modifier.fillMaxWidth().height(height.dp),
        shape = RoundedCornerShape(24.dp),
        colors = ButtonDefaults.buttonColors(containerColor = color, contentColor = textColor),
    ) {
        Text(label, fontSize = 30.sp, fontWeight = FontWeight.Black)
    }
}
