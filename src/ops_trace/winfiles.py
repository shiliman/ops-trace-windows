from __future__ import annotations

import ctypes
import os
import struct
import time
from pathlib import Path
from typing import Iterable

import psutil
from ctypes import wintypes


kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

GENERIC_READ = 0x80000000
FILE_READ_ATTRIBUTES = 0x80
FILE_SHARE_ALL = 0x1 | 0x2 | 0x4
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
FILE_ATTRIBUTE_DIRECTORY = 0x10

FSCTL_QUERY_USN_JOURNAL = 0x000900F4
FSCTL_READ_USN_JOURNAL = 0x000900BB

USN_REASON = {
    0x00000001: "data_overwrite",
    0x00000002: "data_extend",
    0x00000004: "data_truncation",
    0x00000010: "named_data_overwrite",
    0x00000020: "named_data_extend",
    0x00000040: "named_data_truncation",
    0x00000100: "create",
    0x00000200: "delete",
    0x00000400: "ea_change",
    0x00000800: "security_change",
    0x00001000: "rename_old",
    0x00002000: "rename_new",
    0x00004000: "indexable_change",
    0x00008000: "basic_info_change",
    0x00010000: "hard_link_change",
    0x00020000: "compression_change",
    0x00040000: "encryption_change",
    0x00080000: "object_id_change",
    0x00100000: "reparse_point_change",
    0x00200000: "stream_change",
    0x00400000: "transacted_change",
    0x00800000: "integrity_change",
    0x80000000: "close",
}


class USN_JOURNAL_DATA_V0(ctypes.Structure):
    _fields_ = [
        ("UsnJournalID", ctypes.c_ulonglong),
        ("FirstUsn", ctypes.c_longlong),
        ("NextUsn", ctypes.c_longlong),
        ("LowestValidUsn", ctypes.c_longlong),
        ("MaxUsn", ctypes.c_longlong),
        ("MaximumSize", ctypes.c_ulonglong),
        ("AllocationDelta", ctypes.c_ulonglong),
    ]


class READ_USN_JOURNAL_DATA_V0(ctypes.Structure):
    _fields_ = [
        ("StartUsn", ctypes.c_longlong),
        ("ReasonMask", wintypes.DWORD),
        ("ReturnOnlyOnClose", wintypes.DWORD),
        ("Timeout", ctypes.c_ulonglong),
        ("BytesToWaitFor", ctypes.c_ulonglong),
        ("UsnJournalID", ctypes.c_ulonglong),
    ]


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


class LARGE_INTEGER(ctypes.Union):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG), ("QuadPart", ctypes.c_longlong)]


class _FILE_ID_UNION(ctypes.Union):
    _fields_ = [("ObjectId", GUID), ("FileId", LARGE_INTEGER)]


class FILE_ID_DESCRIPTOR(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("dwSize", wintypes.DWORD), ("Type", ctypes.c_int), ("u", _FILE_ID_UNION)]


class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", wintypes.DWORD),
        ("ftCreationTime", wintypes.FILETIME),
        ("ftLastAccessTime", wintypes.FILETIME),
        ("ftLastWriteTime", wintypes.FILETIME),
        ("dwVolumeSerialNumber", wintypes.DWORD),
        ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD),
        ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD),
        ("nFileIndexLow", wintypes.DWORD),
    ]


CreateFileW = kernel32.CreateFileW
CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
CreateFileW.restype = wintypes.HANDLE
DeviceIoControl = kernel32.DeviceIoControl
DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                            ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
DeviceIoControl.restype = wintypes.BOOL
CloseHandle = kernel32.CloseHandle
CloseHandle.argtypes = [wintypes.HANDLE]
CloseHandle.restype = wintypes.BOOL
GetFinalPathNameByHandleW = kernel32.GetFinalPathNameByHandleW
GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
GetFinalPathNameByHandleW.restype = wintypes.DWORD
OpenFileById = kernel32.OpenFileById
OpenFileById.argtypes = [wintypes.HANDLE, ctypes.POINTER(FILE_ID_DESCRIPTOR), wintypes.DWORD,
                         wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
OpenFileById.restype = wintypes.HANDLE


def _norm_path(s: str) -> str:
    if s.startswith("\\\\?\\UNC\\"):
        s = "\\\\" + s[8:]
    elif s.startswith("\\\\?\\"):
        s = s[4:]
    return os.path.normpath(s)


def _handle_to_path(h: int) -> str | None:
    buf = ctypes.create_unicode_buffer(32768)
    n = GetFinalPathNameByHandleW(h, buf, len(buf), 0)
    if n == 0 or n >= len(buf):
        return None
    return _norm_path(buf.value)


def open_volume(drive: str) -> int | None:
    letter = drive.rstrip("\\/").rstrip(":")
    # Zero desired access is enough to resolve ids and does not require elevation.
    h = CreateFileW("\\\\.\\" + letter + ":", 0, FILE_SHARE_ALL, None, OPEN_EXISTING,
                    FILE_FLAG_BACKUP_SEMANTICS, None)
    if h in (None, INVALID_HANDLE_VALUE, ctypes.c_void_p(-1).value):
        return None
    return int(h)


def file_identity(path: str) -> tuple[str | None, int | None]:
    """Return (file reference number as hex, volume serial) for NTFS bookkeeping."""
    h = CreateFileW(str(path), FILE_READ_ATTRIBUTES, FILE_SHARE_ALL, None, OPEN_EXISTING,
                    FILE_FLAG_BACKUP_SEMANTICS, None)
    if h in (None, INVALID_HANDLE_VALUE, ctypes.c_void_p(-1).value):
        return None, None
    try:
        info = BY_HANDLE_FILE_INFORMATION()
        if not kernel32.GetFileInformationByHandle(h, ctypes.byref(info)):
            return None, None
        frn = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
        return f"{frn:016x}", int(info.dwVolumeSerialNumber)
    finally:
        CloseHandle(h)


def path_for_frn(frn: str | int, drive: str = "C:") -> str | None:
    """Resolve a still-existing file/directory by NTFS file id (non-admin)."""
    try:
        ref = int(frn, 16) if isinstance(frn, str) else int(frn)
    except ValueError:
        return None
    hvol = open_volume(drive)
    if hvol is None:
        return None
    try:
        desc = FILE_ID_DESCRIPTOR()
        desc.dwSize = ctypes.sizeof(desc)
        desc.Type = 0  # FileIdType
        desc.FileId.QuadPart = ctypes.c_longlong(ref).value
        h = OpenFileById(hvol, ctypes.byref(desc), 0, FILE_SHARE_ALL, None, FILE_FLAG_BACKUP_SEMANTICS)
        if h in (None, INVALID_HANDLE_VALUE, ctypes.c_void_p(-1).value):
            return None
        try:
            return _handle_to_path(int(h))
        finally:
            CloseHandle(h)
    finally:
        CloseHandle(hvol)


class UsnVolume:
    def __init__(self, drive: str):
        self.drive = drive
        self.handle: int | None = None
        self.journal_id = 0
        self.next_usn = 0
        self.error: str | None = None
        self._resolved_dirs: dict[int, tuple[str | None, float]] = {}
        self.open()

    def open(self) -> bool:
        h = open_volume(self.drive)
        if h is None:
            self.error = f"cannot open volume {self.drive} ({ctypes.get_last_error()})"
            return False
        data = USN_JOURNAL_DATA_V0()
        returned = wintypes.DWORD(0)
        ok = DeviceIoControl(h, FSCTL_QUERY_USN_JOURNAL, None, 0, ctypes.byref(data),
                             ctypes.sizeof(data), ctypes.byref(returned), None)
        if not ok:
            self.error = f"query USN {self.drive} failed ({ctypes.get_last_error()})"
            CloseHandle(h)
            return False
        self.handle = h
        self.journal_id = int(data.UsnJournalID)
        self.next_usn = int(data.NextUsn)
        self.error = None
        return True

    def close(self) -> None:
        if self.handle:
            try:
                CloseHandle(self.handle)
            except Exception:
                pass
            self.handle = None

    def _resolve_dir(self, frn: int) -> str | None:
        now = time.monotonic()
        cached = self._resolved_dirs.get(frn)
        if cached and now - cached[1] < 8 and cached[0]:
            return cached[0]
        p = path_for_frn(frn, self.drive)
        self._resolved_dirs[frn] = (p, now)
        if len(self._resolved_dirs) > 3000:
            cutoff = now - 15
            self._resolved_dirs = {k: v for k, v in self._resolved_dirs.items() if v[1] >= cutoff}
        return p

    def read(self, max_buffer: int = 1024 * 1024) -> list[dict]:
        if self.handle is None and not self.open():
            return []
        req = READ_USN_JOURNAL_DATA_V0(int(self.next_usn), 0xFFFFFFFF, 0, 0, 0, int(self.journal_id))
        buf = ctypes.create_string_buffer(max_buffer)
        returned = wintypes.DWORD(0)
        ok = DeviceIoControl(self.handle, FSCTL_READ_USN_JOURNAL, ctypes.byref(req), ctypes.sizeof(req),
                             buf, max_buffer, ctypes.byref(returned), None)
        if not ok:
            err = ctypes.get_last_error()
            # ERROR_HANDLE_EOF: journal wrapped/reset; re-open from current NextUsn.
            if err in (38, 1179, 6):
                self.close()
                self.open()
            return []
        if returned.value < 8:
            return []
        raw = buf.raw[: returned.value]
        next_usn = struct.unpack_from("<q", raw, 0)[0]
        if next_usn > self.next_usn:
            self.next_usn = next_usn
        out: list[dict] = []
        off = 8
        while off + 60 <= len(raw):
            rec_len, major, minor = struct.unpack_from("<IHH", raw, off)
            if rec_len < 60 or off + rec_len > len(raw):
                break
            if major == 2:
                frn, parent, usn, ftime, reason, source_info, security_id, attrs, name_len, name_off = (
                    struct.unpack_from("<QQQQIIIIHH", raw, off + 8)
                )
                name = raw[off + name_off: off + name_off + name_len].decode("utf-16-le", errors="replace")
                if attrs & FILE_ATTRIBUTE_DIRECTORY:
                    off += rec_len
                    continue
                if name.startswith("$") or ":" in name:
                    off += rec_len
                    continue
                parent_path = self._resolve_dir(parent)
                path = os.path.join(parent_path, name) if parent_path else name
                out.append({
                    "ts": int(ftime / 10000 - 11644473600000),
                    "drive": self.drive,
                    "path": path,
                    "name": name,
                    "frn": f"{frn:016x}",
                    "parent_frn": f"{parent:016x}",
                    "parent_resolved": bool(parent_path),
                    "usn": usn,
                    "reason_mask": reason,
                    "reasons": [v for k, v in USN_REASON.items() if reason & k],
                    "attrs": attrs,
                })
            off += rec_len
        return out


def ntfs_drives() -> list[str]:
    drives: list[str] = []
    for part in psutil.disk_partitions(all=False):
        try:
            if "ntfs" in (part.fstype or "").lower() and "cdrom" not in (part.opts or "").lower():
                drives.append(part.device.rstrip("\\/"))
        except Exception:
            pass
    return drives
