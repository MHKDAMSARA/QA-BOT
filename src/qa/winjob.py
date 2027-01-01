from __future__ import annotations

import ctypes
import os
from typing import Any

_KILL_ON_JOB_CLOSE = 0x2000
_EXTENDED_LIMIT_INFORMATION = 9
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_EXIT_CODE_KILLED = 1
_SNAP_THREADS = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002
_RESUME_FAILED = 0xFFFFFFFF


class _ThreadEntry(ctypes.Structure):
    _fields_ = [
        ('dwSize', ctypes.c_uint32),
        ('cntUsage', ctypes.c_uint32),
        ('th32ThreadID', ctypes.c_uint32),
        ('th32OwnerProcessID', ctypes.c_uint32),
        ('tpBasePri', ctypes.c_long),
        ('tpDeltaPri', ctypes.c_long),
        ('dwFlags', ctypes.c_uint32),
    ]


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ('PerProcessUserTimeLimit', ctypes.c_int64),
        ('PerJobUserTimeLimit', ctypes.c_int64),
        ('LimitFlags', ctypes.c_uint32),
        ('MinimumWorkingSetSize', ctypes.c_size_t),
        ('MaximumWorkingSetSize', ctypes.c_size_t),
        ('ActiveProcessLimit', ctypes.c_uint32),
        ('Affinity', ctypes.c_size_t),
        ('PriorityClass', ctypes.c_uint32),
        ('SchedulingClass', ctypes.c_uint32),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ('ReadOperationCount', ctypes.c_uint64),
        ('WriteOperationCount', ctypes.c_uint64),
        ('OtherOperationCount', ctypes.c_uint64),
        ('ReadTransferCount', ctypes.c_uint64),
        ('WriteTransferCount', ctypes.c_uint64),
        ('OtherTransferCount', ctypes.c_uint64),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ('BasicLimitInformation', _BasicLimits),
        ('IoInfo', _IoCounters),
        ('ProcessMemoryLimit', ctypes.c_size_t),
        ('JobMemoryLimit', ctypes.c_size_t),
        ('PeakProcessMemoryUsed', ctypes.c_size_t),
        ('PeakJobMemoryUsed', ctypes.c_size_t),
    ]


def _kernel32() -> Any:
    handle, flag, number = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32
    lib = ctypes.WinDLL('kernel32', use_last_error=True)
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
    if os.name != 'nt':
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
    if os.name != 'nt':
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
    if os.name != 'nt':
        return False
    lib = _kernel32()
    snapshot = lib.CreateToolhelp32Snapshot(_SNAP_THREADS, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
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
    if os.name != 'nt':
        return
    lib = _kernel32()
    lib.TerminateJobObject(job, _EXIT_CODE_KILLED)
    lib.CloseHandle(job)
