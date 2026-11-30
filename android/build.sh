#!/usr/bin/env bash
# Build a minimal KWARD WebView APK without Gradle/AGP.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
SDK="${ANDROID_HOME:-/opt/android-sdk}"
BUILD_TOOLS="${KWARD_BUILD_TOOLS:-$SDK/build-tools/36.0.0}"
PLATFORM="${KWARD_PLATFORM:-$SDK/platforms/android-36/android.jar}"
OUT="$ROOT/build"
KEYSTORE="$ROOT/debug.keystore"

for tool in aapt2 d8 zipalign apksigner; do
    if [[ ! -x "$BUILD_TOOLS/$tool" ]]; then
        echo "missing $BUILD_TOOLS/$tool" >&2
        exit 1
    fi
done
if [[ ! -f "$PLATFORM" ]]; then
    echo "missing $PLATFORM" >&2
    exit 1
fi

rm -rf "$OUT"
mkdir -p "$OUT/classes" "$OUT/dex"

"$BUILD_TOOLS/aapt2" link \
    -o "$OUT/app-unsigned.apk" \
    -I "$PLATFORM" \
    --manifest "$ROOT/AndroidManifest.xml" \
    --min-sdk-version 26 \
    --target-sdk-version 36 \
    --version-code 1 \
    --version-name 0.1

javac --release 8 \
    -cp "$PLATFORM" \
    -d "$OUT/classes" \
    "$ROOT/src/ltd/gofor/kward/MainActivity.java"

"$BUILD_TOOLS/d8" \
    --lib "$PLATFORM" \
    --min-api 26 \
    --output "$OUT/dex" \
    "$OUT/classes/ltd/gofor/kward/MainActivity.class"

cp "$OUT/app-unsigned.apk" "$OUT/app.apk"
( cd "$OUT" && zip -q -j app.apk dex/classes.dex )

"$BUILD_TOOLS/zipalign" -f 4 "$OUT/app.apk" "$OUT/app-aligned.apk"

if [[ ! -f "$KEYSTORE" ]]; then
    keytool -genkeypair \
        -keystore "$KEYSTORE" \
        -storepass android -keypass android \
        -alias androiddebugkey \
        -keyalg RSA -keysize 2048 -validity 10000 \
        -dname "CN=Android Debug,O=Android,C=US" >/dev/null 2>&1
fi

"$BUILD_TOOLS/apksigner" sign \
    --ks "$KEYSTORE" \
    --ks-pass pass:android \
    --key-pass pass:android \
    --out "$OUT/kward.apk" \
    "$OUT/app-aligned.apk"

"$BUILD_TOOLS/apksigner" verify "$OUT/kward.apk"
echo "built: $OUT/kward.apk"
