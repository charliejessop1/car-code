package io.github.charliejessop1.carcode

import android.content.Context
import android.util.Log
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Voice prompts are written to app-private storage as `<name>.ogg.recording` while in progress,
 * renamed to `<name>.ogg` on finish and queued for upload; the file is deleted once uploaded.
 * Each recording's target (a session id, [UploadWorker.NEW_SESSION], or
 * [UploadWorker.PENDING_NEW_PREFIX] + file name for a follow-up to a new session still being
 * created) is saved when it starts, so a recording recovered after a crash still goes to the
 * right place.
 *
 * A `.recording` file found while nothing is recording means the process died mid-recording;
 * Ogg is written as a stream, so the partial file is still usable and is recovered.
 *
 * Downloaded replies live in the cache (`cacheDir/replies`) and are deleted once played.
 */
object Storage {
    private const val TAG = "CCStorage"
    private const val PART_SUFFIX = ".recording"
    private const val PREFS = "recording_targets"

    fun dir(context: Context): File = File(context.filesDir, "recordings").apply { mkdirs() }

    fun repliesDir(context: Context): File = File(context.cacheDir, "replies").apply { mkdirs() }

    fun replyFile(context: Context, messageId: String): File = File(repliesDir(context), "$messageId.mp3")

    /** A new in-progress file for a recording into [target] (null: a new session). */
    fun newRecordingFile(context: Context, target: String?): File {
        val stamp = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date())
        val file = File(dir(context), "code_$stamp.ogg$PART_SUFFIX")
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
            .putString(finalName(file), target ?: UploadWorker.NEW_SESSION)
            .commit()
        return file
    }

    fun file(context: Context, fileName: String): File = File(dir(context), fileName)

    fun target(context: Context, fileName: String): String =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getString(fileName, null)
            ?: UploadWorker.NEW_SESSION

    fun forgetTarget(context: Context, fileName: String) {
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().remove(fileName).apply()
    }

    private fun finalName(part: File) = part.name.removeSuffix(PART_SUFFIX)

    /** Rename and queue a finished (or recovered) recording. Returns the final name. */
    fun finalize(context: Context, part: File): String? {
        val name = finalName(part)
        if (!part.exists() || part.length() == 0L) {
            part.delete()
            forgetTarget(context, name)
            return null
        }
        val done = File(part.parentFile, name)
        if (!part.renameTo(done)) {
            Log.e(TAG, "Failed to rename ${part.name}")
            return null
        }
        val target = target(context, done.name)
        // Before enqueueing, so the upload always finds it set when it lands.
        if (target == UploadWorker.NEW_SESSION) CodeState.setPendingNew(done.name)
        UploadWorker.enqueue(context, done.name, target)
        return done.name
    }

    /**
     * Recordings left behind by a crash or force-stop. Call before any new recording can
     * start, so an in-progress file is never mistaken for an orphan.
     */
    fun findOrphans(context: Context): List<File> =
        dir(context).listFiles { f -> f.name.endsWith(PART_SUFFIX) }.orEmpty().toList()

    /** Re-queue any finished recordings that are still waiting to upload (idempotent). */
    fun requeuePending(context: Context, replace: Boolean = false) {
        dir(context).listFiles { f -> f.name.endsWith(".ogg") }.orEmpty()
            .forEach { UploadWorker.enqueue(context, it.name, target(context, it.name), replace) }
    }
}
