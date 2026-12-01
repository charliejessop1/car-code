package io.github.charliejessop1.carcode

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.Build
import android.util.Log
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.withTimeoutOrNull

/**
 * Routes recording to the car's microphone.
 *
 * A head unit paired over Bluetooth exposes its microphone through the hands-free profile, the
 * same path phone calls use. Android shows it as an input device of type BLUETOOTH_SCO; the
 * audio link has to be opened explicitly and takes a second or two to come up. Some head units
 * treat the open link like a call (muting media or showing a call screen); the phone mic stays
 * available as a fallback through [setPreferPhone].
 */
object MicRouting {
    private const val TAG = "CCMic"
    private const val PREFS = "settings"
    private const val KEY_PREFER_PHONE = "prefer_phone_mic"

    fun preferPhone(context: Context): Boolean =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getBoolean(KEY_PREFER_PHONE, false)

    fun setPreferPhone(context: Context, value: Boolean) {
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().putBoolean(KEY_PREFER_PHONE, value).apply()
    }

    /** The Bluetooth hands-free microphone, if a car (or headset) offering one is connected. */
    fun handsFreeInput(am: AudioManager): AudioDeviceInfo? =
        am.getDevices(AudioManager.GET_DEVICES_INPUTS)
            .firstOrNull { it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO }

    /**
     * Opens the hands-free audio link and waits until it is connected. Returns false, with the
     * link closed again, if there is no such device or it does not connect within [timeoutMs].
     */
    suspend fun open(context: Context, am: AudioManager, timeoutMs: Long = 4_000): Boolean {
        val connected = CompletableDeferred<Boolean>()
        val receiver = object : BroadcastReceiver() {
            override fun onReceive(c: Context, intent: Intent) {
                val state = intent.getIntExtra(AudioManager.EXTRA_SCO_AUDIO_STATE, AudioManager.SCO_AUDIO_STATE_ERROR)
                when (state) {
                    AudioManager.SCO_AUDIO_STATE_CONNECTED -> connected.complete(true)
                    AudioManager.SCO_AUDIO_STATE_ERROR -> connected.complete(false)
                }
            }
        }
        // The broadcast is sticky, so registering also tells us if the link is already up.
        val sticky = ContextCompat.registerReceiver(
            context, receiver, IntentFilter(AudioManager.ACTION_SCO_AUDIO_STATE_UPDATED),
            ContextCompat.RECEIVER_NOT_EXPORTED,
        )
        if (sticky?.getIntExtra(AudioManager.EXTRA_SCO_AUDIO_STATE, -1) == AudioManager.SCO_AUDIO_STATE_CONNECTED) {
            connected.complete(true)
        }
        try {
            if (!request(am)) return false
            val ok = try {
                withTimeoutOrNull(timeoutMs) { connected.await() } ?: false
            } catch (e: CancellationException) {
                // Recording was cancelled while the link came up: the caller never learns it was
                // requested, so release it here or the car stays in hands-free mode.
                close(am)
                throw e
            }
            if (!ok) {
                Log.w(TAG, "Hands-free link did not connect")
                close(am)
            }
            return ok
        } finally {
            runCatching { context.unregisterReceiver(receiver) }
        }
    }

    private fun request(am: AudioManager): Boolean = try {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val device = am.availableCommunicationDevices
                .firstOrNull { it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO }
            if (device == null) {
                Log.w(TAG, "No Bluetooth hands-free communication device")
                false
            } else {
                am.setCommunicationDevice(device)
            }
        } else {
            @Suppress("DEPRECATION")
            am.startBluetoothSco()
            @Suppress("DEPRECATION")
            am.isBluetoothScoOn = true
            true
        }
    } catch (e: Exception) {
        Log.w(TAG, "Could not request hands-free audio", e)
        false
    }

    /** Releases the hands-free audio link. Safe to call when it is not open. */
    fun close(am: AudioManager) {
        runCatching {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                am.clearCommunicationDevice()
            } else {
                @Suppress("DEPRECATION")
                am.isBluetoothScoOn = false
                @Suppress("DEPRECATION")
                am.stopBluetoothSco()
            }
        }
    }
}
