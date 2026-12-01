# The Android app

Car Code is the voice front-end for car-code, built for the car. You record a prompt, the app
uploads it to your car-code server, Claude Code works on it, and spoken replies (MP3) come back
through the app's Android Auto media session.

It is sideloaded and works in Android Auto as a **media app** (MediaBrowserServiceCompat and
MediaSessionCompat). It does not use the Car App Library, because Android Auto's "Unknown
sources" option only admits media and messaging apps.

The source is in [`android/`](../android). The package id is `io.github.charliejessop1.carcode`;
if you publish a fork, change it in `android/app/build.gradle.kts`.

## Build

```bash
cd android
./build.sh                      # -> dist/car-code.apk
```

The build runs Gradle in Docker, so no local Android SDK is needed. The first build downloads
the SDK image and dependencies; later builds take about a minute. To pre-fill the server URL on
the setup screen:

```bash
CAR_CODE_SERVER_URL=https://car-code.example.ts.net ./build.sh
```

The first build creates `keystore/release.jks` and a random password in `keystore/password`
(or uses `CAR_CODE_KEYSTORE_PASSWORD`). Back up the `keystore/` folder. Without it, a new build
won't install over the old one, and you'll have to uninstall first. `keystore/` and `dist/` are
gitignored.

If you have Android Studio or a local SDK, you can also open `android/` as a project and build
it there.

## Install

The app needs Android 10 or later.

```bash
adb install -r dist/car-code.apk
```

`adb` needs USB debugging. To turn it on, open the phone's **Settings → About phone**, tap
**Build number** seven times, then turn on **Developer options → USB debugging**. Without adb,
copy the APK to the phone, open it, and allow the file manager to install unknown apps.

On first launch:
1. Enter the server URL and the access token (`car-code token` on the server), then tap
   **Save and test**. If the server is behind Cloudflare Access, turn on **Behind Cloudflare
   Access** first; the app then opens the Access login once and keeps its cookie.
2. Allow the microphone and notifications.

If the server refuses the token (or Access expires), the app shows **Set up**, and uploads and
the updates loop wait until the settings work again. Recording never waits on the network:
recordings queue on the phone and upload when they can.

Open the app on the phone once after each reboot. Android only lets a background service use the
microphone if the app was visible when the service started. So opening the app "arms" the
service: it shows a quiet "Ready for the car" notification, which you can swipe away. If the car
connects while the app is not armed, a notification asks for one tap.

## Android Auto setup (sideloaded apps)

1. On the phone, open **Settings → Connected devices → Android Auto** (or the Android Auto app).
2. Tap **Version** repeatedly until developer mode is enabled.
3. In the overflow menu, open **Developer settings** and enable **Unknown sources**.
4. Car Code then appears in the car's app launcher.

## Testing with the Desktop Head Unit (DHU)

The DHU runs the real Android Auto host on the phone, so the foreground-service and microphone
rules behave as they do in the car.

1. Install the DHU from the SDK Manager: **SDK Tools → Android Auto Desktop Head Unit Emulator**.
2. In Android Auto's developer settings, choose **Start head unit server**.
3. Run `adb forward tcp:5277 tcp:5277`, then `$ANDROID_HOME/extras/google/auto/desktop-head-unit`.
4. Open Car Code on the phone once, to arm it. Then, on the DHU:
   - **Sessions → New session** records a new prompt. The card shows "Listening… 0:12"; press
     **Send** to upload.
   - **Sessions → a session** makes it current and plays its oldest unheard reply. With nothing
     unheard, it replays the newest reply; if the session has no reply at all, it records one.
   - **Unheard** lists the downloaded replies you haven't heard yet; tap one to play it.
   - The **Talk** action records into the current session, or starts a new session if none is
     current. Right after **New session**, until that prompt has uploaded, Talk records a
     follow-up to the new session; the follow-up is sent once the session exists. Picking a
     session in the meantime makes Talk go to that one instead. **End session** ends the current
     session. **Skip next** plays the next unheard reply.
   - Pause and resume work during playback, and while recording.

The Bluetooth hands-free car mic only works in a real car. On the DHU, recording uses the
phone's mic. If a head unit treats the hands-free link like a phone call, choose **Phone** on the
mic chip in the app.

## When replies play and when they notify

- The app polls `GET /api/updates` (a 25 s long-poll) while the service is armed. It
  downloads each new reply's MP3 to the cache and adds it to an in-memory queue.
- **Listening mode** turns on when you press Play, Talk, New session or a session item, in the car
  or on the phone. It turns off when another media app permanently takes audio focus, for example
  when you start an audiobook or music. You can also turn it off with **Stop** on the phone, or by
  stopping playback.
- **In listening mode**, new replies play automatically, one after another. Questions and final
  replies take transient focus, which pauses other media. Progress pings take duckable focus.
  Anything that arrives while you are recording or listening to another reply waits in the queue,
  and plays when the recording or reply finishes.
- **Outside listening mode**, replies become notifications:
  - Questions, final replies and errors go to the high-importance **Replies** channel.
  - Progress pings go to the low-importance **Progress** channel.
  - Each session has one notification, and a newer reply replaces the older one. Tapping it opens
    the app with that session current.
- Progress pings are kept only for the **current** session, and only the newest one waits in the
  queue.
- When a question or final reply finishes playing, the app calls `POST /messages/{id}/heard`.
  **Skip** removes a reply from the queue without marking it heard, so it stays unheard on the
  server and comes back the next time the app syncs from scratch (when the service starts, or
  after signing in).
- A reply whose audio file is missing or won't play is dropped the same way, and the next one
  plays. Only a reply refused audio focus (for example during a call) stays at the head of the
  queue.
- An error during recording or playback shows as the subtitle in the car for a few seconds; the
  controls stay. Only when nothing is going on does the car show an error screen.
- A reply without audio (because text-to-speech failed) can't be played, so it always becomes a
  notification with its text.
- A session that is ending counts as ended: it leaves the list and stops being current. If you
  send a message to an ending or ended session, the server answers 409. The recording is kept as
  `recordings/<name>.ogg.rejected` in the app's private storage, and you'll see "Session ended;
  recording kept".
