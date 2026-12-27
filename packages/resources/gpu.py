"""Bounded stdlib-only GPU measurement helpers (issue #53, Roadmap 14.3, Win11 DXGI/PDH).

Diagnostic-only sampling of driver-reported counters for ONE configured GPU.

Scope and limitations:

* The PID argument to :func:`read_amd_process_vram` / :func:`read_gpu_process_vram`
  is a diagnostic measurement key only. It confers no ownership, and these
  helpers never signal processes nor grant authority over them; native process
  ownership/signalling remains solely with ``WorkerManager``.
* Linux uses sysfs/procfs ``amdgpu`` counters; Windows uses stdlib ``ctypes``
  DXGI (``dxgi.dll`` ``IDXGIAdapter3::QueryVideoMemoryInfo``), SetupAPI PCI
  mapping, and PDH (``pdh.dll`` GPU Adapter Memory / Process Memory / Engine
  Utilization).
* Counter samples race other workloads on the machine, so per-PID
  attribution is approximate and values may change between reads.
* No hard reservation is performed or implied. Zero is reported only when a
  matching record explicitly reports zero; absent/malformed data is ``None``,
  never a guessed zero.
"""

from __future__ import annotations

import ctypes
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

__all__ = [
    "SYSFS_PCI",
    "PROC_ROOT",
    "valid_pci_bus_id",
    "read_amd_memory",
    "read_amd_process_vram",
    "read_gpu_memory",
    "read_gpu_process_vram",
    "read_windows_gpu_telemetry",
]

IS_WINDOWS = sys.platform == "win32"

SYSFS_PCI = Path("/sys/bus/pci/devices")
PROC_ROOT = Path("/proc")

_BDF_RE = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")
_UINT_RE = re.compile(r"[0-9]+")
_VRAM_RE = re.compile(r"([0-9]+)\s+KiB")
_VEN_DEV_RE = re.compile(r"PCI\\VEN_([0-9A-Fa-f]{4})&DEV_([0-9A-Fa-f]{4})")
_PDH_LUID_RE = re.compile(r"^luid_(0x[0-9a-fA-F]+_0x[0-9a-fA-F]+)_phys_[0-9]+$")
_PDH_PID_LUID_RE = re.compile(r"^pid_([0-9]+)_luid_(0x[0-9a-fA-F]+_0x[0-9a-fA-F]+)_phys_[0-9]+$")
_PDH_ENG_PID_LUID_RE = re.compile(
    r"^pid_([0-9]+)_luid_(0x[0-9a-fA-F]+_0x[0-9a-fA-F]+)_phys_[0-9]+_eng_[0-9]+_engtype_.*$"
)

_MAX_SYSFS_BYTES = 256
_STAT_MAX_BYTES = 65536
_FDINFO_MAX_FILES = 1024
_FDINFO_MAX_BYTES = 16 * 1024
_MAX_COUNTER_BYTES = 2**50
_MAX_PID = 2**31 - 1


class _Malformed(Exception):
    """Internal signal for malformed/inconsistent DRM/DXGI/PDH metadata (maps to None)."""


def valid_pci_bus_id(value: object) -> bool:
    """True for exact lowercase BDF ``dddd:bb:dd.f`` with ``f`` in 0..7."""
    return isinstance(value, str) and _BDF_RE.fullmatch(value) is not None


def _bound_bytes(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if not 0 <= value <= _MAX_COUNTER_BYTES:
        return None
    return value


def _read_bounded(path: Path, limit: int) -> bytes | None:
    """Read at most ``limit`` bytes; None when missing/unreadable/oversized."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(limit + 1)
    except OSError:
        return None
    if len(data) > limit:
        return None
    return data


def _parse_counter(text: str) -> int | None:
    """Strictly unsigned decimal integer bounded to 2**50, else None."""
    text = text.strip()
    if len(text) > 16 or _UINT_RE.fullmatch(text) is None:
        return None
    value = int(text, 10)
    if value > _MAX_COUNTER_BYTES:
        return None
    return value


if IS_WINDOWS:
    from ctypes import wintypes

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

        @classmethod
        def from_str(cls, text: str) -> _GUID:
            u = uuid.UUID(text)
            return cls(
                u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:])
            )

    class _LUID(ctypes.Structure):
        _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

    class _DXGI_ADAPTER_DESC1(ctypes.Structure):
        _fields_ = [
            ("Description", wintypes.WCHAR * 128),
            ("VendorId", wintypes.UINT),
            ("DeviceId", wintypes.UINT),
            ("SubSysId", wintypes.UINT),
            ("Revision", wintypes.UINT),
            ("DedicatedVideoMemory", ctypes.c_size_t),
            ("DedicatedSystemMemory", ctypes.c_size_t),
            ("SharedSystemMemory", ctypes.c_size_t),
            ("AdapterLuid", _LUID),
            ("Flags", wintypes.UINT),
        ]

    class _DXGI_QUERY_VIDEO_MEMORY_INFO(ctypes.Structure):
        _fields_ = [
            ("Budget", ctypes.c_uint64),
            ("CurrentUsage", ctypes.c_uint64),
            ("AvailableForReservation", ctypes.c_uint64),
            ("CurrentReservation", ctypes.c_uint64),
        ]

    class _SP_DEVINFO_DATA(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("ClassGuid", _GUID),
            ("DevInst", wintypes.DWORD),
            ("Reserved", ctypes.c_size_t),
        ]

    class _PDH_FMT_COUNTERVALUE_UNION(ctypes.Union):
        _fields_ = [
            ("longValue", ctypes.c_long),
            ("doubleValue", ctypes.c_double),
            ("largeValue", ctypes.c_int64),
            ("AnsiStringValue", ctypes.c_char_p),
            ("WideStringValue", ctypes.c_wchar_p),
        ]

    class _PDH_FMT_COUNTERVALUE(ctypes.Structure):
        _fields_ = [
            ("CStatus", wintypes.DWORD),
            ("value", _PDH_FMT_COUNTERVALUE_UNION),
        ]

    class _PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
        _fields_ = [
            ("szName", wintypes.LPWSTR),
            ("FmtValue", _PDH_FMT_COUNTERVALUE),
        ]

    _IID_IDXGIFactory1 = _GUID.from_str("{770aae78-f26f-4dba-a829-253c83d1b387}")
    _IID_IDXGIAdapter3 = _GUID.from_str("{645967A4-1392-4310-A798-8053CE3E93FD}")
    _GUID_DEVCLASS_DISPLAY = _GUID.from_str("{4d36e968-e325-11ce-bfc1-08002be10318}")

    _DXGI_ADAPTER_FLAG_SOFTWARE = 2
    _DXGI_MEMORY_SEGMENT_GROUP_LOCAL = 0
    _PDH_FMT_DOUBLE = 0x00000200
    _PDH_FMT_LARGE = 0x00000400
    _PDH_MORE_DATA = 0x800007D2

    def _vtable_call(obj_ptr: ctypes.c_void_p, index: int, restype: Any, *argtypes: Any) -> Any:
        vtbl = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        fn_type = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
        return fn_type(vtbl[index])

    def _luid_key(high_part: int, low_part: int) -> str:
        return f"0x{high_part & 0xFFFFFFFF:08x}_0x{low_part & 0xFFFFFFFF:08x}"

    def _setupapi_display_bdfs() -> dict[str, tuple[int, int]]:
        """Map lowercase PCI BDF ``0000:bb:dd.f`` -> ``(vendor_id, device_id)``."""
        try:
            setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
        except OSError:
            return {}
        setupapi.SetupDiGetClassDevsW.argtypes = [
            ctypes.POINTER(_GUID),
            wintypes.LPCWSTR,
            wintypes.HWND,
            wintypes.DWORD,
        ]
        setupapi.SetupDiGetClassDevsW.restype = wintypes.HANDLE
        setupapi.SetupDiEnumDeviceInfo.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(_SP_DEVINFO_DATA),
        ]
        setupapi.SetupDiEnumDeviceInfo.restype = wintypes.BOOL
        setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_SP_DEVINFO_DATA),
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        setupapi.SetupDiGetDeviceRegistryPropertyW.restype = wintypes.BOOL
        setupapi.SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]
        setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

        hdev = setupapi.SetupDiGetClassDevsW(ctypes.byref(_GUID_DEVCLASS_DISPLAY), None, None, 2)
        invalid = ctypes.c_void_p(-1).value
        if not hdev or hdev == invalid:
            return {}
        result: dict[str, tuple[int, int]] = {}
        try:
            info = _SP_DEVINFO_DATA()
            info.cbSize = ctypes.sizeof(info)
            idx = 0
            while setupapi.SetupDiEnumDeviceInfo(hdev, idx, ctypes.byref(info)):
                idx += 1
                bus = wintypes.DWORD(0)
                addr = wintypes.DWORD(0)
                hw = ctypes.create_unicode_buffer(512)
                ok1 = setupapi.SetupDiGetDeviceRegistryPropertyW(
                    hdev, ctypes.byref(info), 0x15, None, ctypes.byref(bus), 4, None
                )
                ok2 = setupapi.SetupDiGetDeviceRegistryPropertyW(
                    hdev, ctypes.byref(info), 0x1C, None, ctypes.byref(addr), 4, None
                )
                ok3 = setupapi.SetupDiGetDeviceRegistryPropertyW(
                    hdev, ctypes.byref(info), 0x01, None, hw, 1024, None
                )
                if not (ok1 and ok2 and ok3):
                    continue
                m = _VEN_DEV_RE.search(hw.value)
                if m is None:
                    continue
                dev = (addr.value >> 16) & 0xFFFF
                fn = addr.value & 0xFFFF
                if bus.value > 0xFF or dev > 0x1F or fn > 7:
                    continue
                bdf = f"0000:{bus.value:02x}:{dev:02x}.{fn}"
                result[bdf] = (int(m.group(1), 16), int(m.group(2), 16))
            return result
        finally:
            setupapi.SetupDiDestroyDeviceInfoList(hdev)

    def _enumerate_dxgi_adapters() -> list[dict]:
        """Enumerate hardware DXGI adapters with IDXGIAdapter3 local memory info."""
        try:
            dxgi = ctypes.WinDLL("dxgi", use_last_error=True)
        except OSError:
            return []
        dxgi.CreateDXGIFactory1.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        dxgi.CreateDXGIFactory1.restype = ctypes.c_long
        factory = ctypes.c_void_p()
        if dxgi.CreateDXGIFactory1(ctypes.byref(_IID_IDXGIFactory1), ctypes.byref(factory)) != 0:
            return []
        if not factory.value:
            return []
        adapters: list[dict] = []
        enum_adapters1 = _vtable_call(
            factory, 12, ctypes.c_long, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)
        )
        release_factory = _vtable_call(factory, 2, wintypes.ULONG)
        try:
            idx = 0
            while True:
                adapter1 = ctypes.c_void_p()
                if enum_adapters1(factory, idx, ctypes.byref(adapter1)) != 0 or not adapter1.value:
                    break
                idx += 1
                release_adapter1 = _vtable_call(adapter1, 2, wintypes.ULONG)
                try:
                    desc = _DXGI_ADAPTER_DESC1()
                    get_desc1 = _vtable_call(
                        adapter1, 10, ctypes.c_long, ctypes.POINTER(_DXGI_ADAPTER_DESC1)
                    )
                    if get_desc1(adapter1, ctypes.byref(desc)) != 0:
                        continue
                    if desc.Flags & _DXGI_ADAPTER_FLAG_SOFTWARE:
                        continue
                    ded = _bound_bytes(int(desc.DedicatedVideoMemory))
                    if ded is None or ded <= 0:
                        continue
                    budget = None
                    proc_dxgi_usage = None
                    qi = _vtable_call(
                        adapter1,
                        0,
                        ctypes.c_long,
                        ctypes.POINTER(_GUID),
                        ctypes.POINTER(ctypes.c_void_p),
                    )
                    adapter3 = ctypes.c_void_p()
                    if (
                        qi(adapter1, ctypes.byref(_IID_IDXGIAdapter3), ctypes.byref(adapter3)) == 0
                        and adapter3.value
                    ):
                        release_adapter3 = _vtable_call(adapter3, 2, wintypes.ULONG)
                        try:
                            qvm = _vtable_call(
                                adapter3,
                                14,
                                ctypes.c_long,
                                wintypes.UINT,
                                ctypes.c_int,
                                ctypes.POINTER(_DXGI_QUERY_VIDEO_MEMORY_INFO),
                            )
                            vmi = _DXGI_QUERY_VIDEO_MEMORY_INFO()
                            if (
                                qvm(
                                    adapter3, 0, _DXGI_MEMORY_SEGMENT_GROUP_LOCAL, ctypes.byref(vmi)
                                )
                                == 0
                            ):
                                budget = _bound_bytes(int(vmi.Budget))
                                proc_dxgi_usage = _bound_bytes(int(vmi.CurrentUsage))
                        finally:
                            release_adapter3(adapter3)
                    adapters.append(
                        {
                            "description": str(desc.Description),
                            "vendor_id": int(desc.VendorId),
                            "device_id": int(desc.DeviceId),
                            "dedicated_video_memory": ded,
                            "dxgi_budget_bytes": budget,
                            "dxgi_current_usage_bytes": proc_dxgi_usage,
                            "luid": _luid_key(desc.AdapterLuid.HighPart, desc.AdapterLuid.LowPart),
                        }
                    )
                finally:
                    release_adapter1(adapter1)
        finally:
            release_factory(factory)
        return adapters

    def _read_pdh_gpu_counters(*, include_utilization: bool = False) -> dict | None:
        """Query Windows PDH GPU Adapter Memory, Process Memory, and optional Engine Utilization."""
        try:
            pdh = ctypes.WinDLL("pdh", use_last_error=True)
        except OSError:
            return None
        pdh.PdhOpenQueryW.argtypes = [
            wintypes.LPCWSTR,
            ctypes.c_size_t,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        pdh.PdhOpenQueryW.restype = wintypes.LONG
        pdh.PdhAddEnglishCounterW.argtypes = [
            wintypes.HANDLE,
            wintypes.LPCWSTR,
            ctypes.c_size_t,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        pdh.PdhAddEnglishCounterW.restype = wintypes.LONG
        pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
        pdh.PdhCollectQueryData.restype = wintypes.LONG
        pdh.PdhGetFormattedCounterArrayW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        pdh.PdhGetFormattedCounterArrayW.restype = wintypes.LONG
        pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]
        pdh.PdhCloseQuery.restype = wintypes.LONG

        query = wintypes.HANDLE()
        if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
            return None
        try:
            c_adapter = wintypes.HANDLE()
            c_proc = wintypes.HANDLE()
            c_eng = wintypes.HANDLE()
            if (
                pdh.PdhAddEnglishCounterW(
                    query, r"\GPU Adapter Memory(*)\Dedicated Usage", 0, ctypes.byref(c_adapter)
                )
                != 0
            ):
                return None
            if (
                pdh.PdhAddEnglishCounterW(
                    query, r"\GPU Process Memory(*)\Dedicated Usage", 0, ctypes.byref(c_proc)
                )
                != 0
            ):
                return None
            has_eng = False
            if include_utilization:
                has_eng = (
                    pdh.PdhAddEnglishCounterW(
                        query, r"\GPU Engine(*)\Utilization Percentage", 0, ctypes.byref(c_eng)
                    )
                    == 0
                )
            if pdh.PdhCollectQueryData(query) != 0:
                return None
            if include_utilization and has_eng:
                time.sleep(0.02)
                if pdh.PdhCollectQueryData(query) != 0:
                    return None

            def read_array(
                counter: wintypes.HANDLE, fmt: int
            ) -> list[tuple[str, int | float]] | None:
                buf_sz = wintypes.DWORD(0)
                cnt = wintypes.DWORD(0)
                rc = pdh.PdhGetFormattedCounterArrayW(
                    counter, fmt, ctypes.byref(buf_sz), ctypes.byref(cnt), None
                )
                if rc == 0 and cnt.value == 0:
                    return []
                if (rc & 0xFFFFFFFF) != _PDH_MORE_DATA or buf_sz.value == 0:
                    return None
                buf = ctypes.create_string_buffer(buf_sz.value)
                rc2 = pdh.PdhGetFormattedCounterArrayW(
                    counter, fmt, ctypes.byref(buf_sz), ctypes.byref(cnt), buf
                )
                if rc2 != 0:
                    return None
                arr = ctypes.cast(buf, ctypes.POINTER(_PDH_FMT_COUNTERVALUE_ITEM_W))
                rows: list[tuple[str, int | float]] = []
                for idx in range(cnt.value):
                    item = arr[idx]
                    if item.FmtValue.CStatus != 0:
                        continue
                    name = item.szName or ""
                    val = (
                        int(item.FmtValue.value.largeValue)
                        if fmt == _PDH_FMT_LARGE
                        else float(item.FmtValue.value.doubleValue)
                    )
                    rows.append((name, val))
                return rows

            adapter_rows = read_array(c_adapter, _PDH_FMT_LARGE)
            proc_rows = read_array(c_proc, _PDH_FMT_LARGE)
            if adapter_rows is None or proc_rows is None:
                return None

            adapter_mem: dict[str, int] = {}
            for name, raw_val in adapter_rows:
                m = _PDH_LUID_RE.fullmatch(name)
                if m is None:
                    continue
                val = _bound_bytes(raw_val)
                if val is None:
                    return None
                luid = m.group(1).lower()
                adapter_mem[luid] = adapter_mem.get(luid, 0) + val

            proc_mem: dict[tuple[int, str], int] = {}
            for name, raw_val in proc_rows:
                m = _PDH_PID_LUID_RE.fullmatch(name)
                if m is None:
                    continue
                pid = int(m.group(1), 10)
                val = _bound_bytes(raw_val)
                if val is None:
                    return None
                key = (pid, m.group(2).lower())
                proc_mem[key] = proc_mem.get(key, 0) + val

            engine_util: dict[tuple[int, str], float] = {}
            if has_eng:
                eng_rows = read_array(c_eng, _PDH_FMT_DOUBLE)
                if eng_rows is not None:
                    for name, raw_pct in eng_rows:
                        m = _PDH_ENG_PID_LUID_RE.fullmatch(name)
                        if m is None:
                            continue
                        if not isinstance(raw_pct, float) or not 0.0 <= raw_pct <= 100.0:
                            continue
                        key = (int(m.group(1), 10), m.group(2).lower())
                        engine_util[key] = max(engine_util.get(key, 0.0), raw_pct)

            return {
                "adapter_memory": adapter_mem,
                "process_memory": proc_mem,
                "engine_utilization": engine_util,
            }
        finally:
            pdh.PdhCloseQuery(query)

    def _resolve_win32_adapter(pci_bus_id: str | None, *, require_amd: bool = False) -> dict | None:
        adapters = _enumerate_dxgi_adapters()
        if not adapters:
            return None
        if pci_bus_id is None:
            pool = [a for a in adapters if not require_amd or a["vendor_id"] == 0x1002]
            return pool[0] if len(pool) == 1 else (pool[0] if pool else None)
        bdfs = _setupapi_display_bdfs()
        ids = bdfs.get(pci_bus_id)
        if ids is None:
            return None
        ven, dev = ids
        if require_amd and ven != 0x1002:
            return None
        matches = [a for a in adapters if a["vendor_id"] == ven and a["device_id"] == dev]
        if len(matches) != 1:
            return None
        return matches[0]


def read_windows_gpu_telemetry(
    pci_bus_id: str | None = None, *, pid: int | None = None
) -> dict | None:
    """Windows DXGI + PDH bounded GPU telemetry, else None (fail-closed)."""
    if not IS_WINDOWS:
        return None
    if pci_bus_id is not None and not valid_pci_bus_id(pci_bus_id):
        raise ValueError(f"invalid PCI bus id: {pci_bus_id!r}")
    if pid is not None and (
        isinstance(pid, bool) or not isinstance(pid, int) or not 1 <= pid <= _MAX_PID
    ):
        raise ValueError(f"invalid pid: {pid!r}")
    adapter = _resolve_win32_adapter(pci_bus_id, require_amd=False)
    if adapter is None:
        return None
    pdh_data = _read_pdh_gpu_counters(include_utilization=True)
    if pdh_data is None:
        return None
    luid = adapter["luid"]
    total = _bound_bytes(adapter["dedicated_video_memory"])
    used = _bound_bytes(pdh_data["adapter_memory"].get(luid))
    if total is None or total <= 0 or used is None or used > total:
        return None
    result = {
        "pci_bus_id": pci_bus_id,
        "luid": luid,
        "description": adapter["description"],
        "vendor_id": adapter["vendor_id"],
        "device_id": adapter["device_id"],
        "total_bytes": total,
        "used_bytes": used,
        "free_bytes": total - used,
        "dxgi_budget_bytes": adapter["dxgi_budget_bytes"],
        "dxgi_current_usage_bytes": adapter["dxgi_current_usage_bytes"],
    }
    if pid is not None:
        proc_vram = _bound_bytes(pdh_data["process_memory"].get((pid, luid)))
        result["process_vram_bytes"] = proc_vram
        result["process_gpu_utilization_pct"] = pdh_data["engine_utilization"].get((pid, luid))
    return result


def read_gpu_memory(pci_bus_id: str | None = None) -> dict | None:
    """Unified cross-platform GPU memory reader (DXGI/PDH on Windows, sysfs on Linux)."""
    if IS_WINDOWS:
        if pci_bus_id is not None and not valid_pci_bus_id(pci_bus_id):
            raise ValueError(f"invalid PCI bus id: {pci_bus_id!r}")
        adapter = _resolve_win32_adapter(pci_bus_id, require_amd=False)
        if adapter is None:
            return None
        pdh_data = _read_pdh_gpu_counters(include_utilization=False)
        if pdh_data is None:
            return None
        total = _bound_bytes(adapter["dedicated_video_memory"])
        used = _bound_bytes(pdh_data["adapter_memory"].get(adapter["luid"]))
        if total is None or total <= 0 or used is None or used > total:
            return None
        return {
            "pci_bus_id": pci_bus_id,
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": total - used,
        }
    if pci_bus_id is None:
        return None
    return read_amd_memory(pci_bus_id)


def read_gpu_process_vram(pid: int, pci_bus_id: str | None = None) -> int | None:
    """Unified cross-platform per-PID GPU VRAM reader."""
    if isinstance(pid, bool) or not isinstance(pid, int) or not 1 <= pid <= _MAX_PID:
        raise ValueError(f"invalid pid: {pid!r}")
    if IS_WINDOWS:
        if pci_bus_id is not None and not valid_pci_bus_id(pci_bus_id):
            raise ValueError(f"invalid PCI bus id: {pci_bus_id!r}")
        from core.platform.process import capture_process_identity

        before = capture_process_identity(pid)
        if before is None:
            return None
        adapter = _resolve_win32_adapter(pci_bus_id, require_amd=False)
        if adapter is None:
            return None
        pdh_data = _read_pdh_gpu_counters(include_utilization=False)
        if pdh_data is None:
            return None
        luid = adapter["luid"]
        # Fail closed if process holds dedicated VRAM on another hardware adapter.
        hw_luids = {a["luid"] for a in _enumerate_dxgi_adapters()}
        for (p_id, p_luid), val in pdh_data["process_memory"].items():
            if p_id == pid and p_luid != luid and p_luid in hw_luids and val > 0:
                return None
        used = pdh_data["process_memory"].get((pid, luid))
        if used is None:
            return None
        bounded = _bound_bytes(used)
        total_vram = adapter.get("dedicated_video_memory")
        if bounded is None or total_vram is None or total_vram <= 0 or bounded > total_vram:
            return None
        after = capture_process_identity(pid)
        if after is None or after != before:
            return None
        return bounded
    if pci_bus_id is None:
        return None
    return read_amd_process_vram(pid, pci_bus_id)


def read_amd_memory(pci_bus_id: str) -> dict | None:
    """Driver-reported VRAM totals for the configured AMD GPU, else None.

    Returns ``{'pci_bus_id', 'total_bytes', 'used_bytes', 'free_bytes'}``.
    Linux reads ``SYSFS_PCI`` (vendor ``0x1002`` / ``amdgpu``); Windows reads
    SetupAPI + DXGI + PDH (vendor ``0x1002``). Counters must satisfy
    ``0 < total <= 2**50`` and ``0 <= used <= total``.
    """
    if not valid_pci_bus_id(pci_bus_id):
        raise ValueError(f"invalid PCI bus id: {pci_bus_id!r}")
    if IS_WINDOWS:
        adapter = _resolve_win32_adapter(pci_bus_id, require_amd=True)
        if adapter is None:
            return None
        pdh_data = _read_pdh_gpu_counters(include_utilization=False)
        if pdh_data is None:
            return None
        total = _bound_bytes(adapter["dedicated_video_memory"])
        used = _bound_bytes(pdh_data["adapter_memory"].get(adapter["luid"]))
        if total is None or total <= 0 or used is None or used > total:
            return None
        return {
            "pci_bus_id": pci_bus_id,
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": total - used,
        }

    dev = SYSFS_PCI / pci_bus_id
    try:
        if not dev.is_dir():
            return None
    except OSError:
        return None
    vendor = _read_bounded(dev / "vendor", _MAX_SYSFS_BYTES)
    if vendor is None:
        return None
    try:
        vendor_text = vendor.decode("ascii").strip().lower()
    except UnicodeDecodeError:
        return None
    if vendor_text != "0x1002":
        return None
    try:
        driver_target = os.readlink(dev / "driver")
    except OSError:
        return None
    if os.path.basename(driver_target.rstrip("/")) != "amdgpu":
        return None
    total_raw = _read_bounded(dev / "mem_info_vram_total", _MAX_SYSFS_BYTES)
    used_raw = _read_bounded(dev / "mem_info_vram_used", _MAX_SYSFS_BYTES)
    if total_raw is None or used_raw is None:
        return None
    try:
        total = _parse_counter(total_raw.decode("ascii"))
        used = _parse_counter(used_raw.decode("ascii"))
    except UnicodeDecodeError:
        return None
    if total is None or used is None:
        return None
    if total <= 0 or used > total:
        return None
    return {
        "pci_bus_id": pci_bus_id,
        "total_bytes": total,
        "used_bytes": used,
        "free_bytes": total - used,
    }


def _proc_starttime(pid: int) -> str | None:
    """Kernel starttime (field 22) of ``/proc/<pid>/stat``, else None."""
    data = _read_bounded(PROC_ROOT / str(pid) / "stat", _STAT_MAX_BYTES)
    if data is None:
        return None
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        return None
    closing = text.rfind(")")
    if closing < 0:
        return None
    fields = text[closing + 1 :].split()
    if len(fields) < 20:
        return None
    starttime = fields[19]
    if len(starttime) > 20 or _UINT_RE.fullmatch(starttime) is None or int(starttime) > 2**64 - 1:
        return None
    return starttime


def _parse_fdinfo_record(text: str) -> tuple[str, int, int | None] | None:
    """Parse one fdinfo file.

    Returns None for ordinary files without DRM keys, else
    ``(pdev, client_id, peak_vram_bytes)`` where the peak is None when no
    ``drm-memory-vram`` line is present. Raises :class:`_Malformed` on any
    malformed/inconsistent DRM metadata.
    """
    pdevs: set[str] = set()
    client_ids: set[int] = set()
    vram: list[int] = []
    seen_drm = False
    for line in text.splitlines():
        key, sep, val = line.partition(":")
        if not sep:
            continue
        key = key.strip()
        val = val.strip()
        if key == "drm-pdev":
            seen_drm = True
            if not valid_pci_bus_id(val):
                raise _Malformed(f"bad drm-pdev: {val!r}")
            pdevs.add(val)
        elif key == "drm-client-id":
            seen_drm = True
            if len(val) > 20 or _UINT_RE.fullmatch(val) is None or int(val) > 2**64 - 1:
                raise _Malformed(f"bad drm-client-id: {val!r}")
            client_ids.add(int(val, 10))
        elif key == "drm-memory-vram":
            seen_drm = True
            match = _VRAM_RE.fullmatch(val)
            if match is None or len(match.group(1)) > 13:
                raise _Malformed(f"bad drm-memory-vram: {val!r}")
            nbytes = int(match.group(1), 10) * 1024
            if nbytes > _MAX_COUNTER_BYTES:
                raise _Malformed("drm-memory-vram exceeds bound")
            vram.append(nbytes)
    if not seen_drm:
        return None
    if len(pdevs) != 1 or len(client_ids) != 1:
        raise _Malformed("inconsistent drm device/client identity")
    peak = max(vram) if vram else None
    return (next(iter(pdevs)), next(iter(client_ids)), peak)


def read_amd_process_vram(pid: int, pci_bus_id: str) -> int | None:
    """Sample VRAM bytes attributed to ``pid`` on the configured AMD GPU."""
    if isinstance(pid, bool) or not isinstance(pid, int) or not 1 <= pid <= _MAX_PID:
        raise ValueError(f"invalid pid: {pid!r}")
    if not valid_pci_bus_id(pci_bus_id):
        raise ValueError(f"invalid PCI bus id: {pci_bus_id!r}")
    if IS_WINDOWS:
        from core.platform.process import capture_process_identity

        before = capture_process_identity(pid)
        if before is None:
            return None
        adapter = _resolve_win32_adapter(pci_bus_id, require_amd=True)
        if adapter is None:
            return None
        pdh_data = _read_pdh_gpu_counters(include_utilization=False)
        if pdh_data is None:
            return None
        luid = adapter["luid"]
        hw_luids = {a["luid"] for a in _enumerate_dxgi_adapters()}
        for (p_id, p_luid), val in pdh_data["process_memory"].items():
            if p_id == pid and p_luid != luid and p_luid in hw_luids and val > 0:
                return None
        used = pdh_data["process_memory"].get((pid, luid))
        if used is None:
            return None
        bounded = _bound_bytes(used)
        total_vram = adapter.get("dedicated_video_memory")
        if bounded is None or total_vram is None or total_vram <= 0 or bounded > total_vram:
            return None
        after = capture_process_identity(pid)
        if after is None or after != before:
            return None
        return bounded

    start_before = _proc_starttime(pid)
    if start_before is None:
        return None
    fdinfo_dir = PROC_ROOT / str(pid) / "fdinfo"
    try:
        numeric = []
        with os.scandir(fdinfo_dir) as entries:
            for entry in entries:
                if _UINT_RE.fullmatch(entry.name):
                    numeric.append(entry.name)
                    if len(numeric) > _FDINFO_MAX_FILES:
                        return None
    except OSError:
        return None
    per_client: dict[int, int] = {}
    try:
        for name in sorted(numeric):
            raw = _read_bounded(fdinfo_dir / name, _FDINFO_MAX_BYTES)
            if raw is None:
                return None
            try:
                text = raw.decode("ascii")
            except UnicodeDecodeError:
                if b"drm-" in raw:
                    raise _Malformed("non-text drm data") from None
                continue
            record = _parse_fdinfo_record(text)
            if record is None:
                continue
            pdev, client_id, peak = record
            if pdev != pci_bus_id:
                if peak is None or peak:
                    raise _Malformed("VRAM used on unexpected device")
                continue
            if peak is None:
                raise _Malformed("matching record without drm-memory-vram")
            per_client[client_id] = max(peak, per_client.get(client_id, 0))
    except _Malformed:
        return None
    start_after = _proc_starttime(pid)
    if start_after is None or start_after != start_before:
        return None
    if not per_client:
        return None
    total = sum(per_client.values())
    return total if total <= _MAX_COUNTER_BYTES else None
