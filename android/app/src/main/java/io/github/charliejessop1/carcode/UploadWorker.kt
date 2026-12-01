package io.github.charliejessop1.carcode

import android.content.Context
import android.content.SharedPreferences
import android.util.Log
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import java.util.concurrent.TimeUnit

/**
 * Uploads one finished voice prompt, either as a new session (`POST /api/sessions`) or into
 * an existing one (`POST /api/sessions/{id}/messages`).
 *
 * Idempotency: the id the server returns is committed to prefs, keyed by file name, before the
 * file is deleted. A retry that finds that key knows the upload already went through and only
 * tidies up. The API has no idempotency key, so a response lost in transit (request delivered,
 * reply timed out) can still produce one duplicate; that is accepted.
 *
 * A follow-up recorded before its "New session" upload landed has the target
 * [PENDING_NEW_PREFIX] + that recording's file name. The new session's id is kept under
 * [newSessionKey] once it exists; until then the follow-up waits (and then retries), so it
 * always reaches the session it was meant for, after the prompt that created it.
 */
class UploadWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {

    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        val ctx = applicationContext
        val fileName = inputData.getString(KEY_FILE) ?: return@withContext Result.failure()
        val target = inputData.getString(KEY_TARGET) ?: NEW_SESSION
        val file = Storage.file(ctx, fileName)
        if (!file.exists()) return@withContext Result.success()

        val prefs = ctx.getSharedPreferences("uploads", Context.MODE_PRIVATE)
        val doneKey = "done_$fileName"
        try {
            if (prefs.getString(doneKey, null) == null) {
                if (target == NEW_SESSION) {
                    val session = Api.createSession(file)
                    prefs.edit()
                        .putString(doneKey, session.id)
                        .putString(newSessionKey(fileName), session.id) // for follow-ups; kept
                        .commit()
                    withContext(Dispatchers.Main) {
                        CodeState.mergeSessions(listOf(session), replaceAll = false)
                        // The driver's new session is the one Talk continues, unless they have
                        // picked another session (or started a newer one) since.
                        if (CodeState.pendingNewFile == fileName) {
                            CodeState.setPendingNew(null)
                            CodeState.setCurrent(session.id)
                        }
                    }
                } else {
                    val sessionId = if (target.startsWith(PENDING_NEW_PREFIX)) {
                        val newFile = target.removePrefix(PENDING_NEW_PREFIX)
                        awaitNewSession(prefs, newFile) ?: run {
                            if (Storage.file(ctx, newFile).exists()) {
                                Log.i(TAG, "Upload of $fileName waits for new session $newFile")
                                return@withContext Result.retry()
                            }
                            // The new session was never created (its prompt was rejected).
                            Log.w(TAG, "Upload of $fileName kept: new session $newFile failed")
                            file.renameTo(Storage.file(ctx, "$fileName.rejected"))
                            withContext(Dispatchers.Main) { CodeState.setError("New session failed; recording kept") }
                            return@withContext Result.failure(workDataOf(KEY_ERROR to "new session failed"))
                        }
                    } else {
                        target
                    }
                    val message = Api.sendMessage(sessionId, file)
                    prefs.edit().putString(doneKey, message.id).commit()
                }
            }
            file.delete()
            prefs.edit().remove(doneKey).apply()
            Storage.forgetTarget(ctx, fileName)
            Result.success()
        } catch (e: AuthRequiredException) {
            Log.w(TAG, "Upload of $fileName needs a sign-in; parked until then")
            Session.markAuthFailed()
            Result.retry()
        } catch (e: SessionEndedException) {
            // The session is ending or ended (409): the message has nowhere to go. Kept, like a
            // rejected upload, so the driver's words are not lost.
            Log.w(TAG, "Upload of $fileName refused: session $target has ended; kept")
            file.renameTo(Storage.file(ctx, "$fileName.rejected"))
            prefs.edit().remove(doneKey).apply()
            withContext(Dispatchers.Main) { CodeState.setError("Session ended; recording kept") }
            Result.failure(workDataOf(KEY_ERROR to "session ended"))
        } catch (e: RejectedException) {
            Log.e(TAG, "Upload of $fileName rejected", e)
            // Kept for inspection, but out of the way of requeuePending (which takes *.ogg).
            file.renameTo(Storage.file(ctx, "$fileName.rejected"))
            withContext(Dispatchers.Main) {
                if (CodeState.pendingNewFile == fileName) CodeState.setPendingNew(null)
                CodeState.setError("Not sent: ${e.message}")
            }
            Result.failure(workDataOf(KEY_ERROR to e.message))
        } catch (e: Exception) {
            Log.w(TAG, "Upload of $fileName failed, will retry", e)
            Result.retry()
        }
    }

    /**
     * The id of the session created from [newFile], waiting up to [NEW_SESSION_WAIT_S] for its
     * upload to land. Null if it has not (yet) been created.
     */
    private suspend fun awaitNewSession(prefs: SharedPreferences, newFile: String): String? {
        val key = newSessionKey(newFile)
        repeat(NEW_SESSION_WAIT_S) {
            prefs.getString(key, null)?.let { return it }
            // Gone without an id: rejected. (The id is committed before the file is deleted.)
            if (!Storage.file(applicationContext, newFile).exists()) return prefs.getString(key, null)
            delay(1_000)
        }
        return prefs.getString(key, null)
    }

    companion object {
        private const val TAG = "CCUpload"
        const val KEY_FILE = "file"
        const val KEY_TARGET = "target"
        const val KEY_ERROR = "error"

        /** Target value for a recording that starts a new session. */
        const val NEW_SESSION = "new"

        /** Target prefix for a follow-up to a new session that is still being created. */
        const val PENDING_NEW_PREFIX = "pending-new:"

        private const val NEW_SESSION_WAIT_S = 45

        /** Prefs key holding the id of the session created from the recording [fileName]. */
        private fun newSessionKey(fileName: String) = "session_$fileName"

        fun workName(fileName: String) = "upload-$fileName"

        /** [replace] restarts work that is backing off, e.g. right after a sign-in. */
        fun enqueue(context: Context, fileName: String, target: String, replace: Boolean = false) {
            val request = OneTimeWorkRequestBuilder<UploadWorker>()
                .setInputData(workDataOf(KEY_FILE to fileName, KEY_TARGET to target))
                .setConstraints(
                    Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()
                )
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
                .build()
            WorkManager.getInstance(context)
                .enqueueUniqueWork(
                    workName(fileName),
                    if (replace) ExistingWorkPolicy.REPLACE else ExistingWorkPolicy.KEEP,
                    request,
                )
        }
    }
}
