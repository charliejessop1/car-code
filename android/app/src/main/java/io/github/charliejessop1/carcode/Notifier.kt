package io.github.charliejessop1.carcode

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent

/**
 * Reply notifications, used when a reply arrives outside listening mode (or cannot be played).
 * Questions, final replies and errors go to the high-importance "Replies" channel, progress
 * pings to the quiet "Progress" channel. One notification per session; a newer reply replaces
 * it. Tapping opens the app on that session.
 */
object Notifier {
    private const val CHANNEL_REPLIES = "replies"
    private const val CHANNEL_PROGRESS = "progress"

    fun notifyReply(context: Context, sessionId: String, kind: String, text: String?) {
        val nm = context.getSystemService(NotificationManager::class.java)
        ensureChannels(nm)
        val progress = kind == KIND_PROGRESS
        val title = CodeState.session(sessionId)?.label ?: "Coding session"
        val open = PendingIntent.getActivity(
            context,
            requestCode(sessionId),
            Intent(context, MainActivity::class.java)
                .putExtra(MainActivity.EXTRA_SESSION_ID, sessionId)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val body = text?.takeIf { it.isNotBlank() } ?: kindLabel(kind)
        val n = Notification.Builder(context, if (progress) CHANNEL_PROGRESS else CHANNEL_REPLIES)
            .setSmallIcon(R.drawable.ic_code)
            .setContentTitle("${kindLabel(kind)} · $title")
            .setContentText(body)
            .setStyle(Notification.BigTextStyle().bigText(body))
            .setContentIntent(open)
            .setAutoCancel(true)
            .setCategory(if (progress) Notification.CATEGORY_PROGRESS else Notification.CATEGORY_MESSAGE)
            .build()
        runCatching { nm.notify(requestCode(sessionId), n) }
    }

    fun cancel(context: Context, sessionId: String) {
        context.getSystemService(NotificationManager::class.java).cancel(requestCode(sessionId))
    }

    private fun requestCode(sessionId: String) = 1000 + (sessionId.hashCode() and 0xFFFFFF)

    private fun ensureChannels(nm: NotificationManager) {
        if (nm.getNotificationChannel(CHANNEL_REPLIES) == null) {
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL_REPLIES, "Replies", NotificationManager.IMPORTANCE_HIGH).apply {
                    description = "Questions and final answers from coding sessions"
                }
            )
        }
        if (nm.getNotificationChannel(CHANNEL_PROGRESS) == null) {
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL_PROGRESS, "Progress", NotificationManager.IMPORTANCE_LOW).apply {
                    description = "Progress pings from the current coding session"
                }
            )
        }
    }
}
