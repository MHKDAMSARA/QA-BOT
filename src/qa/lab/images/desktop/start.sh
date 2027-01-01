#!/bin/sh
set -eu
size="${QA_SCREEN:-1280x800}"
Xvfb :99 -screen 0 "${size}x24" -nolisten tcp -ac >/tmp/xvfb.log 2>&1 &
i=0
while [ "$i" -lt 100 ] && ! xdpyinfo -display :99 >/dev/null 2>&1; do
    sleep 0.1
    i=$((i + 1))
done
fluxbox >/tmp/fluxbox.log 2>&1 &
(sleep 1 && xsetroot -solid "#e9eff6") &
exec sleep infinity
