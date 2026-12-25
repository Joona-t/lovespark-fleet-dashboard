"""Fleet agent for macOS (Apple silicon): prints one JSON sample per tick on stdout.

    /usr/bin/python3 -u agent_mac.py [interval_s] [max_life_s]      (or piped: python3 -u - 3 600 < agent_mac.py)

Standard library only, no sudo, Python 3.9+. Everything is measured on this machine:
  CPU per core   host_processor_info tick deltas          Temperatures  IOHID thermal sensors
  Power          IOReport "Energy Model" deltas, SMC PSTR  Fans          SMC F<n>Ac
  GPU            ioreg IOAccelerator PerformanceStatistics Memory        vm_stat + sysctl
The agent exits when stdout closes or after max_life_s, so a dropped SSH session never leaves it running.
"""
import collections
import ctypes
import ctypes.util
import json
import os
import re
import socket
import struct
import subprocess
import sys
import time
import urllib.request
from ctypes import POINTER, addressof, byref, c_char_p, c_double, c_int, c_int32, c_int64, c_long, c_size_t, c_ubyte, \
    c_uint, c_uint32, c_uint64, c_ushort, c_void_p

CF = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
IOK = ctypes.CDLL(ctypes.util.find_library("IOKit"))
LIBC = ctypes.CDLL(ctypes.util.find_library("c"))
UTF8 = 0x08000100

CF.CFStringCreateWithCString.restype = c_void_p
CF.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
CF.CFStringGetCString.restype = ctypes.c_bool
CF.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_long, c_uint32]
CF.CFRelease.argtypes = [c_void_p]
CF.CFArrayGetCount.restype = c_long
CF.CFArrayGetCount.argtypes = [c_void_p]
CF.CFArrayGetValueAtIndex.restype = c_void_p
CF.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_long]
CF.CFDictionaryGetValue.restype = c_void_p
CF.CFDictionaryGetValue.argtypes = [c_void_p, c_void_p]
CF.CFNumberCreate.restype = c_void_p
CF.CFNumberCreate.argtypes = [c_void_p, c_long, c_void_p]
CF.CFNumberGetValue.restype = ctypes.c_bool
CF.CFNumberGetValue.argtypes = [c_void_p, c_long, c_void_p]
CF.CFBooleanGetValue.restype = ctypes.c_bool
CF.CFBooleanGetValue.argtypes = [c_void_p]
CF.CFGetTypeID.restype = ctypes.c_ulong
CF.CFGetTypeID.argtypes = [c_void_p]
CF.CFNumberGetTypeID.restype = ctypes.c_ulong
CF.CFStringGetTypeID.restype = ctypes.c_ulong
CF.CFBooleanGetTypeID.restype = ctypes.c_ulong
CF.CFDictionaryGetTypeID.restype = ctypes.c_ulong
CF.CFDictionaryCreate.restype = c_void_p
CF.CFDictionaryCreate.argtypes = [c_void_p, POINTER(c_void_p), POINTER(c_void_p), c_long, c_void_p, c_void_p]

IOK.IOServiceMatching.restype = c_void_p
IOK.IOServiceMatching.argtypes = [c_char_p]
IOK.IOServiceGetMatchingServices.restype = c_int
IOK.IOServiceGetMatchingServices.argtypes = [c_uint32, c_void_p, POINTER(c_uint32)]
IOK.IOIteratorNext.restype = c_uint32
IOK.IOIteratorNext.argtypes = [c_uint32]
IOK.IOObjectRelease.argtypes = [c_uint32]
IOK.IORegistryEntryCreateCFProperties.restype = c_int
IOK.IORegistryEntryCreateCFProperties.argtypes = [c_uint32, POINTER(c_void_p), c_void_p, c_uint32]
IOK.IORegistryEntryCreateCFProperty.restype = c_void_p
IOK.IORegistryEntryCreateCFProperty.argtypes = [c_uint32, c_void_p, c_void_p, c_uint32]

_CF_NUMBER_TID = CF.CFNumberGetTypeID()
_CF_STRING_TID = CF.CFStringGetTypeID()
_CF_BOOL_TID = CF.CFBooleanGetTypeID()
_CF_DICT_TID = CF.CFDictionaryGetTypeID()
_CF_STRINGS = {}


def cfstr(s):
    ref = _CF_STRINGS.get(s)
    if ref is None:
        ref = CF.CFStringCreateWithCString(None, s.encode(), UTF8)
        _CF_STRINGS[s] = ref
    return ref


def _cf_int(ref):
    if not ref or CF.CFGetTypeID(ref) != _CF_NUMBER_TID:
        return None
    v = c_int64()
    return v.value if CF.CFNumberGetValue(ref, 4, byref(v)) else None   # 4 = kCFNumberSInt64Type


def _cf_bool(ref):
    return bool(CF.CFBooleanGetValue(ref)) if ref and CF.CFGetTypeID(ref) == _CF_BOOL_TID else False


def pystr(ref):
    buf = ctypes.create_string_buffer(256)
    return buf.value.decode("utf-8", "replace") if ref and CF.CFStringGetCString(ref, buf, 256, UTF8) else ""


def sh(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return ""


def sysctl(*keys):
    return sh("/usr/sbin/sysctl", "-n", *keys).strip().splitlines()


# ---------- temperatures: IOHID thermal sensors (usage page 0xff00, usage 5) ----------
class Temps:
    def __init__(self):
        IOK.IOHIDEventSystemClientCreate.restype = c_void_p
        IOK.IOHIDEventSystemClientCreate.argtypes = [c_void_p]
        IOK.IOHIDEventSystemClientSetMatching.argtypes = [c_void_p, c_void_p]
        IOK.IOHIDEventSystemClientCopyServices.restype = c_void_p
        IOK.IOHIDEventSystemClientCopyServices.argtypes = [c_void_p]
        IOK.IOHIDServiceClientCopyProperty.restype = c_void_p
        IOK.IOHIDServiceClientCopyProperty.argtypes = [c_void_p, c_void_p]
        IOK.IOHIDServiceClientCopyEvent.restype = c_void_p
        IOK.IOHIDServiceClientCopyEvent.argtypes = [c_void_p, c_int64, c_int32, c_int64]
        IOK.IOHIDEventGetFloatValue.restype = c_double
        IOK.IOHIDEventGetFloatValue.argtypes = [c_void_p, c_int32]
        page, usage = c_int32(0xFF00), c_int32(5)
        keys = (c_void_p * 2)(cfstr("PrimaryUsagePage"), cfstr("PrimaryUsage"))
        vals = (c_void_p * 2)(CF.CFNumberCreate(None, 3, byref(page)), CF.CFNumberCreate(None, 3, byref(usage)))
        match = CF.CFDictionaryCreate(None, keys, vals, 2,
                                      addressof(c_void_p.in_dll(CF, "kCFTypeDictionaryKeyCallBacks")),
                                      addressof(c_void_p.in_dll(CF, "kCFTypeDictionaryValueCallBacks")))
        self._client = IOK.IOHIDEventSystemClientCreate(None)
        IOK.IOHIDEventSystemClientSetMatching(self._client, match)
        self._services = IOK.IOHIDEventSystemClientCopyServices(self._client)
        CF.CFRelease(match)
        CF.CFRelease(vals[0])
        CF.CFRelease(vals[1])
        product = cfstr("Product")
        self.sensors = []
        for i in range(CF.CFArrayGetCount(self._services) if self._services else 0):
            s = CF.CFArrayGetValueAtIndex(self._services, i)
            prop = IOK.IOHIDServiceClientCopyProperty(s, product)
            name = pystr(prop)
            if prop:
                CF.CFRelease(prop)
            self.sensors.append((name, s))

    def read(self):
        """{group: [values]} where group is the sensor name without its index, e.g. 'pACC MTR Temp Sensor'."""
        groups = collections.defaultdict(list)
        for name, s in self.sensors:
            ev = IOK.IOHIDServiceClientCopyEvent(s, 15, 0, 0)
            if not ev:
                continue
            v = IOK.IOHIDEventGetFloatValue(ev, 15 << 16)
            CF.CFRelease(ev)
            if 0 < v < 150:
                groups[re.sub(r"\s*\d+$", "", name) or "sensor"].append(v)
        return groups


# ---------- SMC: fans and total system power ----------
class SMC:
    class Vers(ctypes.Structure):
        _fields_ = [("major", c_ubyte), ("minor", c_ubyte), ("build", c_ubyte), ("reserved", c_ubyte), ("release", c_ushort)]

    class PLimit(ctypes.Structure):
        _fields_ = [("version", c_ushort), ("length", c_ushort), ("cpu", c_uint32), ("gpu", c_uint32), ("mem", c_uint32)]

    class KeyInfo(ctypes.Structure):
        _fields_ = [("dataSize", c_uint32), ("dataType", c_uint32), ("dataAttributes", c_ubyte)]

    class KeyData(ctypes.Structure):
        pass

    KeyData._fields_ = [("key", c_uint32), ("vers", Vers), ("pLimitData", PLimit), ("keyInfo", KeyInfo),
                        ("result", c_ubyte), ("status", c_ubyte), ("data8", c_ubyte), ("data32", c_uint32),
                        ("bytes", c_ubyte * 32)]

    def __init__(self):
        assert ctypes.sizeof(self.KeyData) == 80
        IOK.IOServiceMatching.restype = c_void_p
        IOK.IOServiceMatching.argtypes = [c_char_p]
        IOK.IOServiceGetMatchingService.restype = c_uint32
        IOK.IOServiceGetMatchingService.argtypes = [c_uint32, c_void_p]
        IOK.IOServiceOpen.argtypes = [c_uint32, c_uint32, c_uint32, POINTER(c_uint32)]
        IOK.IOConnectCallStructMethod.argtypes = [c_uint32, c_uint32, c_void_p, ctypes.c_size_t, c_void_p,
                                                  POINTER(ctypes.c_size_t)]
        service = IOK.IOServiceGetMatchingService(0, IOK.IOServiceMatching(b"AppleSMC"))
        self.conn = c_uint32()
        task = c_uint32.in_dll(LIBC, "mach_task_self_").value
        self.ok = bool(service) and IOK.IOServiceOpen(service, task, 0, byref(self.conn)) == 0
        self.info = {}

    def _call(self, inp):
        out, size = self.KeyData(), ctypes.c_size_t(80)
        if IOK.IOConnectCallStructMethod(self.conn, 2, byref(inp), 80, byref(out), byref(size)) or out.result:
            return None
        return out

    def read(self, key):
        """A numeric SMC key ('flt ', 'ui8 ', 'ui16', 'ui32'), or None when the key does not exist here."""
        if not self.ok:
            return None
        code = struct.unpack(">I", key.encode())[0]
        if key not in self.info:
            q = self.KeyData()
            q.key, q.data8 = code, 9                      # kSMCGetKeyInfo
            r = self._call(q)
            self.info[key] = (r.keyInfo.dataSize, struct.pack(">I", r.keyInfo.dataType)) if r else None
        if not self.info[key]:
            return None
        size, typ = self.info[key]
        q = self.KeyData()
        q.key, q.data8, q.keyInfo.dataSize = code, 5, size   # kSMCReadKey
        r = self._call(q)
        if not r:
            return None
        raw = bytes(r.bytes[:size])
        if typ == b"flt ":
            return struct.unpack("<f", raw)[0]
        if typ in (b"ui8 ", b"ui16", b"ui32"):
            return int.from_bytes(raw, "big")
        return None

    def temp_keys(self):
        """Every float temperature key for CPU cores (Tp*, Te*) and GPU (Tg*), found by walking the key table once."""
        keys = []
        for i in range(int(self.read("#KEY") or 0)):
            q = self.KeyData()
            q.data8, q.data32 = 8, i                      # kSMCGetKeyFromIndex
            r = self._call(q)
            if not r:
                continue
            k = struct.pack(">I", r.key).decode("latin-1")
            if k[:2] in ("Tp", "Te", "Tg") and self.read(k) is not None and self.info[k][1] == b"flt ":
                keys.append(k)
        return keys


# ---------- IOReport "Energy Model": CPU / GPU / ANE / DRAM watts from energy deltas ----------
class Energy:
    def __init__(self):
        L = self.L = ctypes.CDLL("/usr/lib/libIOReport.dylib")
        L.IOReportCopyChannelsInGroup.restype = c_void_p
        L.IOReportCopyChannelsInGroup.argtypes = [c_void_p, c_void_p, c_uint64, c_uint64, c_uint64]
        L.IOReportCreateSubscription.restype = c_void_p
        L.IOReportCreateSubscription.argtypes = [c_void_p, c_void_p, POINTER(c_void_p), c_uint64, c_void_p]
        L.IOReportCreateSamples.restype = c_void_p
        L.IOReportCreateSamples.argtypes = [c_void_p, c_void_p, c_void_p]
        L.IOReportCreateSamplesDelta.restype = c_void_p
        L.IOReportCreateSamplesDelta.argtypes = [c_void_p, c_void_p, c_void_p]
        L.IOReportChannelGetChannelName.restype = c_void_p
        L.IOReportChannelGetChannelName.argtypes = [c_void_p]
        L.IOReportChannelGetUnitLabel.restype = c_void_p
        L.IOReportChannelGetUnitLabel.argtypes = [c_void_p]
        L.IOReportSimpleGetIntegerValue.restype = c_int64
        L.IOReportSimpleGetIntegerValue.argtypes = [c_void_p, c_int32]
        channels = L.IOReportCopyChannelsInGroup(cfstr("Energy Model"), None, 0, 0, 0)
        self.subbed = c_void_p()
        self.sub = L.IOReportCreateSubscription(None, channels, byref(self.subbed), 0, None)
        self.key = cfstr("IOReportChannels")
        self.prev, self.prev_t = self._sample(), time.time()

    def _sample(self):
        return self.L.IOReportCreateSamples(self.sub, self.subbed, None) if self.sub else None

    def read(self):
        """Average watts since the previous call, only for the rails whose counters moved: {'gpu': W, ...}."""
        cur, now = self._sample(), time.time()
        out = {}
        if cur and self.prev and now > self.prev_t:
            delta = self.L.IOReportCreateSamplesDelta(self.prev, cur, None)
            arr = CF.CFDictionaryGetValue(delta, self.key) if delta else None
            for i in range(CF.CFArrayGetCount(arr) if arr else 0):
                ch = CF.CFArrayGetValueAtIndex(arr, i)
                name = pystr(self.L.IOReportChannelGetChannelName(ch))
                which = ("cpu" if name.endswith("CPU Energy") else "gpu" if name == "GPU Energy" else
                         "ane" if name.startswith("ANE") else "dram" if name.startswith("DRAM") else None)
                if not which:
                    continue
                unit = pystr(self.L.IOReportChannelGetUnitLabel(ch)).strip()
                scale = {"mJ": 1e-3, "uJ": 1e-6, "nJ": 1e-9}.get(unit)
                raw = self.L.IOReportSimpleGetIntegerValue(ch, 0)
                if scale and raw > 0:       # a counter that did not move is "not reported" here, never 0 W
                    out[which] = out.get(which, 0.0) + raw * scale / (now - self.prev_t)
            if delta:
                CF.CFRelease(delta)
        if self.prev:
            CF.CFRelease(self.prev)
        self.prev, self.prev_t = cur, now
        return out


# ---------- CPU per core + direct kernel/IOKit readers (zero subprocess per tick) ----------
LIBC.mach_host_self.restype = c_uint32
LIBC.host_processor_info.argtypes = [c_uint32, c_int, POINTER(c_uint32), POINTER(POINTER(c_int32)), POINTER(c_uint32)]
LIBC.host_statistics64.argtypes = [c_uint32, c_int, c_void_p, POINTER(c_uint32)]
LIBC.host_statistics64.restype = c_int
LIBC.host_page_size.argtypes = [c_uint32, POINTER(c_uint32)]
LIBC.host_page_size.restype = c_int
LIBC.sysctlbyname.argtypes = [c_char_p, c_void_p, POINTER(c_size_t), c_void_p, c_size_t]
LIBC.sysctlbyname.restype = c_int
LIBC.sysctl.argtypes = [POINTER(c_int), c_uint, c_void_p, POINTER(c_size_t), c_void_p, c_size_t]
LIBC.sysctl.restype = c_int
LIBC.vm_deallocate.argtypes = [c_uint32, c_void_p, c_size_t]
HOST = LIBC.mach_host_self()


class _VMStat64(ctypes.Structure):
    _fields_ = [
        ("free_count", c_uint32), ("active_count", c_uint32), ("inactive_count", c_uint32),
        ("wire_count", c_uint32), ("zero_fill_count", c_uint64), ("reactivations", c_uint64),
        ("pageins", c_uint64), ("pageouts", c_uint64), ("faults", c_uint64), ("cow_faults", c_uint64),
        ("lookups", c_uint64), ("hits", c_uint64), ("purges", c_uint64),
        ("purgeable_count", c_uint32), ("speculative_count", c_uint32),
        ("decompressions", c_uint64), ("compressions", c_uint64), ("swapins", c_uint64), ("swapouts", c_uint64),
        ("compressor_page_count", c_uint32), ("throttled_count", c_uint32),
        ("external_page_count", c_uint32), ("internal_page_count", c_uint32),
        ("total_uncompressed_pages_in_compressor", c_uint64),
    ]


class _XswUsage(ctypes.Structure):
    _fields_ = [
        ("xsu_total", c_uint64), ("xsu_avail", c_uint64), ("xsu_used", c_uint64),
        ("xsu_pagesize", c_uint32), ("xsu_encrypted", c_ubyte),
    ]


_PAGE_SIZE = c_uint32(0)
if LIBC.host_page_size(HOST, byref(_PAGE_SIZE)) != 0 or not _PAGE_SIZE.value:
    _PAGE_SIZE.value = 16384


def read_vm_stat(total):
    """Memory breakdown via host_statistics64(HOST_VM_INFO64); falls back to vm_stat subprocess."""
    st = _VMStat64()
    cnt = c_uint32(ctypes.sizeof(_VMStat64) // 4)
    if LIBC.host_statistics64(HOST, 4, byref(st), byref(cnt)) != 0:   # 4 = HOST_VM_INFO64
        return parse_vm_stat(sh("/usr/bin/vm_stat"), total)
    page = _PAGE_SIZE.value
    used = (st.internal_page_count - st.purgeable_count + st.wire_count + st.compressor_page_count) * page
    return {"total": total, "used": max(0, min(used, total)), "wired": st.wire_count * page,
            "compressed": st.compressor_page_count * page,
            "cached": (st.external_page_count + st.purgeable_count) * page}


def read_swap_pressure():
    """Swap totals and VM pressure level via sysctlbyname; falls back to sysctl subprocess."""
    sw = _XswUsage()
    sz = c_size_t(ctypes.sizeof(sw))
    rc_sw = LIBC.sysctlbyname(b"vm.swapusage", byref(sw), byref(sz), None, 0)
    press = c_int32(0)
    psz = c_size_t(ctypes.sizeof(press))
    rc_pr = LIBC.sysctlbyname(b"kern.memorystatus_vm_pressure_level", byref(press), byref(psz), None, 0)
    if rc_sw == 0 and rc_pr == 0:
        return int(sw.xsu_total), int(sw.xsu_used), {1: "normal", 2: "warn", 4: "critical"}.get(press.value)
    extra = sysctl("vm.swapusage", "kern.memorystatus_vm_pressure_level")
    st_tot, st_used = parse_swap(extra[0] if extra else "")
    return st_tot, st_used, {"1": "normal", "2": "warn", "4": "critical"}.get(extra[1].strip() if len(extra) > 1 else "")


def read_gpu():
    """Apple GPU utilisation & memory via IOKit IOAccelerator property lookup; falls back to ioreg."""
    it = c_uint32()
    if IOK.IOServiceGetMatchingServices(0, IOK.IOServiceMatching(b"IOAccelerator"), byref(it)) == 0:
        try:
            while True:
                svc = IOK.IOIteratorNext(it)
                if not svc:
                    break
                try:
                    perf = IOK.IORegistryEntryCreateCFProperty(svc, cfstr("PerformanceStatistics"), None, 0)
                    if perf:
                        try:
                            if CF.CFGetTypeID(perf) == _CF_DICT_TID:
                                mref = IOK.IORegistryEntryCreateCFProperty(svc, cfstr("model"), None, 0)
                                name = "Apple GPU"
                                if mref:
                                    try:
                                        if CF.CFGetTypeID(mref) == _CF_STRING_TID:
                                            name = pystr(mref) or "Apple GPU"
                                    finally:
                                        CF.CFRelease(mref)
                                return {
                                    "name": name,
                                    "util": _cf_int(CF.CFDictionaryGetValue(perf, cfstr("Device Utilization %"))),
                                    "renderer": _cf_int(CF.CFDictionaryGetValue(perf, cfstr("Renderer Utilization %"))),
                                    "tiler": _cf_int(CF.CFDictionaryGetValue(perf, cfstr("Tiler Utilization %"))),
                                    "mem_used": _cf_int(CF.CFDictionaryGetValue(perf, cfstr("In use system memory"))),
                                    "mem_alloc": _cf_int(CF.CFDictionaryGetValue(perf, cfstr("Alloc system memory"))),
                                }
                        finally:
                            CF.CFRelease(perf)
                finally:
                    IOK.IOObjectRelease(svc)
        finally:
            IOK.IOObjectRelease(it)
    return parse_gpu(sh("/usr/sbin/ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"))


def read_net():
    """Total 64-bit (rx, tx) bytes across en* interfaces via sysctl IFMIB_IFDATA; falls back to netstat."""
    mib_cnt = (c_int * 5)(4, 18, 0, 1, 1)  # CTL_NET, PF_LINK, NETLINK_GENERIC, IFMIB_SYSTEM, IFMIB_IFCOUNT
    cnt = c_int(0)
    sz = c_size_t(4)
    if LIBC.sysctl(mib_cnt, 5, byref(cnt), byref(sz), None, 0) != 0 or cnt.value <= 0:
        return parse_netstat(sh("/usr/sbin/netstat", "-ibn"))
    rx = tx = 0
    buf = ctypes.create_string_buffer(256)
    mib_row = (c_int * 6)(4, 18, 0, 2, 0, 1)  # IFMIB_IFDATA, idx, IFDATA_GENERAL
    for idx in range(1, cnt.value + 1):
        mib_row[4] = idx
        s = c_size_t(256)
        if LIBC.sysctl(mib_row, 6, buf, byref(s), None, 0) == 0 and s.value >= 132:
            name = buf.raw[:16].split(b"\x00", 1)[0].decode("ascii", "ignore")
            if name.startswith("en"):
                ib, ob = struct.unpack_from("<QQ", buf.raw, 116)  # offsetof(ifmibdata, ifmd_data.ifi_ibytes/obytes)
                rx += ib
                tx += ob
    return rx, tx


def read_disk_io():
    """Cumulative (read, write) bytes via IOKit IOBlockStorageDriver Statistics; falls back to ioreg."""
    it = c_uint32()
    if IOK.IOServiceGetMatchingServices(0, IOK.IOServiceMatching(b"IOBlockStorageDriver"), byref(it)) != 0:
        return parse_disk_io(sh("/usr/sbin/ioreg", "-c", "IOBlockStorageDriver", "-r", "-w", "0", "-k", "Statistics"))
    r_tot = w_tot = 0
    try:
        while True:
            svc = IOK.IOIteratorNext(it)
            if not svc:
                break
            try:
                stats = IOK.IORegistryEntryCreateCFProperty(svc, cfstr("Statistics"), None, 0)
                if stats:
                    try:
                        if CF.CFGetTypeID(stats) == _CF_DICT_TID:
                            r = _cf_int(CF.CFDictionaryGetValue(stats, cfstr("Bytes (Read)")))
                            w = _cf_int(CF.CFDictionaryGetValue(stats, cfstr("Bytes (Write)")))
                            if r:
                                r_tot += r
                            if w:
                                w_tot += w
                    finally:
                        CF.CFRelease(stats)
            finally:
                IOK.IOObjectRelease(svc)
    finally:
        IOK.IOObjectRelease(it)
    return r_tot, w_tot


def read_battery():
    """Battery state via IOKit AppleSmartBattery (None on desktops with no battery); falls back to ioreg."""
    it = c_uint32()
    if IOK.IOServiceGetMatchingServices(0, IOK.IOServiceMatching(b"AppleSmartBattery"), byref(it)) != 0:
        return parse_battery(sh("/usr/sbin/ioreg", "-r", "-n", "AppleSmartBattery", "-w", "0"))
    try:
        svc = IOK.IOIteratorNext(it)
        if not svc:
            return None
        try:
            props = c_void_p()
            if IOK.IORegistryEntryCreateCFProperties(svc, byref(props), None, 0) == 0 and props.value:
                try:
                    cap = _cf_int(CF.CFDictionaryGetValue(props, cfstr("CurrentCapacity")))
                    if cap is None:
                        return None
                    telem = CF.CFDictionaryGetValue(props, cfstr("PowerTelemetryData"))
                    pin = sload = None
                    if telem and CF.CFGetTypeID(telem) == _CF_DICT_TID:
                        v_in = _cf_int(CF.CFDictionaryGetValue(telem, cfstr("SystemPowerIn")))
                        v_ld = _cf_int(CF.CFDictionaryGetValue(telem, cfstr("SystemLoad")))
                        pin = v_in / 1000.0 if v_in is not None else None
                        sload = v_ld / 1000.0 if v_ld is not None else None
                    return {
                        "pct": cap,
                        "charging": _cf_bool(CF.CFDictionaryGetValue(props, cfstr("IsCharging"))),
                        "plugged": _cf_bool(CF.CFDictionaryGetValue(props, cfstr("ExternalConnected"))),
                        "cycles": _cf_int(CF.CFDictionaryGetValue(props, cfstr("CycleCount"))),
                        "power_in_w": pin,
                        "load_w": sload,
                    }
                finally:
                    CF.CFRelease(props)
        finally:
            IOK.IOObjectRelease(svc)
    finally:
        IOK.IOObjectRelease(it)
    return None


def cpu_ticks():
    """Per core (busy, total) tick counters."""
    n, info, cnt = c_uint32(), POINTER(c_int32)(), c_uint32()
    if LIBC.host_processor_info(HOST, 2, byref(n), byref(info), byref(cnt)):      # PROCESSOR_CPU_LOAD_INFO
        return []
    rows = []
    for i in range(n.value):
        user, system, idle, nice = (info[i * 4 + j] & 0xFFFFFFFF for j in range(4))
        rows.append((user + system + nice, user + system + nice + idle))
    LIBC.vm_deallocate(c_uint32.in_dll(LIBC, "mach_task_self_").value, ctypes.cast(info, c_void_p), cnt.value * 4)
    return rows


def cpu_util(prev, cur):
    out = []
    for (b0, t0), (b1, t1) in zip(prev, cur):
        dt = (t1 - t0) & 0xFFFFFFFF
        out.append(round(((b1 - b0) & 0xFFFFFFFF) / dt * 100, 1) if dt else 0.0)
    return out


# ---------- parsers (pure functions; covered by test_fleet.py) ----------
def parse_vm_stat(text, total):
    page = int(m.group(1)) if (m := re.search(r"page size of (\d+) bytes", text)) else 16384
    v = {k.strip(): int(n) for k, n in re.findall(r"^(.+?):\s+(\d+)\.", text, re.M)}
    # Activity Monitor's "Memory Used": app memory (anonymous - purgeable) + wired + compressed.
    used = (v.get("Anonymous pages", 0) - v.get("Pages purgeable", 0) + v.get("Pages wired down", 0)
            + v.get("Pages occupied by compressor", 0)) * page
    return {"total": total, "used": max(0, min(used, total)), "wired": v.get("Pages wired down", 0) * page,
            "compressed": v.get("Pages occupied by compressor", 0) * page,
            "cached": (v.get("File-backed pages", 0) + v.get("Pages purgeable", 0)) * page}


def parse_swap(text):
    def mb(k):
        m = re.search(k + r" = ([\d.]+)([MG])", text)
        return int(float(m.group(1)) * (1 << 30 if m.group(2) == "G" else 1 << 20)) if m else 0
    return mb("total"), mb("used")


def parse_gpu(text):
    def num(k):
        m = re.search(r'"%s"=(\d+)' % re.escape(k), text)
        return int(m.group(1)) if m else None
    m = re.search(r'"model" = "([^"]+)"', text)
    return {"name": m.group(1) if m else "Apple GPU", "util": num("Device Utilization %"),
            "renderer": num("Renderer Utilization %"), "tiler": num("Tiler Utilization %"),
            "mem_used": num("In use system memory"), "mem_alloc": num("Alloc system memory")}


def parse_netstat(text):
    """Total (rx, tx) bytes over the physical en* links."""
    rx = tx = 0
    for line in text.splitlines():
        c = line.split()
        if len(c) >= 10 and c[0].startswith("en") and c[2].startswith("<Link#"):
            rx, tx = rx + int(c[-5]), tx + int(c[-2])
    return rx, tx


def parse_disk_io(text):
    r = sum(int(x) for x in re.findall(r'"Bytes \(Read\)"=(\d+)', text))
    w = sum(int(x) for x in re.findall(r'"Bytes \(Write\)"=(\d+)', text))
    return r, w


def parse_ps(text, top=6):
    rows = []
    for line in text.splitlines():
        c = line.split(None, 3)
        if len(c) == 4:
            try:
                rows.append({"pid": int(c[0]), "cpu": float(c[1]), "mem": int(c[2]) * 1024, "name": c[3].strip()})
            except ValueError:
                pass
    return (sorted(rows, key=lambda r: -r["cpu"])[:top], sorted(rows, key=lambda r: -r["mem"])[:top])


def parse_battery(text):
    def num(k):
        m = re.search(r'"%s"\s*=\s*(-?\d+)' % k, text)
        return int(m.group(1)) if m else None
    if '"CurrentCapacity"' not in text:
        return None
    mw = lambda k: (num(k) / 1000.0) if num(k) is not None else None
    return {"pct": num("CurrentCapacity"), "charging": '"IsCharging" = Yes' in text,
            "plugged": '"ExternalConnected" = Yes' in text, "cycles": num("CycleCount"),
            "power_in_w": mw("SystemPowerIn"), "load_w": mw("SystemLoad")}


def summarise_temps(groups):
    """Sensor groups {name: [values]} -> (cpu_temp, gpu_temp, rows hottest first).

    Headline temperatures are the mean of each group (the SMC die sensors report several readings per core, so the
    mean is the stable figure); every row also carries its hottest reading. CPU prefers the SMC core sensors and
    falls back to the PMU die sensors on machines that expose no Tp*/Te* keys."""
    rows = sorted(({"name": k, "c": round(max(v), 1), "avg": round(sum(v) / len(v), 1), "n": len(v)}
                   for k, v in groups.items() if v), key=lambda r: -r["c"])
    by = {r["name"]: r for r in rows}
    cpu = by.get("CPU cores (SMC)") or by.get("PMU tdie")
    gpu = by.get("GPU (SMC)")
    return (cpu["avg"] if cpu else None, gpu["avg"] if gpu else None, rows)


def ollama_models():
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/ps", timeout=0.6) as r:
            return [{"name": m.get("name"), "vram": m.get("size_vram"), "size": m.get("size")}
                    for m in json.load(r).get("models", [])]
    except Exception:
        return None


def static_info():
    s = sysctl("hw.memsize", "machdep.cpu.brand_string", "hw.model", "hw.ncpu", "hw.perflevel0.logicalcpu",
               "hw.perflevel1.logicalcpu")
    s += [""] * (6 - len(s))
    n, p, e = int(s[3] or 0), int(s[4] or 0), int(s[5] or 0)
    boot = re.search(r"sec = (\d+)", " ".join(sysctl("kern.boottime")))
    return {"host": socket.gethostname().split(".")[0], "os": "macOS " + sh("/usr/bin/sw_vers", "-productVersion").strip(),
            "model": s[2], "cpu_model": s[1], "ncpu": n, "mem_total": int(s[0] or 0),
            # Apple silicon numbers the efficiency cluster first (cpu0..), then the performance cores.
            "core_kinds": (["E"] * e + ["P"] * p) if p + e == n else [],
            "boot": int(boot.group(1)) if boot else None}


def main():
    INTERVAL = float(sys.argv[1]) if len(sys.argv) > 1 else 3.0
    MAX_LIFE = float(sys.argv[2]) if len(sys.argv) > 2 else 600.0
    info = static_info()
    temps, smc, energy = Temps(), SMC(), Energy()
    nfans = int(smc.read("FNum") or 0)
    smc_temps = smc.temp_keys()
    prev_cpu, prev_net, prev_io, prev_t, prev_io_t = cpu_ticks(), None, None, time.time(), time.time()
    started, tick, models = time.time(), 0, None
    # Slow-moving or costly readings refresh every third tick (RESEARCH.md: ~41 ms for the IOHID sensors, 20 ms for
    # ps, 12 ms for the disk ioreg); a machine with no battery is never asked again.
    hid, top_cpu, top_mem, io_rate = {}, [], [], [None, None]
    has_battery, battery = None, None
    time.sleep(min(1.0, INTERVAL))
    while time.time() - started < MAX_LIFE:
        t0 = time.time()
        cur_cpu = cpu_ticks()
        cores = cpu_util(prev_cpu, cur_cpu)
        prev_cpu = cur_cpu
        mem = read_vm_stat(info["mem_total"])
        mem["swap_total"], mem["swap_used"], mem["pressure"] = read_swap_pressure()
        gpu = read_gpu()
        if tick % 3 == 0:
            hid = temps.read()
        groups = collections.defaultdict(list, {k: list(v) for k, v in hid.items()})
        for k in smc_temps:
            v = smc.read(k)
            if v and 0 < v < 150:
                groups["GPU (SMC)" if k[1] == "g" else "CPU cores (SMC)"].append(v)
        cpu_temp, gpu_temp, sensors = summarise_temps(groups)
        watts = energy.read()
        dt = max(1e-3, t0 - prev_t)
        net = read_net()
        rate = lambda cur, prev, span: [max(0, round((c - p) / span)) for c, p in zip(cur, prev)] if prev else [None, None]
        net_rate = rate(net, prev_net, dt)
        prev_net, prev_t = net, t0
        if tick % 3 == 0:
            io = read_disk_io()
            io_rate = rate(io, prev_io, max(1e-3, t0 - prev_io_t))
            prev_io, prev_io_t = io, t0
            top_cpu, top_mem = parse_ps(sh("/bin/ps", "-Aceo", "pid=,pcpu=,rss=,comm="))
        if tick % 5 == 0:
            models = ollama_models()
        st = os.statvfs("/System/Volumes/Data")
        if has_battery is None or (has_battery and tick % 10 == 0):
            battery = read_battery()
            has_battery = battery is not None
        system_w = smc.read("PSTR")
        fans = [{"name": "fan %d" % i, "rpm": round(smc.read("F%dAc" % i) or 0),
                 "max": round(smc.read("F%dMx" % i) or 0)} for i in range(nfans)]
        sample = {
            "t": t0, "kind": "mac", "host": info["host"], "os": info["os"], "model": info["model"],
            "uptime": (t0 - info["boot"]) if info["boot"] else None,
            "cpu": {"model": info["cpu_model"], "util": round(sum(cores) / len(cores), 1) if cores else None,
                    "cores": cores, "kinds": info["core_kinds"], "load": [round(x, 2) for x in os.getloadavg()],
                    "temp": cpu_temp},
            "mem": mem,
            "gpus": [{"index": 0, "name": gpu["name"], "util": gpu["util"], "mem_used": gpu["mem_used"],
                      "mem_total": info["mem_total"], "unified": True, "temp": gpu_temp,
                      "power": round(watts["gpu"], 2) if "gpu" in watts else None,
                      "renderer": gpu["renderer"], "tiler": gpu["tiler"], "mem_alloc": gpu["mem_alloc"]}],
            "power": {"system_w": round(system_w, 2) if system_w else None,
                      "cpu_w": round(watts["cpu"], 2) if "cpu" in watts else None,
                      "gpu_w": round(watts["gpu"], 2) if "gpu" in watts else None,
                      "ane_w": round(watts["ane"], 2) if "ane" in watts else None,
                      "dram_w": round(watts["dram"], 2) if "dram" in watts else None, "battery": battery},
            "temps": sensors, "fans": fans,
            "disks": [{"name": "Macintosh HD", "total": st.f_blocks * st.f_frsize, "free": st.f_bavail * st.f_frsize}],
            "disk_io": {"r": io_rate[0], "w": io_rate[1]}, "net": {"rx": net_rate[0], "tx": net_rate[1]},
            "procs_cpu": top_cpu, "procs_mem": top_mem, "gpu_procs": [], "models": models,
            "agent_ms": None,
        }
        sample["agent_ms"] = round((time.time() - t0) * 1000)
        try:
            sys.stdout.write(json.dumps(sample, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        except (BrokenPipeError, OSError):
            return
        tick += 1
        time.sleep(max(0.2, INTERVAL - (time.time() - t0)))


if __name__ == "__main__":
    main()
