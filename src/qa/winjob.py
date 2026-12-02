"""Windows only: stop a process together with every process it started.

On Linux and macOS the tool puts each command into its own process group
and kills the whole group. Windows has no process groups of that kind.
The matching Windows feature is a "job object": every process that is
started inside a job belongs to it, and ending the job ends them all.

All functions are safe to call on any system. On a system that is not
Windows they do nothing.
"""

from __future__ import annotations

import ctypes
import os
from typing import Any

_KILL_ON_JOB_CLOSE = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
_EXTENDED_LIMIT_INFORMATION = 9  # JobObjectExtendedLimitInformation
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_EXIT_CODE_KILLED = 1
_SNAP_THREADS = 0x00000004  # TH32CS_SNAPTHREAD
_THREAD_SUSPEND_RESUME = 0x0002
_RESUME_FAILED = 0xFFFFFFFF  # (DWORD)-1


class _ThreadEntry(ctypes.Structure):  # THREADENTRY32
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ThreadID", ctypes.c_uint32),
        ("th32OwnerProcessID", ctypes.c_uint32),
        ("tpBasePri", ctypes.c_long),
        ("tpDeltaPri", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
    ]


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _kernel32() -> Any:
    """The Windows system library, with the exact types of each call.

    The types matter: a handle is 64 bits wide, and without them ctypes
    would cut it to 32 bits.
    """
    handle, flag, number = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32
    lib = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    lib.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    lib.CreateJobObjectW.restype = handle
    lib.SetInformationJobObject.argtypes = [handle, ctypes.c_int, ctypes.c_void_p, number]
    lib.SetInformationJobObject.restype = flag
    lib.OpenProcess.argtypes = [number, flag, number]
    lib.OpenProcess.restype = handle
    lib.AssignProcessToJobObject.argtypes = [handle, handle]
    lib.AssignProcessToJobObject.restype = flag
    lib.TerminateJobObject.argtypes = [handle, number]
    lib.TerminateJobObject.restype = flag
    lib.CloseHandle.argtypes = [handle]
    lib.CloseHandle.restype = flag
    lib.CreateToolhelp32Snapshot.argtypes = [number, number]
    lib.CreateToolhelp32Snapshot.restype = handle
    lib.Thread32First.argtypes = [handle, ctypes.POINTER(_ThreadEntry)]
    lib.Thread32First.restype = flag
    lib.Thread32Next.argtypes = [handle, ctypes.POINTER(_ThreadEntry)]
    lib.Thread32Next.restype = flag
    lib.OpenThread.argtypes = [number, flag, number]
    lib.OpenThread.restype = handle
    lib.ResumeThread.argtypes = [handle]
    lib.ResumeThread.restype = number
    return lib


def new_job() -> int | None:
    """Make an empty job. Its processes end when the job is ended, and
    also when this program ends for any reason.

    Returns None when this is not Windows or Windows refuses.
    """
    if os.name != "nt":
        return None
    lib = _kernel32()
    job = lib.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = _ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
    done = lib.SetInformationJobObject(
        job, _EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
    )
    if not done:
        lib.CloseHandle(job)
        return None
    return int(job)


def add_process(job: int, pid: int) -> bool:
    """Put the running process ``pid`` into the job. Processes that it
    starts from now on are in the job too. Returns False if it failed."""
    if os.name != "nt":
        return False
    lib = _kernel32()
    process = lib.OpenProcess(_PROCESS_TERMINATE | _PROCESS_SET_QUOTA, 0, pid)
    if not process:
        return False
    try:
        return bool(lib.AssignProcessToJobObject(job, process))
    finally:
        lib.CloseHandle(process)


def resume(pid: int) -> bool:
    """Let a process that was started suspended (CREATE_SUSPENDED) run.

    Start a process suspended, put it into a job, then resume it: so it
    is in the job before it runs, and every process it starts is in the
    job too. Returns False if it failed (the process still waits then).
    """
    if os.name != "nt":
        return False
    lib = _kernel32()
    snapshot = lib.CreateToolhelp32Snapshot(_SNAP_THREADS, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:  # INVALID_HANDLE_VALUE
        return False
    resumed = False
    try:
        entry = _ThreadEntry()
        entry.dwSize = ctypes.sizeof(entry)
        more = lib.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32OwnerProcessID == pid:
                thread = lib.OpenThread(_THREAD_SUSPEND_RESUME, 0, entry.th32ThreadID)
                if thread:
                    try:
                        if lib.ResumeThread(thread) != _RESUME_FAILED:
                            resumed = True
                    finally:
                        lib.CloseHandle(thread)
            more = lib.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        lib.CloseHandle(snapshot)
    return resumed


def end_job(job: int) -> None:
    """Stop every process in the job, then give the job back to Windows."""
    if os.name != "nt":
        return
    lib = _kernel32()
    lib.TerminateJobObject(job, _EXIT_CODE_KILLED)
    lib.CloseHandle(job)
