plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.compose")
}

// Optional: pre-fill the server URL on the setup screen. Not a secret, and it can be changed in
// the app. The access token is never built into the APK.
val defaultServerUrl: String = System.getenv("CAR_CODE_SERVER_URL")?.trim().orEmpty()

// Release signing: keystore/release.jks, made by build.sh on the first build. Its password comes
// from CAR_CODE_KEYSTORE_PASSWORD or keystore/password (also written by build.sh).
val keystoreFile = rootProject.file("keystore/release.jks")
val keystorePassword: String = System.getenv("CAR_CODE_KEYSTORE_PASSWORD")?.takeIf { it.isNotEmpty() }
    ?: rootProject.file("keystore/password").takeIf { it.exists() }?.readText()?.trim()
    ?: ""

android {
    namespace = "io.github.charliejessop1.carcode"
    compileSdk = 35
    buildToolsVersion = "35.0.0" // the version baked into the build image

    defaultConfig {
        applicationId = "io.github.charliejessop1.carcode"
        minSdk = 29
        targetSdk = 35
        versionCode = 1
        versionName = "1.0"

        buildConfigField("String", "DEFAULT_SERVER_URL", "\"" + defaultServerUrl.replace("\"", "") + "\"")
    }

    signingConfigs {
        create("release") {
            if (keystoreFile.exists() && keystorePassword.isNotEmpty()) {
                storeFile = keystoreFile
                storePassword = keystorePassword
                keyAlias = "carcode"
                keyPassword = keystorePassword
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = if (keystoreFile.exists() && keystorePassword.isNotEmpty()) {
                signingConfigs.getByName("release")
            } else {
                signingConfigs.getByName("debug")
            }
        }
    }

    buildFeatures {
        compose = true
        buildConfig = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    val composeBom = platform("androidx.compose:compose-bom:2024.12.01")
    implementation(composeBom)
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.activity:activity-compose:1.9.3")
    implementation("androidx.lifecycle:lifecycle-runtime-compose:2.8.7")
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.work:work-runtime-ktx:2.10.0")
    implementation("androidx.media:media:1.7.1") // MediaBrowserServiceCompat for Android Auto
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
}
