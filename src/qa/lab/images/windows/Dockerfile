# The Windows test machine of QA Bot: the Linux test machine with Wine.
#
# Wine runs most ordinary Windows programs (.exe, .msi) on Linux. It is not Windows:
# large .NET (WPF) programs, games with anti-cheat and drivers may not work.
FROM qa-lab/linux:1

USER root
ENV DEBIAN_FRONTEND=noninteractive
RUN dpkg --add-architecture i386 \
 && apt-get update \
 && apt-get install --yes --no-install-recommends wine wine64 wine32:i386 \
 && rm -rf /var/lib/apt/lists/*

USER tester
# Make the Windows folder once, here, so a test does not wait for it. No Mono or Gecko
# download is asked for (the machine has no network when it runs).
ENV WINEDEBUG=-all WINEDLLOVERRIDES="mscoree,mshtml="
RUN xvfb-run --auto-servernum wineboot --init && wineserver --wait
