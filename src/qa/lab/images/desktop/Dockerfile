FROM debian:bookworm-slim AS system
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get -o Acquire::Retries=5 update \
 && apt-get -o Acquire::Retries=5 install --yes --no-install-recommends \
      xvfb xauth x11-utils x11-xserver-utils fluxbox xdotool wmctrl imagemagick \
      tesseract-ocr tesseract-ocr-eng \
      python3 python3-tk \
      fonts-dejavu-core fonts-liberation procps ca-certificates \
      libgtk-3-0 libnss3 libasound2 libgbm1 libxss1 libxtst6 libsecret-1-0 libnotify4 libxkbfile1 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 1000 --shell /bin/sh tester \
 && mkdir -p /home/tester/app /home/tester/.fluxbox \
 && chown -R tester:tester /home/tester
ENV DISPLAY=:99 HOME=/home/tester LANG=C.UTF-8

FROM system AS wine-system
RUN dpkg --add-architecture i386 \
 && apt-get -o Acquire::Retries=5 update \
 && apt-get -o Acquire::Retries=5 install --yes --no-install-recommends wine wine64 wine32:i386 \
 && rm -rf /var/lib/apt/lists/*
USER tester
WORKDIR /home/tester
ENV WINEDEBUG=-all WINEDLLOVERRIDES="mscoree,mshtml="
RUN xvfb-run --auto-servernum wineboot --init && wineserver --wait
USER root

FROM system AS linux
COPY qa-screen /usr/local/bin/qa-screen
COPY start.sh /usr/local/bin/qa-start
COPY fluxbox-init /home/tester/.fluxbox/init
RUN sed -i 's/\r$//' /usr/local/bin/qa-screen /usr/local/bin/qa-start /home/tester/.fluxbox/init \
 && chmod 755 /usr/local/bin/qa-screen /usr/local/bin/qa-start \
 && chown -R tester:tester /home/tester/.fluxbox
USER tester
WORKDIR /home/tester
CMD ["/usr/local/bin/qa-start"]

FROM wine-system AS windows
COPY qa-screen /usr/local/bin/qa-screen
COPY start.sh /usr/local/bin/qa-start
COPY fluxbox-init /home/tester/.fluxbox/init
RUN sed -i 's/\r$//' /usr/local/bin/qa-screen /usr/local/bin/qa-start /home/tester/.fluxbox/init \
 && chmod 755 /usr/local/bin/qa-screen /usr/local/bin/qa-start \
 && chown -R tester:tester /home/tester/.fluxbox
USER tester
WORKDIR /home/tester
CMD ["/usr/local/bin/qa-start"]
