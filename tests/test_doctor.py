from __future__ import annotations

import dataclasses
import os

from qa.doctor import (
    KVM_PATH,
    MEMINFO_PATH,
    NVIDIA_QUERY,
    DoctorReport,
    Feature,
    Probes,
    collect,
    guess_profile,
    parse_meminfo_gb,
    parse_nvidia_vram_gb,
    real_probes,
    render_text,
)
from qa.models import Profile

GB_IN_KB = 1024 * 1024


def fake_machine(
    *,
    tools: tuple[str, ...] = (),
    ram_gb: float | None = 32.0,
    vram_mib: tuple[int, ...] | None = None,
    kvm: bool = False,
    root: bool = False,
    cores: int | None = 8,
    os_name: str = "Linux",
) -> Probes:
    """Describe a machine. vram_mib=None means: no nvidia-smi at all."""
    present = set(tools) | ({"nvidia-smi"} if vram_mib is not None else set())
    meminfo = None if ram_gb is None else f"MemTotal: {int(ram_gb * GB_IN_KB)} kB\nMemFree: 5 kB\n"

    def run(argv: list[str]) -> str | None:
        assert argv == list(NVIDIA_QUERY)
        assert vram_mib is not None, "nvidia-smi must not be started when it is not on PATH"
        return "".join(f"{size}\n" for size in vram_mib)

    return Probes(
        which=lambda name: f"/usr/bin/{name}" if name in present else None,
        exists=lambda path: kvm and path == KVM_PATH,
        read_text=lambda path: meminfo if path == MEMINFO_PATH else None,
        run=run,
        is_root=lambda: root,
        os_name=lambda: os_name,
        cpu_count=lambda: cores,
    )


def feature(report: DoctorReport, name: str) -> Feature:
    return next(item for item in report.features if item.name == name)


def test_machine_with_no_tools_at_all() -> None:
    report = collect(fake_machine(ram_gb=8.0, cores=4))
    assert not any(report.tools.values())
    assert report.capabilities == []
    assert report.profile is Profile.NONE
    assert all(not item.on for item in report.features)
    container = feature(report, "tests and scanners in a container")
    assert "sandbox: none is the only choice, not isolated" in container.reason
    assert "not found" in feature(report, "scanner opengrep").reason
    assert not feature(report, "LLM steps").on
    assert any("podman was not found" in warning for warning in report.warnings)


def test_laptop_without_gpu() -> None:
    report = collect(fake_machine(tools=("git", "podman", "gitleaks"), ram_gb=15.5))
    assert report.machine.gpu_vram_gb is None
    assert report.machine.ram_gb == 15.5
    assert report.profile is Profile.CPU_SMALL
    assert report.capabilities == ["container"]
    assert feature(report, "tests and scanners in a container").on
    assert not feature(report, "gVisor sandbox").on
    assert feature(report, "scanner gitleaks").on
    assert not feature(report, "scanner betterleaks").on
    for name in ("active scans", "code fuzzing", "Android emulator"):
        assert not feature(report, name).on
        assert KVM_PATH in feature(report, name).reason
    assert report.warnings == []


def test_gpu_with_12_gb_takes_the_largest_card() -> None:
    report = collect(fake_machine(tools=("podman",), vram_mib=(8192, 12288)))
    assert report.machine.gpu_vram_gb == 12.0
    assert report.profile is Profile.GPU_8_12
    assert report.capabilities == ["container", "gpu"]
    llm = feature(report, "LLM steps")
    assert llm.on and "Nothing is measured yet" in llm.reason


def test_gpu_with_24_gb_and_full_sandbox() -> None:
    # A real "24 GB" card reports 24564 MiB, a little under 24 GB.
    probes = fake_machine(tools=("podman", "runsc", "adb"), vram_mib=(24564,), kvm=True)
    report = collect(probes)
    assert report.profile is Profile.GPU_24
    assert report.capabilities == ["container", "gvisor", "kvm", "adb", "gpu"]
    assert feature(report, "gVisor sandbox").on
    assert feature(report, "code fuzzing").on
    assert report.kvm


def test_runsc_without_podman_is_not_gvisor() -> None:
    report = collect(fake_machine(tools=("runsc",)))
    assert not feature(report, "gVisor sandbox").on
    assert "gvisor" not in report.capabilities


def test_root_user_gets_a_warning() -> None:
    report = collect(fake_machine(tools=("podman",), root=True))
    assert report.is_root
    assert any("own user without special rights" in warning for warning in report.warnings)
    assert not collect(fake_machine(tools=("podman",))).is_root


def test_low_ram_and_few_cores() -> None:
    report = collect(fake_machine(tools=("podman",), ram_gb=4.0, cores=2))
    assert report.profile is Profile.NONE
    text = " ".join(report.warnings)
    assert "Less than 8 GB RAM" in text and "Fewer than 4 CPU cores" in text
    assert text.count("slow or may not work. Not tested.") == 2


def test_ram_is_unknown_outside_linux() -> None:
    report = collect(fake_machine(tools=("podman",), os_name="Darwin"))
    assert report.machine.ram_gb is None
    assert report.profile is Profile.NONE
    assert any("RAM size is unknown" in warning for warning in report.warnings)


def test_broken_nvidia_smi_means_no_gpu() -> None:
    probes = fake_machine(vram_mib=(), ram_gb=32.0)
    assert collect(probes).machine.gpu_vram_gb is None
    assert parse_nvidia_vram_gb("NVIDIA-SMI has failed\n") is None
    assert parse_nvidia_vram_gb("0\n") is None


def test_profile_table() -> None:
    assert guess_profile(64.0, None) is Profile.CPU_SMALL
    assert guess_profile(12.0, None) is Profile.NONE
    assert guess_profile(None, None) is Profile.NONE
    assert guess_profile(8.0, 4.0) is Profile.NONE  # small card, small RAM
    assert guess_profile(32.0, 4.0) is Profile.CPU_SMALL
    assert guess_profile(8.0, 8.0) is Profile.GPU_8_12
    assert guess_profile(8.0, 15.0) is Profile.GPU_8_12
    assert guess_profile(8.0, 16.0) is Profile.GPU_16
    assert guess_profile(8.0, 23.0) is Profile.GPU_16
    assert guess_profile(8.0, 48.0) is Profile.GPU_48_PLUS


def test_meminfo_parser_ignores_bad_text() -> None:
    assert parse_meminfo_gb("MemFree: 1 kB\nMemTotal:   16777216 kB\n") == 16.0
    assert parse_meminfo_gb("MemTotal: lots kB\n") is None
    assert parse_meminfo_gb("") is None


def test_os_name_is_cleaned_before_it_is_shown() -> None:
    report = collect(fake_machine(os_name="Evil\x1b[31m\nWarnings"))
    assert report.machine.os_name == "Evil31mWarnings"


def test_render_text_shows_on_off_lines_with_reasons() -> None:
    probes = fake_machine(tools=("git", "podman", "opengrep"), ram_gb=4.0, root=True)
    text = render_text(collect(probes))
    assert "  ON  tests and scanners in a container: podman was found." in text
    assert "  OFF gVisor sandbox: runsc (gVisor) was not found." in text
    assert f"  OFF active scans: {KVM_PATH} was not found. This feature needs a microVM." in text
    assert "  ON  scanner opengrep: opengrep was found." in text
    assert "  OFF scanner semgrep: semgrep was not found." in text
    assert "  OFF LLM steps: Profile none" in text
    assert "Profile: none" in text
    assert "found: git, podman, opengrep" in text
    assert "RAM: 4.0 GB" in text and "GPU memory: none found" in text
    assert "running as root: yes" in text
    assert "Nothing is measured yet." in text
    assert "Only NVIDIA cards are detected in this version." in text
    assert "  - You are root." in text


def test_render_text_without_podman_says_not_isolated() -> None:
    text = render_text(collect(fake_machine()))
    assert "sandbox: none is the only choice, not isolated" in text
    assert "Capabilities: none" in text


def test_windows_machine_has_ram_but_no_sandbox() -> None:
    # podman and runsc are installed, but on Windows they do not give a sandbox.
    linux_like = fake_machine(tools=("git", "podman", "runsc"), os_name="Windows", ram_gb=64.0)
    probes = dataclasses.replace(linux_like, windows_ram_gb=lambda: 15.9)
    report = collect(probes)
    assert report.machine.ram_gb == 15.9  # from Windows, not from /proc/meminfo
    assert report.profile is Profile.CPU_SMALL
    assert report.capabilities == []
    assert not feature(report, "tests and scanners in a container").on
    assert not feature(report, "gVisor sandbox").on
    text = render_text(report)
    assert "  OFF tests and scanners in a container: The container sandbox needs Linux." in text
    assert "  OFF gVisor sandbox: gVisor needs Linux." in text
    assert "nothing runs isolated here" in text
    assert "podman was not found" not in text


def test_windows_machine_with_unknown_ram() -> None:
    report = collect(fake_machine(os_name="Windows"))
    assert report.machine.ram_gb is None
    assert report.profile is Profile.NONE
    assert any("RAM size is unknown" in warning for warning in report.warnings)


def test_real_probes_work_on_this_machine() -> None:
    probes = real_probes()
    assert probes.which("definitely-not-a-real-tool-xyz") is None
    assert probes.run(["definitely-not-a-real-tool-xyz"]) is None
    assert probes.read_text("/definitely/not/a/file") is None
    assert not probes.exists("/definitely/not/a/file")
    ram = probes.windows_ram_gb()
    if os.name == "nt":
        assert ram is not None and ram > 0.5
    else:
        assert ram is None
    report = collect()
    assert report.machine.cpu_cores is None or report.machine.cpu_cores > 0
    assert render_text(report).startswith("Machine\n")
