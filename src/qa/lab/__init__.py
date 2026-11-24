"""The test lab of QA Bot: fresh test machines in Docker, for apps that are not web apps.

- qa.lab.docker: a strict wrapper around the Docker command line (argument lists only).
- qa.lab.machines: the fixed machine templates (Linux desktop, Windows programs in Wine),
  their limits, and `qa lab check`.
- qa.lab.screen: one running machine with one app in it: start it, look at the screen
  (window list and OCR words), click, type, take pictures, and throw it away.

Every test case gets a new machine. A machine has no network, a memory, CPU and process
limit, no extra rights, and it is deleted after the test.
"""
