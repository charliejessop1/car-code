package io.github.charliejessop1.carcode

import android.app.Application
import android.content.Context
import android.webkit.CookieManager
import kotlinx.coroutines.flow.MutableStateFlow

class CarCodeApp : Application() {
    override fun onCreate() {
        super.onCreate()
        Session.init(this)
        CodeState.init(this)
    }
}

/**
 * Where the car-code server is and how to authenticate to it, set on the [SetupScreen] and kept
 * in app-private storage (backups are disabled in the manifest).
 *
 * Every request sends `Authorization: Bearer <token>`. If the server sits behind Cloudflare
 * Access, the app can also sign in through Access once in a WebView; the `CF_Authorization`
 * cookie it receives is then sent too, and the sign-in screen comes back when Access stops
 * accepting it.
 */
object Session {
    private const val PREFS = "session"
    private const val KEY_URL = "server_url"
    private const val KEY_TOKEN = "token"
    private const val KEY_CF_ACCESS = "cf_access"
    private const val KEY_COOKIE = "cf_authorization"
    private const val KEY_AUTH_FAILED = "auth_failed"
    const val COOKIE_NAME = "CF_Authorization"

    /** True once a request was refused: uploads wait until the settings are fixed. */
    val authFailed = MutableStateFlow(false)

    private lateinit var app: Context

    @Volatile var serverUrl: String = ""
        private set
    @Volatile var token: String = ""
        private set
    @Volatile var cfAccess: Boolean = false
        private set
    @Volatile private var cookie: String? = null

    fun init(context: Context) {
        app = context.applicationContext
        val p = prefs()
        serverUrl = p.getString(KEY_URL, null) ?: BuildConfig.DEFAULT_SERVER_URL
        token = p.getString(KEY_TOKEN, null) ?: ""
        cfAccess = p.getBoolean(KEY_CF_ACCESS, false)
        cookie = p.getString(KEY_COOKIE, null)
        authFailed.value = p.getBoolean(KEY_AUTH_FAILED, false)
    }

    private fun prefs() = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun markAuthFailed() {
        authFailed.value = true
        prefs().edit().putBoolean(KEY_AUTH_FAILED, true).apply()
    }

    /** Everything the requests need is set: a server URL, a token, and the Access cookie if used. */
    fun configured(): Boolean = serverUrl.isNotBlank() && token.isNotBlank() && (!cfAccess || cookie != null)

    /** Not set up yet, or the last request was refused. */
    fun needsLogin(): Boolean = !configured() || authFailed.value

    /** The Access cookie to send, or null when Cloudflare Access isn't used or not signed in. */
    fun cookie(): String? = if (cfAccess) cookie else null

    /** Saves the server settings. A changed URL or a switch away from Access forgets the cookie. */
    fun saveServer(url: String, newToken: String, useCfAccess: Boolean) {
        val clean = url.trim().trimEnd('/')
        if (clean != serverUrl || !useCfAccess) clearCookie()
        serverUrl = clean
        token = newToken.trim()
        cfAccess = useCfAccess
        authFailed.value = false
        prefs().edit()
            .putString(KEY_URL, serverUrl)
            .putString(KEY_TOKEN, token)
            .putBoolean(KEY_CF_ACCESS, cfAccess)
            .putBoolean(KEY_AUTH_FAILED, false)
            .apply()
    }

    fun saveCookie(cookieValue: String?) {
        cookie = cookieValue
        prefs().edit().putString(KEY_COOKIE, cookieValue).apply()
    }

    fun clearAuthFailed() {
        authFailed.value = false
        prefs().edit().putBoolean(KEY_AUTH_FAILED, false).apply()
    }

    /** Forgets the Access cookie, including the WebView's cookies so the next login starts clean. */
    fun clearCookie() {
        cookie = null
        prefs().edit().remove(KEY_COOKIE).apply()
        runCatching {
            CookieManager.getInstance().removeAllCookies(null)
            CookieManager.getInstance().flush()
        }
    }

    /** The Access cookie the login WebView holds for [baseUrl], if the login has completed. */
    fun captureFromWebView(baseUrl: String): String? {
        val all = runCatching { CookieManager.getInstance().getCookie(baseUrl) }.getOrNull() ?: return null
        return all.split(';')
            .map { it.trim() }
            .firstOrNull { it.startsWith("$COOKIE_NAME=") }
            ?.substringAfter('=')
            ?.takeIf { it.isNotEmpty() }
    }
}
