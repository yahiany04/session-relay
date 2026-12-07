"""Windows process identity checks for an Orca handoff already shutting down."""
from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess

from accounts import codex_binary
from local_rpc import HIDDEN


def find_shutdown_process(sid):
    """Find one local Codex resume process for this chat, with no live children."""
    if os.name!='nt':
        return None
    script=r"""
$ErrorActionPreference = 'Stop'
$all = @(Get-CimInstance Win32_Process)
$matches = @($all | Where-Object { $_.Name -eq 'codex.exe' -and $_.CommandLine -match $env:SESSION_RELAY_RESUME_PATTERN })
if ($matches.Count -ne 1) { return }
$p = $matches[0]
if ($p.ExecutablePath -ne $env:SESSION_RELAY_CODEX_BINARY -or ($all | Where-Object ParentProcessId -eq $p.ProcessId)) { return }
$parent = $all | Where-Object ProcessId -eq $p.ParentProcessId
if ($parent.Name -notin @('powershell.exe','pwsh.exe') -or $parent.CreationDate -gt $p.CreationDate) { return }
@{pid=[int]$p.ProcessId; started=$p.CreationDate.ToFileTimeUtc()} | ConvertTo-Json -Compress
"""
    pattern=r'(?:^|\s)"?resume"?\s+"?'+re.escape(sid)+r'"?(?:\s|$)'
    try:
        result=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',script],
            env={**os.environ,'SESSION_RELAY_RESUME_PATTERN':pattern,
                'SESSION_RELAY_CODEX_BINARY':str(codex_binary())},
            capture_output=True,text=True,creationflags=HIDDEN,timeout=10,check=True)
        process=json.loads(result.stdout) if result.stdout.strip() else None
        if isinstance(process,dict) and all(type(process.get(k)) is int and process[k]>0 for k in ('pid','started')):
            return process
    except (OSError,ValueError,subprocess.SubprocessError):
        pass
    return None


def terminate_shutdown_process(process):
    """Pin the Windows process handle and check its birth time before closing it."""
    return _check_shutdown_process(process, terminate=True)


def shutdown_process_exited(process):
    """Check whether the exact process recorded in the quit receipt is gone."""
    return _check_shutdown_process(process, terminate=False)


def _check_shutdown_process(process, *, terminate):
    if os.name!='nt':
        return False
    from ctypes import wintypes

    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
    kernel.OpenProcess.restype=wintypes.HANDLE
    kernel.GetProcessTimes.argtypes=[wintypes.HANDLE]+[ctypes.POINTER(wintypes.FILETIME)]*4
    kernel.TerminateProcess.argtypes=[wintypes.HANDLE,wintypes.UINT]
    kernel.WaitForSingleObject.argtypes=[wintypes.HANDLE,wintypes.DWORD]
    kernel.WaitForSingleObject.restype=wintypes.DWORD
    kernel.CloseHandle.argtypes=[wintypes.HANDLE]
    access=0x1001 if terminate else 0x101000
    handle=kernel.OpenProcess(access,False,process['pid'])
    if not handle:
        return not terminate and ctypes.get_last_error()==87  # ERROR_INVALID_PARAMETER
    try:
        created,exited,kernel_time,user_time=(wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle,ctypes.byref(created),ctypes.byref(exited),
                ctypes.byref(kernel_time),ctypes.byref(user_time)):
            return False
        started=(created.dwHighDateTime<<32)|created.dwLowDateTime
        # CIM timestamps have microsecond precision (10 Windows clock ticks).
        matches=abs(started-process['started'])<10
        if terminate:return matches and bool(kernel.TerminateProcess(handle,1))
        return not matches or kernel.WaitForSingleObject(handle,0)==0
    finally:
        kernel.CloseHandle(handle)
