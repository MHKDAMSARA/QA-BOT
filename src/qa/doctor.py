"""qa doctor, first version: look at this machine and say what is possible.

This version only LOOKS. It checks that a tool is on PATH; it does not start
the tool. It measures no model speed ("qa model check" does that, see
qa.modelcheck). So the profile is a first guess, and ON means "possible on
this machine", nothing more.

Every look at the machine goes through a Probes object, so tests can
describe a fake machine. Probe output is untrusted: only numbers are read
from it, and no probe text is shown to the user.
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

HOST_TOOLS: tuple[str, ...] = ("git", "podman", "runsc", "adb", "node", "java")
SCANNERS: tuple[str, ...] = ("opengrep", "semgrep", "osv-scanner", "betterleaks", "gitleaks")
MICROVM_FEATURES: tuple[str, ...] = ("active scans", "code fuzzing", "Android emulator")

NVIDIA_QUERY: tuple[str, ...] = (
    "nvidia-smi",
    "--query-gpu=memory.total",
    "--format=csv,noheader,nounits",
)
KVM_PATH = "/dev/kvm"
MEMINFO_PATH = "/proc/meminfo"
PROBE_TIMEOUT_S = 5

# A machine reports a little less memory than its label says (a "16 GB"
# laptop shows about 15.5, a "24 GB" card shows 23.99). So every limit
# below sits a little under the round number.
MIN_CORES = 4
MIN_RAM_GB = 7.0
CPU_SMALL_RAM_GB = 15.0
VRAM_SLACK_GB = 0.5
GPU_STEPS: tuple[tuple[float, Profile], ...] = (
    (48.0, Profile.GPU_48_PLUS),
    (24.0, Profile.GPU_24),
    (16.0, Profile.GPU_16),
    (8.0, Profile.GPU_8_12),
)

WINDOWS = "Windows"  # what platform.system() says there
# The sandbox mounts folders at the same path inside a Linux container. A
# Windows path cannot be mounted like that, also when podman is installed.
SANDBOX_NEEDS_LINUX = (
    "The container sandbox needs Linux. Use a Linux virtual machine or WSL2. "
    "sandbox: none is the only choice here, not isolated."
)

NOT_MEASURED = (
    "This profile is a first guess from the hardware. Nothing is measured yet. "
    'To measure the local model of a project, use "qa model check".'
)
NVIDIA_ONLY = "Only NVIDIA cards are detected in this version."
ON_MEANING = (
    "ON means: possible on this machine. Tools are only looked up on PATH, they are not started."
)


# --------------------------------------------------------------------------
# Probes
# --------------------------------------------------------------------------


def _unknown_ram() -> float | None:
    return None


@dataclass(frozen=True)
class Probes:
    """Every way the doctor looks at the machine. Tests pass fake ones."""

    which: Callable[[str], str | None]  # full path of a tool, or None
    exists: Callable[[str], bool]  # does this path exist
    read_text: Callable[[str], str | None]  # file content, or None
    run: Callable[[list[str]], str | None]  # stdout if exit code 0, else None
    is_root: Callable[[], bool]
    os_name: Callable[[], str]
    cpu_count: Callable[[], int | None]
    # Size of the memory in GB as Windows reports it. None: unknown.
    windows_ram_gb: Callable[[], float | None] = _unknown_ram


def _real_read_text(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _real_run(argv: list[str]) -> str | None:
    """Run a command without a shell, with a short time limit."""
    try:
        done = subprocess.run(  # noqa: S603 - argv is a fixed list, no shell
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=PROBE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _real_is_root() -> bool:
    geteuid = getattr(os, "geteuid", None)  # not on Windows
    return geteuid is not None and geteuid() == 0


class _WindowsMemory(ctypes.Structure):
    """The MEMORYSTATUSEX record of Windows."""

    _fields_ = [
        ("dwLength", ctypes.c_uint32),
        ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


def _real_windows_ram_gb() -> float | None:
    """Ask Windows for the size of the memory. None on other systems."""
    if os.name != "nt":
        return None
    status = _WindowsMemory()
    status.dwLength = ctypes.sizeof(_WindowsMemory)
    try:
        kernel32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined]
        if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
    except (AttributeError, OSError):
        return None
    return round(status.ullTotalPhys / (1024**3), 1)


def real_probes() -> Probes:
    return Probes(
        which=shutil.which,
        exists=lambda path: Path(path).exists(),
        read_text=_real_read_text,
        run=_real_run,
        is_root=_real_is_root,
        os_name=platform.system,
        cpu_count=os.cpu_count,
        windows_ram_gb=_real_windows_ram_gb,
    )


# --------------------------------------------------------------------------
# Report models
# --------------------------------------------------------------------------


class MachineInfo(BaseModel):
    os_name: str
    cpu_cores: int | None = None  # None: unknown
    ram_gb: float | None = None  # None: unknown
    gpu_vram_gb: float | None = None  # largest NVIDIA card. None: no card found


class Feature(BaseModel):
    name: str
    on: bool
    reason: str  # one simple sentence


class DoctorReport(BaseModel):
    machine: MachineInfo
    tools: dict[str, bool] = Field(default_factory=dict)  # tool name -> on PATH
    kvm: bool = False
    is_root: bool = False
    profile: Profile = Profile.NONE
    capabilities: list[str] = Field(default_factory=list)
    features: list[Feature] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------
# Reading the machine
# --------------------------------------------------------------------------


def parse_meminfo_gb(text: str) -> float | None:
    """Read the "MemTotal:  123 kB" line of /proc/meminfo."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "MemTotal:" and parts[1].isdecimal():
            return round(int(parts[1]) / (1024 * 1024), 1)
    return None


def parse_nvidia_vram_gb(text: str) -> float | None:
    """nvidia-smi prints one number of MiB per card. Take the largest card."""
    sizes = [int(line.strip()) for line in text.splitlines() if line.strip().isdecimal()]
    if not sizes or max(sizes) <= 0:
        return None
    return round(max(sizes) / 1024, 1)


def _clean_os_name(name: str) -> str:
    """Keep only simple characters, because this text is shown to the user."""
    kept = "".join(ch for ch in name if ch.isascii() and (ch.isalnum() or ch in " ._-"))
    return kept[:40] or "unknown"


def _read_machine(probes: Probes) -> MachineInfo:
    os_name = _clean_os_name(probes.os_name())
    cores = probes.cpu_count()
    ram: float | None = None
    if os_name == "Linux":
        text = probes.read_text(MEMINFO_PATH)
        ram = parse_meminfo_gb(text) if text is not None else None
    elif os_name == WINDOWS:
        ram = probes.windows_ram_gb()
    vram: float | None = None
    if probes.which(NVIDIA_QUERY[0]) is not None:
        out = probes.run(list(NVIDIA_QUERY))
        vram = parse_nvidia_vram_gb(out) if out is not None else None
    return MachineInfo(
        os_name=os_name,
        cpu_cores=cores if cores is not None and cores > 0 else None,
        ram_gb=ram,
        gpu_vram_gb=vram,
    )


def guess_profile(ram_gb: float | None, gpu_vram_gb: float | None) -> Profile:
    """First guess from PLAN.md section 5. Unknown RAM counts as too little."""
    if gpu_vram_gb is not None:
        for limit, profile in GPU_STEPS:
            if gpu_vram_gb >= limit - VRAM_SLACK_GB:
                return profile
    if ram_gb is not None and ram_gb >= CPU_SMALL_RAM_GB:
        return Profile.CPU_SMALL
    return Profile.NONE


# --------------------------------------------------------------------------
# Building the report
# --------------------------------------------------------------------------


def _capabilities(tools: dict[str, bool], kvm: bool, has_gpu: bool, windows: bool = False) -> list[str]:
    can_sandbox = tools["podman"] and not windows
    found = {
        "container": can_sandbox,
        "gvisor": can_sandbox and tools["runsc"],
        "kvm": kvm,
        "adb": tools["adb"],
        "gpu": has_gpu,
    }
    return [name for name, present in found.items() if present]


def _container_feature(tools: dict[str, bool], windows: bool = False) -> Feature:
    name = "tests and scanners in a container"
    if windows:
        return Feature(name=name, on=False, reason=SANDBOX_NEEDS_LINUX)
    if tools["podman"]:
        return Feature(name=name, on=True, reason="podman was found.")
    reason = "podman was not found. sandbox: none is the only choice, not isolated."
    return Feature(name=name, on=False, reason=reason)


def _gvisor_feature(tools: dict[str, bool], windows: bool = False) -> Feature:
    name = "gVisor sandbox"
    if windows:
        return Feature(name=name, on=False, reason="gVisor needs Linux.")
    if not tools["runsc"]:
        return Feature(name=name, on=False, reason="runsc (gVisor) was not found.")
    if not tools["podman"]:
        return Feature(name=name, on=False, reason="runsc was found, but podman is missing.")
    return Feature(name=name, on=True, reason="podman and runsc (gVisor) were found.")


def _microvm_features(kvm: bool) -> list[Feature]:
    if kvm:
        reason = f"{KVM_PATH} exists, so a microVM is possible."
    else:
        # PLAN.md safety rule 11: no fall back to a weaker sandbox.
        reason = f"{KVM_PATH} was not found. This feature needs a microVM."
    return [Feature(name=name, on=kvm, reason=reason) for name in MICROVM_FEATURES]


def _scanner_features(tools: dict[str, bool]) -> list[Feature]:
    features: list[Feature] = []
    for scanner in SCANNERS:
        found = tools[scanner]
        reason = f"{scanner} was found." if found else f"{scanner} was not found."
        features.append(Feature(name=f"scanner {scanner}", on=found, reason=reason))
    return features


def _llm_feature(profile: Profile) -> Feature:
    if profile is Profile.NONE:
        reason = "Profile none: no GPU was found and RAM is below 16 GB or unknown."
        return Feature(name="LLM steps", on=False, reason=reason)
    reason = f"Profile {profile.value} is a first guess. Nothing is measured yet."
    return Feature(name="LLM steps", on=True, reason=reason)


def _warnings(machine: MachineInfo, tools: dict[str, bool], is_root: bool) -> list[str]:
    warnings: list[str] = []
    if is_root:
        warnings.append(
            "You are root. Run the tool as its own user without special rights."
        )
    if machine.os_name == WINDOWS:
        warnings.append("This is Windows. The sandbox needs Linux, so nothing runs isolated here.")
    elif not tools["podman"]:
        warnings.append("podman was not found. Without it nothing runs isolated.")
    if machine.cpu_cores is not None and machine.cpu_cores < MIN_CORES:
        warnings.append(
            f"Fewer than {MIN_CORES} CPU cores. The tool is slow or may not work. Not tested."
        )
    if machine.ram_gb is not None and machine.ram_gb < MIN_RAM_GB:
        warnings.append("Less than 8 GB RAM. The tool is slow or may not work. Not tested.")
    if machine.ram_gb is None:
        warnings.append("RAM size is unknown on this system. It is read on Linux and Windows only.")
    return warnings


def collect(probes: Probes | None = None) -> DoctorReport:
    """Look at the machine. Nothing is started except the one GPU query."""
    probes = probes if probes is not None else real_probes()
    machine = _read_machine(probes)
    tools = {name: probes.which(name) is not None for name in HOST_TOOLS + SCANNERS}
    kvm = probes.exists(KVM_PATH)
    is_root = probes.is_root()
    profile = guess_profile(machine.ram_gb, machine.gpu_vram_gb)
    windows = machine.os_name == WINDOWS
    features = [
        _container_feature(tools, windows),
        _gvisor_feature(tools, windows),
        *_microvm_features(kvm),
        *_scanner_features(tools),
        _llm_feature(profile),
    ]
    return DoctorReport(
        machine=machine,
        tools=tools,
        kvm=kvm,
        is_root=is_root,
        profile=profile,
        capabilities=_capabilities(tools, kvm, machine.gpu_vram_gb is not None, windows),
        features=features,
        warnings=_warnings(machine, tools, is_root),
        notes=[NOT_MEASURED, NVIDIA_ONLY, ON_MEANING],
    )


# --------------------------------------------------------------------------
# Text output
# --------------------------------------------------------------------------


def _amount(value: float | int | None, unit: str, missing: str) -> str:
    return missing if value is None else f"{value} {unit}".strip()


def render_text(report: DoctorReport) -> str:
    machine = report.machine
    found = [name for name, present in report.tools.items() if present]
    missing = [name for name, present in report.tools.items() if not present]
    lines = [
        "Machine",
        f"  OS: {machine.os_name}",
        f"  CPU cores: {_amount(machine.cpu_cores, '', 'unknown')}",
        f"  RAM: {_amount(machine.ram_gb, 'GB', 'unknown')}",
        f"  GPU memory: {_amount(machine.gpu_vram_gb, 'GB', 'none found')}",
        "",
        "Tools",
        f"  found: {', '.join(found) or 'none'}",
        f"  not found: {', '.join(missing) or 'none'}",
        f"  {KVM_PATH}: {'yes' if report.kvm else 'no'}",
        f"  running as root: {'yes' if report.is_root else 'no'}",
        "",
        f"Profile: {report.profile.value}",
        f"Capabilities: {', '.join(report.capabilities) or 'none'}",
        "",
        "Features",
    ]
    for feature in report.features:
        state = "ON " if feature.on else "OFF"
        lines.append(f"  {state} {feature.name}: {feature.reason}")
    if report.warnings:
        lines += ["", "Warnings"]
        lines += [f"  - {warning}" for warning in report.warnings]
    lines += ["", "Notes"]
    lines += [f"  - {note}" for note in report.notes]
    return "\n".join(lines) + "\n"
