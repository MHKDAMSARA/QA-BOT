"""qa doctor, first version: it only LOOKS at the machine.

It measures no model speed (that comes in Phase 2). The profile is a first
guess from the table in PLAN.md, section 5. Nothing is measured.
"""

from __future__ import annotations

import ctypes
import os
import platform
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from qa.models import Profile

SCANNERS = ("opengrep", "semgrep", "osv-scanner", "betterleaks", "gitleaks")
TOOLS = ("git", "podman", "runsc", "adb", "node", "java")


def _real_ram_gb() -> float | None:
    try:
        if os.name == "nt":

            class _Mem(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                    (n, ctypes.c_ulonglong) for n in ("total", "avail", "tp", "ap", "tv", "av", "ext")
                ]

            mem = _Mem()
            mem.length = ctypes.sizeof(_Mem)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):  # type: ignore[attr-defined]
                return mem.total / 1024**3
            return None
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) / 1024**2
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _real_vram_gb() -> float | None:
    """Largest NVIDIA card, in GB. Other GPU makers are not detected yet."""
    if shutil.which("nvidia-smi") is None:
        return None
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=15, check=False,
        ).stdout
        values = [float(v) for v in out.split() if v.strip()]
        return max(values) / 1024 if values else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _real_is_root() -> bool:
    geteuid = getattr(os, "geteuid", None)
    return geteuid is not None and geteuid() == 0


@dataclass
class Probes:
    """How the doctor looks at the machine. Tests give fake ones."""

    which: Callable[[str], str | None] = shutil.which
    os_name: Callable[[], str] = platform.system
    cpu_cores: Callable[[], int | None] = os.cpu_count
    ram_gb: Callable[[], float | None] = _real_ram_gb
    vram_gb: Callable[[], float | None] = _real_vram_gb
    has_kvm: Callable[[], bool] = lambda: Path("/dev/kvm").exists()
    is_root: Callable[[], bool] = _real_is_root


class Feature(BaseModel):
    name: str
    on: bool
    reason: str


class DoctorReport(BaseModel):
    os_name: str
    cpu_cores: int | None
    ram_gb: float | None
    vram_gb: float | None
    tools: dict[str, bool] = Field(default_factory=dict)
    has_kvm: bool = False
    is_root: bool = False
    profile: Profile = Profile.NONE
    capabilities: list[str] = Field(default_factory=list)
    features: list[Feature] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def guess_profile(ram_gb: float | None, vram_gb: float | None) -> Profile:
    if vram_gb is not None:
        if vram_gb >= 46:
            return Profile.GPU_48_PLUS
        if vram_gb >= 23:
            return Profile.GPU_24
        if vram_gb >= 15:
            return Profile.GPU_16
        if vram_gb >= 7.5:
            return Profile.GPU_8_12
    if ram_gb is not None and ram_gb >= 15:
        return Profile.CPU_SMALL
    return Profile.NONE


def collect(probes: Probes | None = None) -> DoctorReport:
    p = probes or Probes()
    tools = {name: p.which(name) is not None for name in (*TOOLS, *SCANNERS)}
    os_name = p.os_name() or "unknown"
    linux = os_name == "Linux"
    ram, vram = p.ram_gb(), p.vram_gb()
    cores = p.cpu_cores()
    report = DoctorReport(
        os_name=os_name, cpu_cores=cores, ram_gb=ram, vram_gb=vram, tools=tools,
        has_kvm=p.has_kvm(), is_root=p.is_root(), profile=guess_profile(ram, vram),
    )
    container = linux and tools["podman"]
    gvisor = container and tools["runsc"]
    caps = [
        name
        for name, present in (
            ("container", container), ("gvisor", gvisor), ("kvm", report.has_kvm),
            ("adb", tools["adb"]), ("gpu", vram is not None),
        )
        if present
    ]
    report.capabilities = caps

    f = report.features
    if container:
        f.append(Feature(name="Tests and scanners in a container", on=True, reason="podman is installed."))
    elif linux:
        f.append(Feature(name="Tests and scanners in a container", on=False,
                         reason='podman is not installed. Only backend "none" works: commands are not isolated.'))
    else:
        f.append(Feature(name="Tests and scanners in a container", on=False,
                         reason=f'The container sandbox needs Linux, this is {os_name}. '
                                'Use a Linux virtual machine or WSL2. Here only backend "none" works: not isolated.'))
    f.append(Feature(name="gVisor sandbox", on=gvisor,
                     reason="runsc is installed." if gvisor else "runsc (gVisor) was not found. Code written by an LLM stays OFF."))
    f.append(Feature(name="MicroVM features (active scans, code fuzzing, Android emulator)", on=report.has_kvm,
                     reason="/dev/kvm exists." if report.has_kvm else "There is no /dev/kvm on this machine."))
    for name in SCANNERS:
        f.append(Feature(name=f"Scanner {name}", on=tools[name],
                         reason="It is installed." if tools[name] else "It is not installed."))
    f.append(Feature(name="LLM steps", on=False, reason="They are not built yet (Phase 2)."))

    w = report.warnings
    if not tools["git"]:
        w.append("git is not installed. The tool needs git.")
    if report.is_root:
        w.append("You are root. Run the tool as its own user without special rights.")
    if (cores is not None and cores < 4) or (ram is not None and ram < 7.5):
        w.append("This machine is below about 4 cores / 8 GB RAM. The tool may be slow. This size is not tested.")
    if ram is None:
        w.append("The amount of RAM could not be read on this system.")
    w.append("Only NVIDIA GPUs are detected in this version.")
    w.append("The profile is a first guess. Nothing is measured yet.")
    return report


def _num(value: float | None, unit: str) -> str:
    return "unknown" if value is None else f"{value:.0f} {unit}"


def render_text(report: DoctorReport) -> str:
    lines = [
        "qa doctor",
        "",
        f"System:   {report.os_name}",
        f"CPU:      {report.cpu_cores if report.cpu_cores is not None else 'unknown'} cores",
        f"RAM:      {_num(report.ram_gb, 'GB')}",
        f"GPU VRAM: {_num(report.vram_gb, 'GB') if report.vram_gb is not None else 'no NVIDIA GPU found'}",
        f"Profile:  {report.profile.value} (first guess, not measured)",
        f"Can do:   {', '.join(report.capabilities) or 'nothing special'}",
        "",
        "Features:",
    ]
    lines += [f"  [{'ON ' if x.on else 'OFF'}] {x.name} - {x.reason}" for x in report.features]
    lines += ["", "Notes:"] + [f"  - {text}" for text in report.warnings]
    return "\n".join(lines)
