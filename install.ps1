# Standalone native Windows 11 bootstrap, Apache-2.0. Review before execution.
# Compatible with Windows PowerShell 5.1+ and PowerShell 7+.
# Trust: official GitHub HTTPS metadata + immutable release assets + SHA-256,
# not an independent publisher signature. Never fetch or execute main/latest code.
[CmdletBinding()]
param(
    [ValidateSet('stable', 'nightly')]
    [string]$Channel = 'stable',
    [string]$Workspace = '',
    [string]$DataDir = '',
    [string]$InstallDir = '',
    [switch]$Yes,
    [switch]$Check,
    [switch]$Plan,
    [switch]$NoSetup,
    [switch]$Json
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Fail-Bootstrap {
    param([Parameter(Mandatory = $true)][string]$Message)
    [Console]::Error.WriteLine("kinaiya: $Message")
    exit 1
}

function Test-IsElevated {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Test-IsReparsePointPath {
    param([Parameter(Mandatory = $true)][string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) {
        return $false
    }
    $item = Get-Item -LiteralPath $Path -Force
    return (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
}

function Test-ValidPythonCandidate {
    param([Parameter(Mandatory = $true)][string]$CandidatePath)
    if ([string]::IsNullOrWhiteSpace($CandidatePath)) {
        return $null
    }
    if ($CandidatePath -like '*\WindowsApps\*' -or $CandidatePath -like '*/WindowsApps/*') {
        return $null
    }
    if (-not (Test-Path -LiteralPath $CandidatePath -PathType Leaf)) {
        return $null
    }
    if (Test-IsReparsePointPath -Path $CandidatePath) {
        return $null
    }
    $parentDir = Split-Path -Parent $CandidatePath
    if ($parentDir -and (Test-IsReparsePointPath -Path $parentDir)) {
        return $null
    }
    $probePy = 'import json, platform, sys, venv, ensurepip; print(json.dumps(dict(ver=list(sys.version_info[:2]), machine=platform.machine(), exe=sys.executable, base=sys.base_prefix)))'
    $prevPref = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $raw = & $CandidatePath -I -c $probePy 2>$null
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($raw)) {
            return $null
        }
        $info = $raw | ConvertFrom-Json
    } catch {
        return $null
    } finally {
        $ErrorActionPreference = $prevPref
    }
    if ($null -eq $info -or $null -eq $info.ver -or $info.ver.Count -lt 2) {
        return $null
    }
    $major = [int]$info.ver[0]
    $minor = [int]$info.ver[1]
    if ($major -ne 3 -or $minor -lt 11 -or $minor -gt 14) {
        return $null
    }
    $machine = ([string]$info.machine).ToLowerInvariant()
    if ($machine -notin @('amd64', 'x86_64')) {
        return $null
    }
    $resolvedExe = [string]$info.exe
    if ($resolvedExe -like '*\WindowsApps\*' -or $resolvedExe -like '*/WindowsApps/*' -or (Test-IsReparsePointPath -Path $resolvedExe)) {
        return $null
    }
    return [pscustomobject]@{
        Executable = $resolvedExe
        BasePrefix = [string]$info.base
        Version    = "$major.$minor"
        Machine    = [string]$info.machine
    }
}

function Find-QualifiedPython {
    if (-not [string]::IsNullOrWhiteSpace($env:KINAIYA_PYTHON)) {
        $explicit = Test-ValidPythonCandidate -CandidatePath $env:KINAIYA_PYTHON
        if ($null -eq $explicit) {
            Fail-Bootstrap "KINAIYA_PYTHON ('$($env:KINAIYA_PYTHON)') is not a valid non-WindowsApps Python 3.11-3.14 x64 interpreter with venv and ensurepip."
        }
        return $explicit
    }

    $candidates = New-Object System.Collections.Generic.List[string]

    foreach ($cmdName in @('python.exe', 'python3.exe', 'python3.14.exe', 'python3.13.exe', 'python3.12.exe', 'python3.11.exe')) {
        $cmds = Get-Command $cmdName -All -ErrorAction SilentlyContinue
        foreach ($c in $cmds) {
            if ($c.Source) {
                $candidates.Add($c.Source)
            }
        }
    }

    $pyLauncher = Get-Command 'py.exe' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $pyLauncher -and $pyLauncher.Source -notlike '*\WindowsApps\*' -and -not (Test-IsReparsePointPath -Path $pyLauncher.Source)) {
        foreach ($verTag in @('-3.14', '-3.13', '-3.12', '-3.11')) {
            $prevPref = $ErrorActionPreference
            try {
                $ErrorActionPreference = 'Continue'
                $found = & $pyLauncher.Source $verTag -c "import sys; print(sys.executable)" 2>$null
                if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($found)) {
                    $candidates.Add($found.Trim())
                }
            } catch {
            } finally {
                $ErrorActionPreference = $prevPref
            }
        }
    }

    $localPyRoot = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'Programs\Python' } else { '' }
    foreach ($tag in @('Python314', 'Python313', 'Python312', 'Python311')) {
        if ($localPyRoot) {
            $candidates.Add((Join-Path (Join-Path $localPyRoot $tag) 'python.exe'))
        }
        if ($env:ProgramFiles) {
            $candidates.Add((Join-Path (Join-Path $env:ProgramFiles $tag) 'python.exe'))
        }
    }

    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($cand in $candidates) {
        if ([string]::IsNullOrWhiteSpace($cand) -or -not $seen.Add($cand)) {
            continue
        }
        $validated = Test-ValidPythonCandidate -CandidatePath $cand
        if ($null -ne $validated) {
            return $validated
        }
    }

    Fail-Bootstrap "No valid Python 3.11-3.14 x64 interpreter (with venv and ensurepip) found; WindowsApps Store stubs are rejected. Install official Python 3.11-3.14 x64 from python.org or set KINAIYA_PYTHON."
}

function Assert-SafeAbsoluteDisjointLayout {
    param(
        [Parameter(Mandatory = $true)][string]$InstallPath,
        [Parameter(Mandatory = $true)][string]$DataPath,
        [Parameter(Mandatory = $true)][string]$ConfigFilePath,
        [Parameter(Mandatory = $true)][string]$WorkspacePath,
        [Parameter(Mandatory = $true)][string]$CachePath,
        [Parameter(Mandatory = $true)][string]$BinPath
    )
    $configDir = Split-Path -Parent $ConfigFilePath
    $roots = @($InstallPath, $DataPath, $configDir, $WorkspacePath, $CachePath, $BinPath)
    $allPaths = $roots + @($ConfigFilePath)

    $protectedRoots = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $protectedTrees = New-Object System.Collections.Generic.List[string]
    foreach ($envVar in @('SystemRoot', 'ProgramFiles', 'ProgramFiles(x86)', 'ProgramData')) {
        $val = [Environment]::GetEnvironmentVariable($envVar)
        if (-not [string]::IsNullOrWhiteSpace($val)) {
            $full = [System.IO.Path]::GetFullPath($val).TrimEnd('\', '/')
            [void]$protectedRoots.Add($full)
            $protectedTrees.Add($full)
        }
    }
    if ($env:USERPROFILE) {
        $up = [System.IO.Path]::GetFullPath($env:USERPROFILE).TrimEnd('\', '/')
        [void]$protectedRoots.Add($up)
        $upParent = Split-Path -Parent $up
        if ($upParent) {
            [void]$protectedRoots.Add($upParent.TrimEnd('\', '/'))
        }
    }

    $normalizedRoots = New-Object System.Collections.Generic.List[string]
    foreach ($p in $allPaths) {
        if ([string]::IsNullOrWhiteSpace($p) -or (@($p.ToCharArray() | Where-Object { [int]$_ -lt 32 })).Count -gt 0) {
            Fail-Bootstrap "Locations must be absolute paths without control characters: $p"
        }
        if (-not [System.IO.Path]::IsPathRooted($p) -or $p.StartsWith('\\')) {
            Fail-Bootstrap "Locations must be local drive absolute paths: $p"
        }
        $full = [System.IO.Path]::GetFullPath($p)
        $cur = $full
        while ($cur) {
            if (Test-IsReparsePointPath -Path $cur) {
                Fail-Bootstrap "Locations cannot use symlink or junction reparse-point aliases: $cur"
            }
            $parent = Split-Path -Parent $cur
            if (-not $parent -or $parent -eq $cur) { break }
            $cur = $parent
        }
        $trimmed = $full.TrimEnd('\', '/')
        if ($full -match '^[A-Za-z]:\\?$' -or $protectedRoots.Contains($trimmed)) {
            Fail-Bootstrap "Refusing protected system root as Kinaiya location: $full"
        }
        foreach ($tree in $protectedTrees) {
            if ($trimmed.Equals($tree, [System.StringComparison]::OrdinalIgnoreCase) -or
                $trimmed.StartsWith($tree + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
                Fail-Bootstrap "Refusing protected system tree as Kinaiya location: $full"
            }
        }
    }

    foreach ($r in $roots) {
        $normalizedRoots.Add([System.IO.Path]::GetFullPath($r).TrimEnd('\', '/'))
    }
    for ($i = 0; $i -lt $normalizedRoots.Count; $i++) {
        for ($j = $i + 1; $j -lt $normalizedRoots.Count; $j++) {
            $a = $normalizedRoots[$i]
            $b = $normalizedRoots[$j]
            if ($a.Equals($b, [System.StringComparison]::OrdinalIgnoreCase) -or
                $a.StartsWith($b + '\', [System.StringComparison]::OrdinalIgnoreCase) -or
                $b.StartsWith($a + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
                Fail-Bootstrap "Install, data, config, workspace, cache, and bin directories must be disjoint."
            }
        }
    }

    $probeAncestor = [System.IO.Path]::GetFullPath($InstallPath)
    while ($probeAncestor -and -not (Test-Path -LiteralPath $probeAncestor)) {
        $parent = Split-Path -Parent $probeAncestor
        if (-not $parent -or $parent -eq $probeAncestor) { break }
        $probeAncestor = $parent
    }
    $driveRoot = [System.IO.Path]::GetPathRoot($probeAncestor)
    $driveInfo = New-Object System.IO.DriveInfo($driveRoot)
    if ($driveInfo.AvailableFreeSpace -lt 1073741824) {
        Fail-Bootstrap "Insufficient disk space on ${driveRoot}: at least 1 GiB free is required."
    }
}

function Invoke-StepAInlineAppContainerProbe {
    param([Parameter(Mandatory = $true)][string]$PythonExe)

    $probeScript = @'
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
userenv = ctypes.WinDLL("userenv", use_last_error=True)

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
STARTF_USESTDHANDLES = 0x00000100
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_NO_WINDOW = 0x08000000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
SE_FILE_OBJECT = 1
OWNER_SECURITY_INFORMATION = 0x00000001
DACL_SECURITY_INFORMATION = 0x00000004
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
ACL_REVISION = 2
FILE_ALL_ACCESS = 0x001F01FF
FILE_GENERIC_READ = 0x00120089
FILE_GENERIC_WRITE = 0x00120116
FILE_GENERIC_EXECUTE = 0x001200A0
DELETE = 0x00010000
OBJECT_INHERIT_ACE = 0x01
CONTAINER_INHERIT_ACE = 0x02

class SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.c_void_p),
        ("CapabilityCount", wintypes.DWORD),
        ("Reserved", wintypes.DWORD),
    ]

class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_ubyte)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]

class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]

class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]

class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]

class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

class IO_COUNTERS(ctypes.Structure):
    _fields_ = [("ReadOperationCount", ctypes.c_uint64), ("WriteOperationCount", ctypes.c_uint64), ("OtherOperationCount", ctypes.c_uint64), ("ReadTransferCount", ctypes.c_uint64), ("WriteTransferCount", ctypes.c_uint64), ("OtherTransferCount", ctypes.c_uint64)]

class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64), ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", IO_COUNTERS), ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

class EXPLICIT_ACCESS_W(ctypes.Structure):
    _fields_ = [
        ("grfAccessPermissions", wintypes.DWORD),
        ("grfAccessMode", ctypes.c_int),
        ("grfInheritance", wintypes.DWORD),
        ("TrusteeForm", ctypes.c_int),  # flattened TRUSTEE_W? No, declare properly
    ]

class TRUSTEE_W(ctypes.Structure):
    _fields_ = [
        ("pMultipleTrustee", ctypes.c_void_p),
        ("MultipleTrusteeOperation", ctypes.c_int),
        ("TrusteeForm", ctypes.c_int),
        ("TrusteeType", ctypes.c_int),
        ("ptstrName", ctypes.c_void_p),
    ]

class EXPLICIT_ACCESS_FULL_W(ctypes.Structure):
    _fields_ = [
        ("grfAccessPermissions", wintypes.DWORD),
        ("grfAccessMode", ctypes.c_int),
        ("grfInheritance", wintypes.DWORD),
        ("Trustee", TRUSTEE_W),
    ]

userenv.CreateAppContainerProfile.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
userenv.CreateAppContainerProfile.restype = ctypes.c_long
userenv.DeleteAppContainerProfile.argtypes = [wintypes.LPCWSTR]
userenv.DeleteAppContainerProfile.restype = ctypes.c_long
advapi32.FreeSid.argtypes = [ctypes.c_void_p]
advapi32.FreeSid.restype = ctypes.c_void_p
advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
advapi32.OpenProcessToken.restype = wintypes.BOOL
advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
advapi32.GetTokenInformation.restype = wintypes.BOOL
advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
advapi32.GetLengthSid.restype = wintypes.DWORD
advapi32.CopySid.argtypes = [wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
advapi32.CopySid.restype = wintypes.BOOL
advapi32.InitializeAcl.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
advapi32.InitializeAcl.restype = wintypes.BOOL
advapi32.AddAccessAllowedAceEx.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
advapi32.AddAccessAllowedAceEx.restype = wintypes.BOOL
advapi32.SetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
advapi32.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p)]
advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
advapi32.SetEntriesInAclW.argtypes = [wintypes.ULONG, ctypes.POINTER(EXPLICIT_ACCESS_FULL_W), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
advapi32.SetEntriesInAclW.restype = wintypes.DWORD

kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = wintypes.HANDLE
kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(SECURITY_ATTRIBUTES), wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
kernel32.LocalFree.restype = wintypes.HLOCAL
kernel32.CreatePipe.argtypes = [ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(SECURITY_ATTRIBUTES), wintypes.DWORD]
kernel32.CreatePipe.restype = wintypes.BOOL
kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
kernel32.SetHandleInformation.restype = wintypes.BOOL
kernel32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)]
kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
kernel32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
kernel32.DeleteProcThreadAttributeList.restype = None
kernel32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(PROCESS_INFORMATION)]
kernel32.CreateProcessW.restype = wintypes.BOOL
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL
kernel32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
kernel32.ReadFile.restype = wintypes.BOOL
kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
kernel32.CreateJobObjectW.restype = wintypes.HANDLE
kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
kernel32.SetInformationJobObject.restype = wintypes.BOOL
kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.TerminateJobObject.restype = wintypes.BOOL
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
kernel32.ReleaseMutex.restype = wintypes.BOOL

@contextmanager
def _acl_lock(path_str):
    norm = os.path.abspath(str(path_str)).lower()
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]
    mutex_name = f"Local\\KinaiyaACL_{digest}"
    mutex = kernel32.CreateMutexW(None, False, mutex_name)
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    acquired = False
    try:
        rc = kernel32.WaitForSingleObject(mutex, 0xFFFFFFFF)
        if rc not in (0, 0x00000080):
            raise ctypes.WinError(ctypes.get_last_error())
        acquired = True
        yield
    finally:
        if acquired:
            kernel32.ReleaseMutex(mutex)
        kernel32.CloseHandle(mutex)

def current_user_sid():
    tok = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(tok)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(tok, 1, None, 0, ctypes.byref(needed))
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(tok, 1, buf, needed.value, ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        su = ctypes.cast(buf, ctypes.POINTER(SID_AND_ATTRIBUTES)).contents
        slen = advapi32.GetLengthSid(su.Sid)
        out = ctypes.create_string_buffer(slen)
        if not advapi32.CopySid(slen, out, su.Sid):
            raise ctypes.WinError(ctypes.get_last_error())
        return bytes(out)
    finally:
        kernel32.CloseHandle(tok)

def harden_owner_only(path_str, user_sid_bytes):
    sid_buf = ctypes.create_string_buffer(user_sid_bytes, len(user_sid_bytes))
    acl_size = 64 + len(user_sid_bytes) + 16
    acl_buf = ctypes.create_string_buffer(acl_size)
    if not advapi32.InitializeAcl(acl_buf, acl_size, ACL_REVISION):
        raise ctypes.WinError(ctypes.get_last_error())
    if not advapi32.AddAccessAllowedAceEx(acl_buf, ACL_REVISION, 0, FILE_ALL_ACCESS, ctypes.byref(sid_buf)):
        raise ctypes.WinError(ctypes.get_last_error())
    rc = advapi32.SetNamedSecurityInfoW(
        path_str, SE_FILE_OBJECT,
        OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
        ctypes.byref(sid_buf), None, acl_buf, None,
    )
    if rc != 0:
        raise ctypes.WinError(rc)

def grant_ac_access_if_user_writable(path_str, ac_sid, access_mask):
    sys_root = os.path.normcase(os.path.abspath(os.environ.get("SystemRoot", r"C:\Windows")))
    pf = os.path.normcase(os.path.abspath(os.environ.get("ProgramFiles", r"C:\Program Files")))
    pfx = os.path.normcase(os.path.abspath(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")))
    norm = os.path.normcase(os.path.abspath(path_str))
    for protected in (sys_root, pf, pfx):
        if norm == protected or norm.startswith(protected + os.sep):
            return False
    with _acl_lock(path_str):
        old_dacl = ctypes.c_void_p()
        sd = ctypes.c_void_p()
        rc = advapi32.GetNamedSecurityInfoW(path_str, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION, None, None, ctypes.byref(old_dacl), None, ctypes.byref(sd))
        if rc != 0:
            return False
        try:
            ea = EXPLICIT_ACCESS_FULL_W()
            ea.grfAccessPermissions = access_mask
            ea.grfAccessMode = 1  # GRANT_ACCESS
            ea.grfInheritance = OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
            ea.Trustee.pMultipleTrustee = None
            ea.Trustee.MultipleTrusteeOperation = 0
            ea.Trustee.TrusteeForm = 0  # TRUSTEE_IS_SID
            ea.Trustee.TrusteeType = 1  # TRUSTEE_IS_USER
            ea.Trustee.ptstrName = ac_sid
            new_dacl = ctypes.c_void_p()
            rc2 = advapi32.SetEntriesInAclW(1, ctypes.byref(ea), old_dacl, ctypes.byref(new_dacl))
            if rc2 != 0:
                return False
            try:
                rc3 = advapi32.SetNamedSecurityInfoW(path_str, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION, None, None, new_dacl, None)
                return rc3 == 0
            finally:
                kernel32.LocalFree(new_dacl)
        finally:
            if sd.value:
                kernel32.LocalFree(sd)

def grant_ac_rx_if_user_writable(path_str, ac_sid):
    return grant_ac_access_if_user_writable(path_str, ac_sid, FILE_GENERIC_READ | FILE_GENERIC_EXECUTE)

def grant_ac_rw_if_user_writable(path_str, ac_sid):
    return grant_ac_access_if_user_writable(path_str, ac_sid, FILE_GENERIC_READ | FILE_GENERIC_WRITE | FILE_GENERIC_EXECUTE | DELETE)

def revoke_ac_access(path_str, ac_sid):
    with _acl_lock(path_str):
        old_dacl = ctypes.c_void_p()
        sd = ctypes.c_void_p()
        rc = advapi32.GetNamedSecurityInfoW(path_str, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION, None, None, ctypes.byref(old_dacl), None, ctypes.byref(sd))
        if rc != 0:
            return
        try:
            ea = EXPLICIT_ACCESS_FULL_W()
            ea.grfAccessPermissions = 0
            ea.grfAccessMode = 4  # REVOKE_ACCESS
            ea.grfInheritance = 0
            ea.Trustee.pMultipleTrustee = None
            ea.Trustee.MultipleTrusteeOperation = 0
            ea.Trustee.TrusteeForm = 0  # TRUSTEE_IS_SID
            ea.Trustee.TrusteeType = 1  # TRUSTEE_IS_USER
            ea.Trustee.ptstrName = ac_sid
            new_dacl = ctypes.c_void_p()
            rc2 = advapi32.SetEntriesInAclW(1, ctypes.byref(ea), old_dacl, ctypes.byref(new_dacl))
            if rc2 != 0:
                return
            try:
                advapi32.SetNamedSecurityInfoW(path_str, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION, None, None, new_dacl, None)
            finally:
                kernel32.LocalFree(new_dacl)
        finally:
            if sd.value:
                kernel32.LocalFree(sd)

def run_in_ac(ac_sid, cmdline, cwd, env_dict):
    sa = SECURITY_ATTRIBUTES()
    sa.nLength = ctypes.sizeof(SECURITY_ATTRIBUTES)
    sa.bInheritHandle = True
    out_r, out_w = wintypes.HANDLE(), wintypes.HANDLE()
    if not kernel32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), ctypes.byref(sa), 0):
        raise ctypes.WinError(ctypes.get_last_error())
    kernel32.SetHandleInformation(out_r, 1, 0)  # non-inheritable read end
    nul_in = kernel32.CreateFileW(
        "NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, ctypes.byref(sa), OPEN_EXISTING, 0, None
    )
    if not nul_in or nul_in == INVALID_HANDLE_VALUE:
        kernel32.CloseHandle(out_r)
        kernel32.CloseHandle(out_w)
        raise ctypes.WinError(ctypes.get_last_error())
    job = kernel32.CreateJobObjectW(None, None)
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    kernel32.SetInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info))
    attr_size = ctypes.c_size_t(0)
    kernel32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(attr_size))
    attr_buf = ctypes.create_string_buffer(attr_size.value)
    kernel32.InitializeProcThreadAttributeList(attr_buf, 2, 0, ctypes.byref(attr_size))
    sec_cap = SECURITY_CAPABILITIES()
    sec_cap.AppContainerSid = ac_sid
    sec_cap.Capabilities = None
    sec_cap.CapabilityCount = 0
    sec_cap.Reserved = 0
    handle_arr = (wintypes.HANDLE * 2)(nul_in, out_w)
    kernel32.UpdateProcThreadAttribute(attr_buf, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, ctypes.byref(sec_cap), ctypes.sizeof(sec_cap), None, None)
    kernel32.UpdateProcThreadAttribute(attr_buf, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, ctypes.cast(handle_arr, ctypes.c_void_p), ctypes.sizeof(handle_arr), None, None)

    si = STARTUPINFOEXW()
    si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
    si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
    si.StartupInfo.hStdInput = nul_in
    si.StartupInfo.hStdOutput = out_w
    si.StartupInfo.hStdError = out_w
    si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)

    env_text = "\0".join(f"{k}={v}" for k, v in sorted(env_dict.items(), key=lambda kv: kv[0].upper())) + "\0\0"
    env_buf = ctypes.create_unicode_buffer(env_text)
    pi = PROCESS_INFORMATION()
    try:
        ok = kernel32.CreateProcessW(
            None, cmdline, None, None, True,
            EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT,
            env_buf, cwd, ctypes.byref(si), ctypes.byref(pi)
        )
        kernel32.CloseHandle(nul_in)
        nul_in = None
        kernel32.CloseHandle(out_w)
        out_w = None
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        kernel32.AssignProcessToJobObject(job, pi.hProcess)
        kernel32.CloseHandle(pi.hThread)
        chunks = []
        buf = ctypes.create_string_buffer(4096)
        nread = wintypes.DWORD(0)
        while kernel32.ReadFile(out_r, buf, 4096, ctypes.byref(nread), None) and nread.value > 0:
            chunks.append(buf.raw[:nread.value])
        kernel32.WaitForSingleObject(pi.hProcess, 15000)
        code = wintypes.DWORD(1)
        kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
        kernel32.CloseHandle(pi.hProcess)
        return code.value, b"".join(chunks).decode("utf-8", errors="replace").strip()
    finally:
        if nul_in:
            kernel32.CloseHandle(nul_in)
        if out_w:
            kernel32.CloseHandle(out_w)
        kernel32.CloseHandle(out_r)
        kernel32.DeleteProcThreadAttributeList(attr_buf)
        kernel32.TerminateJobObject(job, 1)
        kernel32.CloseHandle(job)

profile_name = f"Kinaiya.PreflightProbe.{uuid.uuid4().hex[:12]}"
ac_sid = ctypes.c_void_p()
hr = userenv.CreateAppContainerProfile(profile_name, profile_name, "Kinaiya preflight probe", None, 0, ctypes.byref(ac_sid))
if hr != 0:
    raise RuntimeError(f"CreateAppContainerProfile failed with HRESULT {hr:#x}")

tmp_dir = Path(tempfile.mkdtemp(prefix="kinaiya-ac-probe-"))
granted_paths = []
try:
    user_sid = current_user_sid()
    canary = tmp_dir / "canary.txt"
    canary.write_text("CANARY_SECRET_DO_NOT_READ", encoding="utf-8")
    harden_owner_only(str(canary), user_sid)

    work_dir = tmp_dir / "work"
    work_dir.mkdir()
    if grant_ac_rw_if_user_writable(str(work_dir), ac_sid):
        granted_paths.append(str(work_dir))
    if grant_ac_rx_if_user_writable(sys.base_prefix, ac_sid):
        granted_paths.append(sys.base_prefix)
    if os.path.normcase(sys.prefix) != os.path.normcase(sys.base_prefix):
        if grant_ac_rx_if_user_writable(sys.prefix, ac_sid):
            granted_paths.append(sys.prefix)
    py_dir = os.path.dirname(sys.executable)
    if py_dir and os.path.normcase(py_dir) not in (
        os.path.normcase(sys.base_prefix),
        os.path.normcase(sys.prefix),
    ):
        if grant_ac_rx_if_user_writable(py_dir, ac_sid):
            granted_paths.append(py_dir)

    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    env = {
        "KINAIYA_CANARY_PATH": str(canary),
        "LOCALAPPDATA": str(work_dir),
        "PATH": f"{py_dir};{sys_root}\\System32;{sys_root}",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "SYSTEMROOT": sys_root,
        "TEMP": str(work_dir),
        "TMP": str(work_dir),
        "WINDIR": sys_root,
    }

    # 1. Positive no-op probe
    cmd1 = subprocess.list2cmdline([sys.executable, "-c", "print('KINAIYA_AC_OK')"])
    rc, out = run_in_ac(ac_sid, cmd1, str(work_dir), env)
    if rc != 0 or "KINAIYA_AC_OK" not in out.splitlines():
        raise RuntimeError(f"Positive AppContainer probe failed (exe={sys.executable}, rc={rc}, out={out!r})")

    # 2. Negative owner-only canary read probe (explicit PermissionError check avoids
    # Python 3.13+ <string> traceback source lines tripping sentinel checks)
    canary_code = (
        "import os, sys\n"
        "try:\n"
        "    open(os.environ['KINAIYA_CANARY_PATH'], 'rb').read()\n"
        "    print('CANARY_' + 'ALLOWED')\n"
        "    sys.exit(1)\n"
        "except PermissionError:\n"
        "    print('CANARY_' + 'DENIED')\n"
        "    sys.exit(0)\n"
    )
    cmd2 = subprocess.list2cmdline([sys.executable, "-c", canary_code])
    rc2, out2 = run_in_ac(ac_sid, cmd2, str(work_dir), env)
    if rc2 != 0 or "CANARY_DENIED" not in out2 or "CANARY_ALLOWED" in out2:
        raise RuntimeError(f"Negative canary probe FAILED: AppContainer read owner-only file (rc={rc2}, out={out2!r})")

    # 3. Negative socket probe (explicit OSError check matching win32_sandbox.py)
    socket_code = (
        "import socket, sys\n"
        "for target in (('1.1.1.1', 80), ('127.0.0.1', 80)):\n"
        "    try:\n"
        "        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "        s.settimeout(0.3)\n"
        "        s.connect(target)\n"
        "        s.close()\n"
        "        print('SOCKET_' + 'ALLOWED', target)\n"
        "        sys.exit(1)\n"
        "    except OSError:\n"
        "        pass\n"
        "print('SOCKET_' + 'DENIED')\n"
        "sys.exit(0)\n"
    )
    cmd3 = subprocess.list2cmdline([sys.executable, "-c", socket_code])
    rc3, out3 = run_in_ac(ac_sid, cmd3, str(work_dir), env)
    if rc3 != 0 or "SOCKET_DENIED" not in out3 or "SOCKET_ALLOWED" in out3:
        raise RuntimeError(f"Negative socket probe FAILED: AppContainer opened network socket (rc={rc3}, out={out3!r})")

    print("STEP_A_PROBE_OK")
finally:
    for granted_path in granted_paths:
        revoke_ac_access(granted_path, ac_sid)
    shutil.rmtree(tmp_dir, ignore_errors=True)
    if ac_sid.value:
        advapi32.FreeSid(ac_sid)
    userenv.DeleteAppContainerProfile(profile_name)
'@

    $prevPref = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $out = $probeScript | & $PythonExe -I - 2>&1
    } finally {
        $ErrorActionPreference = $prevPref
    }
    if ($LASTEXITCODE -ne 0 -or ($out -join "`n") -notmatch 'STEP_A_PROBE_OK') {
        Fail-Bootstrap ("Win32 AppContainer preflight probe (Step A) failed: " + ($out -join ' '))
    }
}

# 1. Refuse Administrator elevation
if (Test-IsElevated) {
    Fail-Bootstrap "Do not run install.ps1 as Administrator; run from a standard unprivileged Windows user PowerShell."
}

# 2. Verify Windows 11 x64
$osBuild = [System.Environment]::OSVersion.Version.Build
if ($osBuild -lt 22000) {
    Fail-Bootstrap "Out-of-date system blocker: Windows 11 (Build >= 22000) is required; detected build $osBuild."
}
$archOk = [Environment]::Is64BitOperatingSystem -and ($env:PROCESSOR_ARCHITECTURE -eq 'AMD64' -or $env:PROCESSOR_ARCHITEW6432 -eq 'AMD64')
if (-not $archOk) {
    Fail-Bootstrap "Unsupported architecture; Kinaiya requires Windows 11 x86_64 (AMD64)."
}

# 3. Discover Python 3.11-3.14 (reject WindowsApps and reparse-point stubs)
$pythonInfo = Find-QualifiedPython
$pythonExe = $pythonInfo.Executable

# 4. Compute canonical Windows layout and validate disjointness + disk space
$localAppData = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { Join-Path $env:USERPROFILE 'AppData\Local' }
$kinaiyaRoot = Join-Path $localAppData 'Kinaiya'
$installPath = if ($InstallDir) { [System.IO.Path]::GetFullPath($InstallDir) } else { Join-Path $kinaiyaRoot 'install' }
$dataPath = if ($DataDir) { [System.IO.Path]::GetFullPath($DataDir) } else { Join-Path $kinaiyaRoot 'data' }
$configDir = Join-Path $kinaiyaRoot 'config'
$configPath = Join-Path $configDir 'config.json'
$cachePath = Join-Path $kinaiyaRoot 'cache'
$binPath = Join-Path $kinaiyaRoot 'bin'
$workspacePath = if ($Workspace) { [System.IO.Path]::GetFullPath($Workspace) } else { Join-Path $env:USERPROFILE 'Kinaiya Workspace' }

Assert-SafeAbsoluteDisjointLayout -InstallPath $installPath -DataPath $dataPath -ConfigFilePath $configPath -WorkspacePath $workspacePath -CachePath $cachePath -BinPath $binPath

# 5. Step A: Inline Win32 AppContainer positive + negative probe before any download or state mutation
Invoke-StepAInlineAppContainerProbe -PythonExe $pythonExe

# 6. Resolve official release metadata over HTTPS (no fallback to main or nightly)
$resolveScript = @'
import hashlib, json, os, re, sys
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

API = "https://api.github.com/repos/rgoza1996/Kinaiya/releases"
ROOT = "https://github.com/rgoza1996/Kinaiya/releases"
VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
MAX_BYTES = 512 * 1024 * 1024
channel = sys.argv[1]

def require(cond, msg):
    if not cond:
        raise RuntimeError(msg)

def open_url(url):
    class Redirects(HTTPRedirectHandler):
        max_redirections = 3
        max_repeats = 1
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            p = urlsplit(newurl)
            require(
                url.startswith(ROOT + "/download/")
                and p.scheme == "https"
                and p.netloc in {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}
                and not p.fragment,
                "Unsafe bootstrap redirect",
            )
            return super().redirect_request(req, fp, code, msg, headers, newurl)
    allowed = url.startswith(API + "/") or re.fullmatch(re.escape(API) + r"\?per_page=100&page=[1-5]", url) or url.startswith(ROOT + "/download/")
    require(allowed and urlsplit(url).scheme == "https", "Unofficial bootstrap URL")
    return build_opener(Redirects()).open(Request(url, headers={"User-Agent": "Kinaiya-bootstrap/1"}), timeout=20)

def read_json(url):
    with open_url(url) as r:
        raw = r.read(1024**2 + 1)
    require(len(raw) <= 1024**2, "Release JSON exceeds size bound")
    def unique(pairs):
        d = {}
        for k, v in pairs:
            require(k not in d, "Duplicate release JSON key")
            d[k] = v
        return d
    return json.loads(raw, object_pairs_hook=unique)

try:
    if channel == "stable":
        meta = read_json(API + "/latest")
    else:
        cands, builds = [], set()
        for page in range(1, 6):
            entries = read_json(API + f"?per_page=100&page={page}")
            require(isinstance(entries, list) and len(entries) <= 100, "Invalid nightly release page")
            for e in entries:
                require(isinstance(e, dict), "Invalid release entry")
                tag = e.get("tag_name", "")
                if e.get("draft") is False and e.get("prerelease") is True and isinstance(tag, str) and tag.startswith("nightly-"):
                    m = re.fullmatch(r"nightly-([1-9][0-9]{0,18})-([0-9a-f]{12})", tag)
                    require(m is not None, "Malformed nightly tag")
                    b = int(m[1])
                    require(b not in builds, "Ambiguous nightly build")
                    builds.add(b)
                    cands.append((b, e))
            if len(entries) < 100:
                break
        else:
            raise RuntimeError("Nightly pagination bound reached; selection refused")
        require(bool(cands), "No qualified nightly release is published")
        meta = max(cands, key=lambda x: x[0])[1]
except HTTPError as exc:
    if channel == "stable" and exc.code == 404:
        raise RuntimeError("No approved stable release is published; no fallback to main or nightly") from None
    raise RuntimeError("Release feed unavailable (HTTP error); retry explicitly") from None

require(isinstance(meta, dict) and meta.get("draft") is False and meta.get("prerelease") is (channel == "nightly"), "Release channel/draft mismatch")
tag = meta.get("tag_name")
pat = rf"v{VERSION}" if channel == "stable" else r"nightly-[1-9][0-9]{0,18}-[0-9a-f]{12}"
require(isinstance(tag, str) and re.fullmatch(pat, tag) and meta.get("html_url") == ROOT + "/tag/" + tag, "Invalid immutable release origin/tag")
assets = meta.get("assets")
require(isinstance(assets, list) and 1 <= len(assets) <= 33, "Invalid release assets")
indexed = {}
for a in assets:
    require(isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"] not in indexed and a.get("state") == "uploaded", "Ambiguous/incomplete release assets")
    indexed[a["name"]] = a
ma = indexed.get("release-manifest.json", {})
require(ma.get("browser_download_url") == ROOT + f"/download/{tag}/release-manifest.json" and type(ma.get("size")) is int and 0 < ma["size"] <= 1024**2, "Invalid release manifest asset")
manifest = read_json(ma["browser_download_url"])
require(isinstance(manifest, dict) and manifest.get("channel") == channel and type(manifest.get("schema_version")) is int and manifest["schema_version"] == 1, "Invalid release manifest")
sha = manifest.get("source_sha")
require(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) and meta.get("target_commitish") == sha, "Release must pin an exact immutable source SHA")
expected_tag = "v" + str(manifest.get("version")) if channel == "stable" else f"nightly-{manifest.get('build_number')}-{sha[:12]}"
require(expected_tag == tag, "Manifest/tag identity mismatch")
arts = manifest.get("artifacts")
require(isinstance(arts, list) and 1 <= len(arts) <= 32 and all(isinstance(a, dict) for a in arts), "Invalid artifacts")
win_arts = [a for a in arts if a.get("platform") == "windows" and a.get("architecture") == "x86_64" and str(a.get("name", "")).endswith("-source.tar.gz")]
linux_arts = [a for a in arts if a.get("platform") == "linux" and a.get("architecture") == "any" and str(a.get("name", "")).endswith("-source.tar.gz")]
source = win_arts[0] if len(win_arts) == 1 else (linux_arts[0] if len(linux_arts) == 1 else None)
require(source is not None, "Missing official host source artifact")
name = source.get("name")
require(source.get("url") == ROOT + f"/download/{tag}/{name}" and indexed.get(name, {}).get("browser_download_url") == source["url"] and indexed.get(name, {}).get("size") == source.get("size"), "Invalid official source artifact URL/size")
require(type(source.get("size")) is int and 0 < source["size"] <= MAX_BYTES and isinstance(source.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", source["sha256"]), "Invalid source digest/size bound")
print(json.dumps({"manifest": manifest, "artifact": source}))
'@

$prevPref = $ErrorActionPreference
try {
    $ErrorActionPreference = 'Continue'
    $resolvedJson = $resolveScript | & $pythonExe -I - $Channel 2>&1
} finally {
    $ErrorActionPreference = $prevPref
}
if ($LASTEXITCODE -ne 0) {
    Fail-Bootstrap ($resolvedJson -join ' ')
}
$resolvedObj = ($resolvedJson -join "`n") | ConvertFrom-Json

$planPayload = [ordered]@{
    platform      = 'windows'
    windows_build = $osBuild
    python        = $pythonExe
    python_ver    = $pythonInfo.Version
    channel       = $Channel
    version       = $resolvedObj.manifest.version
    source_sha    = $resolvedObj.manifest.source_sha
    download_bytes = $resolvedObj.artifact.size
    install       = $installPath
    data          = $dataPath
    config        = $configPath
    workspace     = $workspacePath
    cache         = $cachePath
    bin           = $binPath
    sandbox_probe = 'step_a_passed'
    dependencies  = 'requirements-runtime.lock (--require-hashes --only-binary=:all:)'
    trust         = 'official GitHub HTTPS plus artifact SHA-256, not publisher signing'
}
$planJson = $planPayload | ConvertTo-Json -Depth 6 -Compress

if ($Check -or $Plan) {
    Write-Output $planJson
    exit 0
}

if (-not $Yes) {
    if (-not $Json) {
        [Console]::Error.WriteLine("Note: install.ps1 is deprecated for interactive Windows 11 setup; download and run kinaiya-setup.exe for the native GUI installer and setup wizard.")
    }
    Write-Output $planJson
    $answer = Read-Host 'Review the plan. Download and install? (y/n) [n]'
    if ($answer.Trim().ToLowerInvariant() -notin @('y', 'yes')) {
        Fail-Bootstrap 'Installation cancelled; no files changed.'
    }
} elseif (-not $Json) {
    Write-Output $planJson
}

# 7. Download, verify SHA-256, unpack safely, run Step B sandbox probe, and install atomically
$stageScript = @'
import gzip, hashlib, json, os, re, shutil, subprocess, sys, tarfile, tempfile, time, zlib
from dataclasses import replace
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = "https://github.com/rgoza1996/Kinaiya/releases"
MAX_BYTES = 512 * 1024 * 1024

payload = json.loads(sys.stdin.read())
manifest = payload["manifest"]
artifact = payload["artifact"]
channel = payload["channel"]
install_dir = Path(payload["install"])
data_dir = Path(payload["data"])
config_path = Path(payload["config"])
workspace_dir = Path(payload["workspace"])
cache_dir = Path(payload["cache"])
bin_dir = Path(payload["bin"])
home = Path.home()

def require(cond, msg):
    if not cond:
        raise RuntimeError(msg)

class Redirects(HTTPRedirectHandler):
    max_redirections = 3
    max_repeats = 1
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        p = urlsplit(newurl)
        require(
            p.scheme == "https"
            and p.netloc in {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}
            and not p.fragment,
            "Unsafe bootstrap redirect",
        )
        return super().redirect_request(req, fp, code, msg, headers, newurl)

class _BootstrapTarInfo(tarfile.TarInfo):
    def _proc_member(self, archive):
        require(self.type in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE), "Unsafe archive entry")
        return super()._proc_member(archive)

cache_dir.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(prefix="bootstrap-", dir=cache_dir) as temp_str:
    temp_dir = Path(temp_str)
    archive = temp_dir / "source.tar.gz"
    digest, total, started = hashlib.sha256(), 0, time.monotonic()
    size = artifact["size"]
    with build_opener(Redirects()).open(Request(artifact["url"], headers={"User-Agent": "Kinaiya-bootstrap/1"}), timeout=20) as resp, archive.open("xb") as out:
        while True:
            require(time.monotonic() - started <= 600, "Download time bound exceeded")
            chunk = resp.read(min(1024**2, size - total + 1))
            if not chunk:
                break
            total += len(chunk)
            require(total <= size, "Artifact exceeds size bound")
            digest.update(chunk)
            out.write(chunk)
    require(total == size and digest.hexdigest() == artifact["sha256"], "Artifact size/digest mismatch")

    maximum, gz_total = MAX_BYTES + 20000 * 1024 + 10240, 0
    try:
        with gzip.open(archive, "rb") as stream:
            while chunk := stream.read(min(1024**2, maximum - gz_total + 1)):
                gz_total += len(chunk)
                require(gz_total <= maximum, "Gzip decompression bound exceeded")
    except (OSError, EOFError, zlib.error):
        raise RuntimeError("Invalid or truncated gzip stream") from None

    unpacked = temp_dir / "source"
    unpacked.mkdir()
    names, tar_total = set(), 0
    with tarfile.open(archive, "r|gz", tarinfo=_BootstrapTarInfo) as tar:
        for member in tar:
            path = PurePosixPath(member.name)
            tar_total += member.size
            require(
                len(names) < 20000
                and tar_total <= MAX_BYTES
                and path.parts
                and not path.is_absolute()
                and ".." not in path.parts
                and "\\" not in member.name
                and ":" not in member.name
                and all(ord(c) >= 32 for c in member.name)
                and (member.isfile() or member.isdir())
                and not member.sparse
                and member.name.rstrip("/") == str(path)
                and str(path) not in names,
                "Unsafe bootstrap archive member",
            )
            names.add(str(path))
            target = unpacked.joinpath(*path.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(member) as incoming, target.open("xb") as outgoing:
                    shutil.copyfileobj(incoming, outgoing, length=1024**2)

    roots = [unpacked] if (unpacked / "pyproject.toml").is_file() else list(unpacked.iterdir())
    require(len(roots) == 1 and (roots[0] / "pyproject.toml").is_file() and (roots[0] / "requirements-runtime.lock").is_file(), "Bootstrap requires release source bundle and runtime lock")
    source_root = roots[0]

    # Step B: mandatory win32_sandbox preflight probe against unpacked source BEFORE committing current.json / kinaiya.cmd
    step_b_env = {**os.environ, "PYTHONPATH": str(source_root)}
    step_b = subprocess.run(
        [sys.executable, "-m", "core.platform.win32_sandbox", "--preflight-probe"],
        cwd=source_root,
        env=step_b_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if step_b.returncode != 0:
        raise RuntimeError(f"Step B win32_sandbox preflight probe failed: {step_b.stderr.strip() or step_b.stdout.strip()}")

    sys.path.insert(0, str(source_root))
    from packages.distribution.releases import validate_manifest
    from services.distribution.installation import Layout, atomic_json, install_release, preflight

    validate_manifest(manifest, channel=channel)
    identity = json.loads((source_root / "release-identity.json").read_text(encoding="utf-8"))
    require(
        all(identity.get(k) == manifest.get(k) for k in identity)
        and identity.get("source_sha") == manifest["source_sha"],
        "Bundled source identity mismatch",
    )
    layout = Layout(
        install=install_dir,
        data=data_dir,
        config=config_path,
        workspace=workspace_dir,
        cache=cache_dir,
        bin=bin_dir,
    )
    preflight(layout)
    install_release(layout, manifest, archive)
    atomic_json(layout.config.parent / "install-root.json", {"install": str(layout.install)})
    print(json.dumps({
        "installed": manifest["source_sha"],
        "install": str(layout.install),
        "launcher": str(layout.bin / "kinaiya.cmd"),
        "current_pointer": str(layout.install / "current.json"),
        "PATH": f'Add "{layout.bin}" to your User PATH explicitly',
        "ready": False,
    }))
'@

$stageInput = [ordered]@{
    manifest  = $resolvedObj.manifest
    artifact  = $resolvedObj.artifact
    channel   = $Channel
    install   = $installPath
    data      = $dataPath
    config    = $configPath
    workspace = $workspacePath
    cache     = $cachePath
    bin       = $binPath
} | ConvertTo-Json -Depth 8 -Compress

$stageB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($stageScript))
$prevPref = $ErrorActionPreference
try {
    $ErrorActionPreference = 'Continue'
    $stageOut = $stageInput | & $pythonExe -I -c "import base64, sys; exec(base64.b64decode(sys.argv[1]).decode())" $stageB64 2>&1
} finally {
    $ErrorActionPreference = $prevPref
}
if ($LASTEXITCODE -ne 0) {
    Fail-Bootstrap ($stageOut -join ' ')
}
Write-Output ($stageOut -join "`n")

$launcherCmd = Join-Path $binPath 'kinaiya.cmd'
if (-not $NoSetup -and -not (Test-Path -LiteralPath $configPath)) {
    & $launcherCmd setup
    if ($LASTEXITCODE -ne 0) {
        Fail-Bootstrap "Code installed; setup incomplete. Run '$launcherCmd setup' explicitly."
    }
}
