package io.github.charliejessop1.carcode

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

class MainActivity : ComponentActivity() {

    /** A recording action waiting for the microphone permission. */
    private var pending: Pair<String, String?>? = null

    private val requestPermissions =
        registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { result ->
            val action = pending
            pending = null
            if (result[Manifest.permission.RECORD_AUDIO] == true) {
                // Re-arm with the microphone type while we are still visible.
                CodeService.send(this, CodeService.ACTION_ARM)
                action?.let { CodeService.send(this, it.first, sessionId = it.second) }
            }
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        val rec = CodeState.rec.value
        if (rec is RecState.Idle || rec is RecState.Finished) {
            // Snapshot synchronously, before the user can start a new recording.
            val orphans = Storage.findOrphans(this)
            lifecycleScope.launch {
                withContext(Dispatchers.IO) {
                    orphans.forEach { Storage.finalize(applicationContext, it) }
                    Storage.requeuePending(applicationContext)
                }
            }
        }

        lifecycleScope.launch {
            CodeState.rec.collect { state ->
                if (state is RecState.Active || state is RecState.Starting) {
                    window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                } else {
                    window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                }
            }
        }

        consume(intent)
        val missing = missingPermissions()
        if (missing.isNotEmpty() && savedInstanceState == null) requestPermissions.launch(missing)

        setContent {
            var showLogin by remember { mutableStateOf(Session.needsLogin()) }
            if (showLogin) {
                SetupScreen(
                    onDone = {
                        showLogin = false
                        // Uploads and updates parked on an expired session can go now.
                        Storage.requeuePending(applicationContext, replace = true)
                        CodeService.send(this, CodeService.ACTION_SYNC)
                    },
                    onSkip = { showLogin = false },
                )
            } else {
                CodeScreen(onAction = ::act, onSettings = { showLogin = true })
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        consume(intent)
    }

    override fun onResume() {
        super.onResume()
        // Arm while we are visible, so the car can record and play later with the app in the
        // background (see CodeService). Also upgrades a playback-only service to the mic type.
        CodeService.send(this, CodeService.ACTION_ARM)
    }

    /** A reply notification names its session: make it current. */
    private fun consume(intent: Intent?) {
        val id = intent?.getStringExtra(EXTRA_SESSION_ID) ?: return
        intent.removeExtra(EXTRA_SESSION_ID)
        CodeState.selectSession(id)
    }

    private fun act(action: String, sessionId: String?) {
        val records = action == CodeService.ACTION_NEW_SESSION || action == CodeService.ACTION_TALK
        if (records && !CodeService.hasRecordPermission(this)) {
            pending = action to sessionId
            requestPermissions.launch(missingPermissions().ifEmpty { arrayOf(Manifest.permission.RECORD_AUDIO) })
            return
        }
        CodeService.send(this, action, sessionId = sessionId)
    }

    private fun missingPermissions(): Array<String> = buildList {
        add(Manifest.permission.RECORD_AUDIO)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            add(Manifest.permission.POST_NOTIFICATIONS)
        }
    }.filter {
        ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
    }.toTypedArray()

    companion object {
        const val EXTRA_SESSION_ID = "session_id"
    }
}
