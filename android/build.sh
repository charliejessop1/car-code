#!/usr/bin/env bash
# Builds the Car Code APK inside Docker (no local Android SDK needed).
# Output: dist/car-code.apk
#
# Optional environment:
#   CAR_CODE_SERVER_URL         pre-fills the server URL on the setup screen
#   CAR_CODE_APK_NAME           output file name (default car-code.apk)
#   CAR_CODE_KEYSTORE_PASSWORD  password for keystore/release.jks (default: generated on the
#                               first build and saved to keystore/password)
set -euo pipefail

cd "$(dirname "$0")"

APK_NAME="${CAR_CODE_APK_NAME:-car-code.apk}"
IMAGE=car-code-android-build
CACHE=car-code-gradle-cache
docker build -t "$IMAGE" .

# One signing key for the life of the app, so new builds install over old ones.
if [[ ! -f keystore/release.jks ]]; then
    mkdir -p keystore
    if [[ -z "${CAR_CODE_KEYSTORE_PASSWORD:-}" ]]; then
        CAR_CODE_KEYSTORE_PASSWORD="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"
        (umask 077 && printf '%s\n' "$CAR_CODE_KEYSTORE_PASSWORD" > keystore/password)
    fi
fi
if [[ -z "${CAR_CODE_KEYSTORE_PASSWORD:-}" && -f keystore/password ]]; then
    CAR_CODE_KEYSTORE_PASSWORD="$(cat keystore/password)"
fi
if [[ -z "${CAR_CODE_KEYSTORE_PASSWORD:-}" ]]; then
    echo "keystore/release.jks exists but no password: set CAR_CODE_KEYSTORE_PASSWORD." >&2
    exit 1
fi

run() {
    docker run --rm \
        -u "$(id -u):$(id -g)" \
        -e HOME=/tmp/home \
        -e GRADLE_USER_HOME=/gradle-cache \
        -e CAR_CODE_KEYSTORE_PASSWORD="$CAR_CODE_KEYSTORE_PASSWORD" \
        -e CAR_CODE_SERVER_URL="${CAR_CODE_SERVER_URL:-}" \
        -v "$CACHE":/gradle-cache \
        -v "$PWD":/src \
        "$IMAGE" "$@"
}

# Named volumes are created root-owned; make the cache writable for the build user.
docker run --rm -v "$CACHE":/gradle-cache "$IMAGE" chmod 777 /gradle-cache

if [[ ! -f keystore/release.jks ]]; then
    run keytool -genkeypair -keystore keystore/release.jks -alias carcode \
        -keyalg RSA -keysize 2048 -validity 36500 \
        -storepass "$CAR_CODE_KEYSTORE_PASSWORD" -keypass "$CAR_CODE_KEYSTORE_PASSWORD" \
        -dname "CN=Car Code"
    echo "Created keystore/ (release.jks and its password). Back it up: without it, a new build"
    echo "won't install over the old one and you'll have to uninstall first."
fi

run gradle --no-daemon :app:assembleRelease

mkdir -p dist
cp app/build/outputs/apk/release/app-release.apk "dist/$APK_NAME"
echo "Built dist/$APK_NAME"
