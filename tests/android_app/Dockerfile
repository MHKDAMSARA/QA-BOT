# The tools that build tests/android_app into an APK, without Gradle: the Android SDK
# (platform 34, build tools 34) and a JDK. Only for the tests of QA Bot.
# Each download is its own layer, so a slow or broken connection does not start over.
FROM debian:bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get -o Acquire::Retries=5 update \
 && apt-get -o Acquire::Retries=5 install --yes --no-install-recommends openjdk-17-jdk-headless unzip zip wget ca-certificates \
 && rm -rf /var/lib/apt/lists/*
ENV ANDROID_HOME=/sdk
RUN mkdir -p /sdk/cmdline-tools \
 && wget --tries=10 --timeout=60 --progress=dot:giga -O /tmp/tools.zip https://dl.google.com/android/repository/commandlinetools-linux-11076708_latest.zip \
 && unzip -q /tmp/tools.zip -d /sdk/cmdline-tools && mv /sdk/cmdline-tools/cmdline-tools /sdk/cmdline-tools/latest && rm /tmp/tools.zip
RUN yes | /sdk/cmdline-tools/latest/bin/sdkmanager --sdk_root=/sdk --licenses > /tmp/licenses.txt || (tail -20 /tmp/licenses.txt; exit 1)
RUN /sdk/cmdline-tools/latest/bin/sdkmanager --sdk_root=/sdk "platforms;android-34"
RUN /sdk/cmdline-tools/latest/bin/sdkmanager --sdk_root=/sdk "build-tools;34.0.0"
COPY build.sh /usr/local/bin/build-apk
RUN sed -i 's/\r$//' /usr/local/bin/build-apk && chmod 755 /usr/local/bin/build-apk
ENTRYPOINT ["/usr/local/bin/build-apk"]
