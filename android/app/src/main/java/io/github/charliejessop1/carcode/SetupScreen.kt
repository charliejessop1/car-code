package io.github.charliejessop1.carcode

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/**
 * Server settings: the car-code server URL and its access token (`car-code token` prints it).
 * With "Behind Cloudflare Access" on, saving also runs the Access sign-in in [AccessLogin].
 */
@Composable
fun SetupScreen(onDone: () -> Unit, onSkip: () -> Unit) {
    val scope = rememberCoroutineScope()
    var url by remember { mutableStateOf(Session.serverUrl) }
    var token by remember { mutableStateOf(Session.token) }
    var cfAccess by remember { mutableStateOf(Session.cfAccess) }
    var status by remember { mutableStateOf<String?>(null) }
    var busy by remember { mutableStateOf(false) }
    var accessLogin by remember { mutableStateOf(false) }

    fun check() {
        busy = true
        status = "Checking…"
        scope.launch {
            val error = withContext(Dispatchers.IO) {
                runCatching { Api.me() }.exceptionOrNull()
            }
            busy = false
            when (error) {
                null -> { Session.clearAuthFailed(); onDone() }
                is AuthRequiredException -> {
                    if (Session.cfAccess) Session.clearCookie()
                    status = if (Session.cfAccess) "Refused: check the token, then sign in to Access again"
                    else "The server refused the token"
                }
                else -> status = "Couldn't reach the server: ${error.message}"
            }
        }
    }

    if (accessLogin) {
        AccessLogin(
            onSignedIn = { accessLogin = false; check() },
            onCancel = { accessLogin = false; status = "Cloudflare Access sign-in cancelled" },
        )
        return
    }

    Column(
        Modifier.fillMaxSize().background(Background).safeDrawingPadding().padding(16.dp)
            .verticalScroll(rememberScrollState()),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text("Car Code server", color = Color.White, fontSize = 22.sp, fontWeight = FontWeight.Black)
            Spacer(Modifier.weight(1f))
            // Recording must never wait on the network; uploads queue until the server is set.
            TextButton(onClick = onSkip) { Text("Not now", color = Amber) }
        }
        Spacer(Modifier.height(12.dp))
        OutlinedTextField(
            value = url, onValueChange = { url = it }, singleLine = true,
            label = { Text("Server URL") }, placeholder = { Text("https://car-code.example.ts.net") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
            modifier = Modifier.fillMaxWidth(),
        )
        Spacer(Modifier.height(8.dp))
        OutlinedTextField(
            value = token, onValueChange = { token = it }, singleLine = true,
            label = { Text("Access token") }, visualTransformation = PasswordVisualTransformation(),
            modifier = Modifier.fillMaxWidth(),
        )
        Text("Run `car-code token` on the server to see it.", color = Color.Gray, fontSize = 13.sp)
        Spacer(Modifier.height(12.dp))
        Row(verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                Text("Behind Cloudflare Access", color = Color.White, fontSize = 16.sp)
                Text("Sign in through Access once; the app keeps its cookie.", color = Color.Gray, fontSize = 13.sp)
            }
            Switch(checked = cfAccess, onCheckedChange = { cfAccess = it })
        }
        Spacer(Modifier.height(16.dp))
        Button(
            enabled = !busy && url.isNotBlank() && token.isNotBlank(),
            onClick = {
                Session.saveServer(url, token, cfAccess)
                if (cfAccess && Session.cookie() == null) accessLogin = true else check()
            },
            modifier = Modifier.fillMaxWidth(),
        ) { Text(if (cfAccess && Session.cookie() == null) "Save and sign in" else "Save and test") }
        status?.let {
            Spacer(Modifier.height(12.dp))
            Text(it, color = if (busy) Color.Gray else Amber, fontSize = 14.sp)
        }
    }
}
