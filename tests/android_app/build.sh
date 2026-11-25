#!/bin/sh
# Build /app (AndroidManifest.xml, src/) into /out/contactbook.apk: aapt2, javac, d8, zipalign, apksigner.
set -eu
TOOLS=/sdk/build-tools/34.0.0
JAR=/sdk/platforms/android-34/android.jar
WORK=$(mktemp -d)
"$TOOLS/aapt2" link -o "$WORK/base.apk" -I "$JAR" --manifest /app/AndroidManifest.xml --min-sdk-version 24 --target-sdk-version 34
mkdir -p "$WORK/classes" "$WORK/dex"
javac --release 11 -classpath "$JAR" -d "$WORK/classes" $(find /app/src -name '*.java')
"$TOOLS/d8" --lib "$JAR" --min-api 24 --output "$WORK/dex" $(find "$WORK/classes" -name '*.class')
cp "$WORK/base.apk" "$WORK/unsigned.apk"
(cd "$WORK/dex" && zip -q -u "$WORK/unsigned.apk" classes.dex)
"$TOOLS/zipalign" -f 4 "$WORK/unsigned.apk" "$WORK/aligned.apk"
keytool -genkeypair -keystore "$WORK/test.jks" -storepass qabot-test -keypass qabot-test -alias qabot -keyalg RSA -keysize 2048 \
    -validity 10000 -dname "CN=QA Bot test app" >/dev/null 2>&1
"$TOOLS/apksigner" sign --ks "$WORK/test.jks" --ks-pass pass:qabot-test --out /out/contactbook.apk "$WORK/aligned.apk"
ls -l /out/contactbook.apk
