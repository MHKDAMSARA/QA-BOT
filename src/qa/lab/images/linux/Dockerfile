# The Linux test machine of QA Bot.
#
# A virtual screen (Xvfb), a small window manager (Fluxbox), the tools that see and use
# the screen (xdotool, wmctrl, ImageMagick, Tesseract OCR), Python with Tk, the common
# libraries of desktop apps (GTK 3, NSS, ALSA), and one user without rights. The lab
# runs it with no network, so an app under test cannot reach anything.
FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install --yes --no-install-recommends \
      xvfb xauth x11-utils x11-xserver-utils fluxbox xdotool wmctrl imagemagick \
      tesseract-ocr tesseract-ocr-eng \
      python3 python3-tk \
      fonts-dejavu-core fonts-liberation procps ca-certificates \
      libgtk-3-0 libnss3 libasound2 libgbm1 libxss1 libxtst6 libsecret-1-0 libnotify4 libxkbfile1 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 1000 --shell /bin/sh tester \
 && mkdir -p /home/tester/app /home/tester/.fluxbox

COPY qa-screen /usr/local/bin/qa-screen
COPY start.sh /usr/local/bin/qa-start
COPY fluxbox-init /home/tester/.fluxbox/init
# The files may come from a Windows checkout with CRLF line ends.
RUN sed -i 's/\r$//' /usr/local/bin/qa-screen /usr/local/bin/qa-start /home/tester/.fluxbox/init \
 && chmod 755 /usr/local/bin/qa-screen /usr/local/bin/qa-start \
 && chown -R tester:tester /home/tester

USER tester
WORKDIR /home/tester
ENV DISPLAY=:99 HOME=/home/tester LANG=C.UTF-8
CMD ["/usr/local/bin/qa-start"]
