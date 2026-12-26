"""Low-latency ALSA PCM playback via ctypes (no external Python deps).

Keeps a single PCM device open and writes pre-rendered 16-bit mono samples
directly, giving sub-millisecond dispatch with no subprocess overhead.
Falls back to `aplay` if libasound is unavailable.
"""

import ctypes
import ctypes.util
import os
import subprocess
import threading

SAMPLE_RATE = 44100

# ALSA constants
SND_PCM_STREAM_PLAYBACK = 0
SND_PCM_ACCESS_RW_INTERLEAVED = 3
SND_PCM_FORMAT_S16_LE = 2
SND_PCM_NONBLOCK = 0x00000001


class AlsaPlayer:
    def __init__(self, device="default", buffer_us=12000):
        self.device = device
        self.buffer_us = buffer_us
        self._lib = None
        self._pcm = ctypes.c_void_p()
        self._lock = threading.Lock()
        self._open = False
        self._load()

    def _load(self):
        name = ctypes.util.find_library("asound")
        if not name:
            return
        lib = ctypes.CDLL(name)
        lib.snd_pcm_open.argtypes = [ctypes.POINTER(ctypes.c_void_p),
                                     ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
        lib.snd_pcm_open.restype = ctypes.c_int
        lib.snd_pcm_set_params.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                           ctypes.c_int, ctypes.c_uint,
                                           ctypes.c_uint, ctypes.c_int,
                                           ctypes.c_uint]
        lib.snd_pcm_set_params.restype = ctypes.c_int
        lib.snd_pcm_writei.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                       ctypes.c_ulong]
        lib.snd_pcm_writei.restype = ctypes.c_int
        lib.snd_pcm_prepare.argtypes = [ctypes.c_void_p]
        lib.snd_pcm_prepare.restype = ctypes.c_int
        lib.snd_pcm_close.argtypes = [ctypes.c_void_p]
        lib.snd_pcm_close.restype = ctypes.c_int
        lib.snd_strerror.argtypes = [ctypes.c_int]
        lib.snd_strerror.restype = ctypes.c_char_p
        self._lib = lib

    def _open_device(self):
        if self._open or not self._lib:
            return self._open
        err = self._lib.snd_pcm_open(
            ctypes.byref(self._pcm), self.device.encode(),
            SND_PCM_STREAM_PLAYBACK, SND_PCM_NONBLOCK)
        if err < 0:
            return False
        # set_params: format, access, channels=1, rate=44100, soft_resample=1, latency_us
        err = self._lib.snd_pcm_set_params(
            self._pcm, SND_PCM_FORMAT_S16_LE, SND_PCM_ACCESS_RW_INTERLEAVED,
            1, SAMPLE_RATE, 1, self.buffer_us)
        if err < 0:
            self._lib.snd_pcm_close(self._pcm)
            self._pcm = ctypes.c_void_p()
            return False
        self._open = True
        return True

    def play(self, pcm_bytes, volume=1.0):
        if not pcm_bytes or volume <= 0:
            return
        with self._lock:
            if not self._open_device():
                self._fallback(pcm_bytes, volume)
                return
            if volume < 0.999:
                import numpy as np
                samples = np.frombuffer(pcm_bytes, dtype="<i2")
                scaled = np.clip(samples.astype(np.float32) * volume, -32767, 32767)
                pcm_bytes = scaled.astype("<i2").tobytes()
            buf = ctypes.create_string_buffer(pcm_bytes, len(pcm_bytes))
            err = self._lib.snd_pcm_writei(self._pcm, buf, len(pcm_bytes) // 2)
            if err == -11:  # -EPIPE underrun
                self._lib.snd_pcm_prepare(self._pcm)
                err = self._lib.snd_pcm_writei(self._pcm, buf, len(pcm_bytes) // 2)
            elif err == -16:  # -EBUSY
                pass
            elif err < 0:
                self._lib.snd_pcm_prepare(self._pcm)

    def _fallback(self, pcm_bytes, volume):
        # Best-effort fallback; adds latency, used only if ALSA ctypes fails
        try:
            env = os.environ.copy()
            with open(os.devnull, "wb") as devnull:
                subprocess.Popen(
                    ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(SAMPLE_RATE), "-c", "1"],
                    stdin=subprocess.PIPE, stdout=devnull, stderr=devnull, env=env
                ).stdin.write(pcm_bytes)
        except Exception:
            pass

    def close(self):
        with self._lock:
            if self._open and self._lib:
                self._lib.snd_pcm_close(self._pcm)
                self._open = False
