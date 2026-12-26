"""System-wide keyboard event listener.

Primary backend: Linux evdev via raw /dev/input/event* reads (no dependency).
Key devices are discovered by EV_KEY capability (bit 1) and by name, skipping
mouse/power buttons. Requires membership in the `input` group (installer sets
up a udev rule for this).

Fallback backend: X11 XRecord via `ctypes` libX11/libXtst, works on Xorg without
root or input-group permissions (but not on Wayland).
"""

import ctypes
import ctypes.util
import errno
import os
import select
import struct
import threading
import time

# Linux input event constants
EV_KEY = 0x01
EV_SYN = 0x00
KEY_ESC = 1
KEY_MAX = 0x2FF

INPUT_FMT = "llHHI"          # tv_sec, tv_usec, type, code, value
INPUT_SIZE = struct.calcsize(INPUT_FMT)

# evdev key code -> friendly name (subset relevant for big-key resonance)
KEY_NAMES = {
    1: "ESC", 14: "BACKSPACE", 15: "TAB", 28: "ENTER", 42: "SHIFT",
    54: "SHIFT", 29: "CONTROL", 56: "ALT", 125: "SUPER", 57: "SPACE",
    58: "CAPS", 111: "DELETE", 103: "UP", 108: "DOWN", 105: "LEFT",
    106: "RIGHT", 104: "PAGE_UP", 109: "PAGE_DOWN", 102: "HOME", 107: "END",
    112: "KP_ENTER",
}


def _ioctl(fd, req, arg=0):
    import fcntl
    return fcntl.ioctl(fd, req, arg)


# _IOC(_IOC_READ=2, 'E'=0x45, nr, size)
def _ioc_read(nr, size):
    return (2 << 30) | (0x45 << 8) | nr | (size << 16)


def _device_bits(fd, ev, nbytes):
    buf = bytearray(nbytes)
    try:
        _ioctl(fd, _ioc_read(0x20 + ev, nbytes), buf)
        return bytes(buf)
    except OSError:
        return b"\x00" * nbytes


def _is_keyboard(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return False, None
    try:
        # EVIOCGBIT(0, 32 bytes) -> supported event types
        ev_bits = _device_bits(fd, 0, 32)
        if not (ev_bits[0] >> EV_KEY) & 1:
            return False, None
        # EVIOCGBIT(EV_KEY, 96 bytes) -> supported key codes
        key_bits = _device_bits(fd, EV_KEY, 96)
        needed = [1, 30, 48, 57, 28]  # ESC, A, B, SPACE, ENTER
        if not all((key_bits[k // 8] >> (k % 8)) & 1 for k in needed):
            return False, None
        # EVIOCGNAME(256)
        name_buf = bytearray(256)
        try:
            _ioctl(fd, _ioc_read(0x06, 256), name_buf)
            name = name_buf.split(b"\x00", 1)[0].decode("utf-8", "replace")
        except OSError:
            name = os.path.basename(path)
        return True, name
    finally:
        os.close(fd)


class EvdevListener(threading.Thread):
    daemon = True

    def __init__(self, on_key, on_error=None):
        super().__init__(name="MechVibeEvdev")
        self.on_key = on_key          # callback(code, is_down, key_name)
        self.on_error = on_error
        self._stop = threading.Event()
        self._fds = {}
        self._rescan_at = 0.0

    def _scan(self):
        found = {}
        try:
            entries = os.listdir("/dev/input")
        except OSError:
            return found
        for name in sorted(entries):
            if not name.startswith("event"):
                continue
            path = "/dev/input/" + name
            ok, devname = _is_keyboard(path)
            if ok:
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                    found[fd] = (path, devname)
                except OSError:
                    pass
        return found

    def run(self):
        next_scan = 0.0
        while not self._stop.is_set():
            # Re-scan periodically for newly hot-plugged keyboards, but never
            # close/reopen fds that are already working.
            if time.time() >= next_scan:
                next_scan = time.time() + 5.0
                found = self._scan()          # {fd: (path, devname)}
                known_paths = {info[0] for info in self._fds.values()}
                for fd, info in found.items():
                    if info[0] in known_paths:
                        os.close(fd)          # duplicate open; keep existing fd
                        continue
                    self._fds[fd] = info
                # Drop fds whose device disappeared
                live_paths = {info[0] for info in found.values()}
                for fd, info in list(self._fds.items()):
                    if info[0] not in live_paths:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                        self._fds.pop(fd, None)
                if not self._fds:
                    if self.on_error:
                        self.on_error("Cannot read /dev/input keyboard devices — run the installer "
                                      "and log out/in once (adds you to the 'input' group).")
                elif self.on_error:
                    self.on_error(None)
            if not self._fds:
                time.sleep(0.5)
                continue
            try:
                r, _, _ = select.select(list(self._fds), [], [], 0.25)
            except (OSError, ValueError):
                continue
            for fd in r:
                try:
                    data = os.read(fd, INPUT_SIZE * 64)
                except OSError as e:
                    if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        continue
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    self._fds.pop(fd, None)
                    continue
                for off in range(0, len(data) - INPUT_SIZE + 1, INPUT_SIZE):
                    _, _, etype, code, value = struct.unpack_from(INPUT_FMT, data, off)
                    if etype == EV_KEY and code <= KEY_MAX and value in (0, 1, 2):
                        self.on_key(code, value != 0, KEY_NAMES.get(code, ""))

    def close(self):
        self._stop.set()
        for fd in list(self._fds):
            try:
                os.close(fd)
            except OSError:
                pass
        self._fds.clear()


class XRecordListener(threading.Thread):
    """Xorg fallback using libXtst XRecord (no root/input group needed)."""
    daemon = True

    def __init__(self, on_key, on_error=None):
        super().__init__(name="MechVibeXRecord")
        self.on_key = on_key
        self.on_error = on_error
        self._stop = threading.Event()
        self._display = None
        self._ctx = None
        self._libX11 = None
        self._libXtst = None

    def _setup(self):
        x11_name = ctypes.util.find_library("X11")
        xtst_name = ctypes.util.find_library("Xtst")
        if not x11_name or not xtst_name:
            raise RuntimeError("libX11/libXtst not available")
        x11 = ctypes.CDLL(x11_name)
        xtst = ctypes.CDLL(xtst_name)
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XFlush.argtypes = [ctypes.c_void_p]
        xtst.XRecordAllocRange.argtypes = [ctypes.c_ulong]
        xtst.XRecordAllocRange.restype = ctypes.c_void_p
        xtst.XRecordCreateContext.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                              ctypes.c_void_p, ctypes.c_int,
                                              ctypes.POINTER(ctypes.c_void_p), ctypes.c_int]
        xtst.XRecordCreateContext.restype = ctypes.c_ulong
        xtst.XRecordEnableContext.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                              ctypes.c_void_p, ctypes.c_void_p]
        xtst.XRecordFreeContext.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self._libX11, self._libXtst = x11, xtst
        self._display = x11.XOpenDisplay(None)
        if not self._display:
            raise RuntimeError("Cannot open X display")
        class Range8(ctypes.Structure):
            _fields_ = [("first", ctypes.c_ubyte), ("last", ctypes.c_ubyte)]

        class ExtRange(ctypes.Structure):
            _fields_ = [("ext_major", Range8), ("ext_minor", ctypes.c_ushort * 2)]

        class XRecordRange(ctypes.Structure):
            _fields_ = [
                ("core_requests", Range8),
                ("core_replies", Range8),
                ("ext_requests", ExtRange),
                ("ext_replies", ExtRange),
                ("delivered_events", Range8),
                ("device_events", Range8),
                ("errors", Range8),
                ("client_started", ctypes.c_int),
                ("client_died", ctypes.c_int),
            ]

        # Allocate via XRecordAllocRange so alignment matches libXtst
        rng_ptr = xtst.XRecordAllocRange(ctypes.sizeof(XRecordRange))
        if not rng_ptr:
            raise RuntimeError("XRecordAllocRange failed")
        self._range = rng_ptr
        rng = ctypes.cast(rng_ptr, ctypes.POINTER(XRecordRange)).contents
        rng.delivered_events = Range8(2, 3)   # KeyPress / KeyRelease
        rng.device_events = Range8(2, 3)
        ranges = ctypes.POINTER(ctypes.c_void_p)(ctypes.c_void_p(rng_ptr))
        self._ctx = xtst.XRecordCreateContext(self._display, 0, None, 0, ranges, 1)
        if not self._ctx:
            raise RuntimeError("XRecordCreateContext failed")
        return x11, xtst

    def run(self):
        try:
            x11, xtst = self._setup()
        except Exception as e:
            if self.on_error:
                self.on_error(str(e))
            return
        # XRecord callback signature: (cookie, data, data_len)
        CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)
        # XRecord data records: XRecordAnyData header (type 0 = XRecordOfEvents)
        # followed by XEvent (type byte at offset 0, detail byte at offset 1)
        def callback(cookie, data, length):
            if not data or length < 2:
                return
            buf = ctypes.string_at(data, length)
            # Walk records: 8-byte XRecordAnyData header (time:u32, type:u8, pad:3)
            off = 0
            while off + 8 <= len(buf):
                rec_type = buf[off + 4]
                rec_len = 8 if rec_type != 0 else 32  # XEvent is 32 bytes (generic)
                if rec_type == 0 and off + 8 + 2 <= len(buf):
                    ev_type = buf[off + 8]
                    detail = buf[off + 9]
                    if ev_type in (2, 3):  # KeyPress / KeyRelease
                        # evdev keycode = X keycode - 8 for standard PC keyboards
                        code = detail - 8
                        if 0 < code <= KEY_MAX:
                            self.on_key(code, ev_type == 2, KEY_NAMES.get(code, ""))
                off += rec_len
        self._cb = CB(callback)
        xtst.XRecordEnableContext(self._display, self._ctx, self._cb, None)
        # XRecordEnableContext blocks until Display is closed / error
        if self.on_error:
            self.on_error("XRecord stopped")

    def close(self):
        self._stop.set()
        if self._display and self._libX11:
            self._libX11.XCloseDisplay(self._display)
            self._display = None
