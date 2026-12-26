"""Procedural mechanical-keyboard sound synthesis for MechVibe.

Generates short, realistic switch samples using numpy only (no external sound
assets). Each switch profile has a press (downstroke) and release (upstroke)
sound, with distinct frequency content, click transients, and body resonance.
"""

import math
import wave
import io
import numpy as np

SAMPLE_RATE = 44100


def _noise(n, rng):
    return rng.standard_normal(n).astype(np.float64)


def _bandpass(x, low, high, sr=SAMPLE_RATE):
    """Simple FFT-domain bandpass, adequate for very short transients."""
    n = len(x)
    if n == 0:
        return x
    spec = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    mask = (freqs >= low) & (freqs <= high)
    # smooth-ish edges via cosine rolloff
    out = np.zeros_like(spec)
    out[mask] = spec[mask]
    return np.fft.irfft(out, n=n)


def _damped_tone(t, freq, decay, phase=0.0):
    return np.sin(2 * np.pi * freq * t + phase) * np.exp(-t / decay)


def _envelope(n, attack=0.0004, decay=0.02, sr=SAMPLE_RATE):
    t = np.arange(n) / sr
    env = np.minimum(1.0, t / max(attack, 1e-6))
    env *= np.exp(-t / decay)
    return env


def _normalize(x, peak=0.9):
    m = np.max(np.abs(x))
    if m > 1e-9:
        x = x * (peak / m)
    return np.clip(x, -1.0, 1.0)


PROFILES = {
    "blue": {
        "name": "Blue — Clicky",
        "description": "Sharp tactile click jacket snap, bright and crisp",
        "press": {
            "duration": 0.055,
            "click": (2600, 6200, 0.0045, 0.85),   # (low, high, decay, gain)
            "body": (520, 0.006, 0.32),            # (freq, decay, gain)
            "thock": (170, 0.012, 0.25),
            "buzz": (1200, 0.003, 0.18),
            "tail": (0.030, 0.06),                 # (decay, gain)
        },
        "release": {
            "duration": 0.040,
            "click": (2200, 5200, 0.003, 0.45),
            "body": (610, 0.005, 0.20),
            "thock": (190, 0.009, 0.14),
            "buzz": (1500, 0.002, 0.10),
            "tail": (0.022, 0.03),
        },
    },
    "brown": {
        "name": "Brown — Tactile",
        "description": "Soft tactile bump, muted and rounded",
        "press": {
            "duration": 0.050,
            "click": (900, 2600, 0.003, 0.28),
            "body": (360, 0.008, 0.55),
            "thock": (140, 0.014, 0.42),
            "buzz": (700, 0.004, 0.10),
            "tail": (0.028, 0.09),
        },
        "release": {
            "duration": 0.038,
            "click": (1000, 2800, 0.002, 0.14),
            "body": (430, 0.006, 0.24),
            "thock": (165, 0.010, 0.18),
            "buzz": (800, 0.002, 0.05),
            "tail": (0.020, 0.04),
        },
    },
    "red": {
        "name": "Red — Linear",
        "description": "Smooth quiet linear bottom-out, no click",
        "press": {
            "duration": 0.048,
            "click": (600, 1900, 0.0025, 0.16),
            "body": (300, 0.009, 0.52),
            "thock": (125, 0.016, 0.50),
            "buzz": (450, 0.003, 0.08),
            "tail": (0.026, 0.10),
        },
        "release": {
            "duration": 0.036,
            "click": (700, 2000, 0.002, 0.08),
            "body": (380, 0.006, 0.22),
            "thock": (150, 0.011, 0.20),
            "buzz": (500, 0.002, 0.04),
            "tail": (0.018, 0.04),
        },
    },
    "thock": {
        "name": "Thock — Deep / Foam Modded",
        "description": "Low, creamy, muted pop — modern custom board",
        "press": {
            "duration": 0.070,
            "click": (350, 1300, 0.003, 0.16),
            "body": (230, 0.013, 0.72),
            "thock": (95, 0.024, 0.70),
            "buzz": (300, 0.004, 0.08),
            "tail": (0.040, 0.12),
        },
        "release": {
            "duration": 0.050,
            "click": (400, 1400, 0.002, 0.08),
            "body": (270, 0.009, 0.32),
            "thock": (115, 0.017, 0.30),
            "buzz": (360, 0.003, 0.04),
            "tail": (0.028, 0.05),
        },
    },
    "topre": {
        "name": "Topre — Dome",
        "description": "Silky rubber-dome thump with hollow bass",
        "press": {
            "duration": 0.065,
            "click": (500, 1700, 0.003, 0.14),
            "body": (260, 0.011, 0.60),
            "thock": (110, 0.022, 0.60),
            "buzz": (420, 0.003, 0.06),
            "tail": (0.036, 0.10),
        },
        "release": {
            "duration": 0.045,
            "click": (600, 1800, 0.002, 0.07),
            "body": (310, 0.008, 0.26),
            "thock": (130, 0.014, 0.24),
            "buzz": (480, 0.002, 0.03),
            "tail": (0.024, 0.04),
        },
    },
    "typewriter": {
        "name": "Typewriter — Vintage",
        "description": "Mechanical typebar strike with metallic ring",
        "press": {
            "duration": 0.110,
            "click": (1800, 8000, 0.006, 0.75),
            "body": (780, 0.010, 0.45),
            "thock": (210, 0.018, 0.42),
            "buzz": (2400, 0.012, 0.25),
            "tail": (0.075, 0.14),
        },
        "release": {
            "duration": 0.055,
            "click": (1400, 5000, 0.003, 0.25),
            "body": (900, 0.006, 0.16),
            "thock": (240, 0.010, 0.14),
            "buzz": (1800, 0.004, 0.08),
            "tail": (0.030, 0.04),
        },
    },
}

# Keys that resonate more (large stabilized keys / bottom of case)
BIG_KEYS = {
    "SPACE", "ENTER", "RETURN", "BACKSPACE", "SHIFT", "CONTROL",
    "ALT", "SUPER", "TAB", "CAPS", "ESC", "DELETE", "UP", "DOWN",
    "LEFT", "RIGHT", "PAGE_UP", "PAGE_DOWN", "HOME", "END",
}


def synthesize(profile_id, kind="press", key=None, variation=0.0, seed=None):
    """Return a mono float64 waveform for a single keystroke.

    variation: -1..1 random-ish pitch/timbre offset (caller can pass random value)
    key: optional key name; large keys get deeper, fuller resonance
    """
    prof = PROFILES.get(profile_id, PROFILES["blue"])
    spec = prof[kind]
    sr = SAMPLE_RATE
    n = int(spec["duration"] * sr)
    t = np.arange(n) / sr
    rng = np.random.default_rng(seed)

    # Per-keystroke variation: slight pitch shift and amplitude jitter
    pitch = 1.0 + variation * 0.055 + rng.uniform(-0.02, 0.02)
    amp = 1.0 + variation * 0.10 + rng.uniform(-0.06, 0.06)
    is_big = (key or "").upper() in BIG_KEYS
    if is_big:
        pitch *= 0.82
        amp *= 1.22

    out = np.zeros(n, dtype=np.float64)

    # 1. Sharp broadband click transient (switch jacket / stem impact)
    c_low, c_high, c_dec, c_gain = spec["click"]
    raw = _noise(n, rng) * np.exp(-t / (c_dec * (1.0 + 0.25 * variation)))
    click = _bandpass(raw, c_low * pitch, min(c_high * pitch, sr / 2 - 100))
    out += click * c_gain * 0.65

    # 2. Resonant body of the keycap and plate
    b_freq, b_dec, b_gain = spec["body"]
    if is_big:
        b_dec *= 1.35
    body = _damped_tone(t, b_freq * pitch, b_dec) + \
           _damped_tone(t, b_freq * 1.63 * pitch, b_dec * 0.55, 0.7) * 0.4
    out += body * b_gain

    # 3. Low bottom-out thock against the case
    th_freq, th_dec, th_gain = spec["thock"]
    if is_big:
        th_dec *= 1.5
        th_gain *= 1.3
    thock = _damped_tone(t, th_freq * pitch, th_dec) + \
            _damped_tone(t, th_freq * 2.1 * pitch, th_dec * 0.4, 1.1) * 0.25
    out += thock * th_gain

    # 4. Metallic / plastic buzz harmonic
    z_freq, z_dec, z_gain = spec["buzz"]
    out += _damped_tone(t, z_freq * pitch, z_dec, 0.4) * z_gain

    # 5. Short filtered noise tail (case reverberation)
    t_dec, t_gain = spec["tail"]
    tail = _bandpass(_noise(n, rng) * np.exp(-t / t_dec), 180, 4200)
    out += tail * t_gain

    # Smooth micro-attack so there is no digital DC pop
    atk = max(1, int(0.00025 * sr))
    out[:atk] *= np.linspace(0, 1, atk)
    # Gentle tail fade-out
    fade = max(1, int(0.004 * sr))
    out[-fade:] *= np.linspace(1, 0, fade)

    out = _normalize(out * amp, peak=0.92)
    return out


def to_pcm16(waveform):
    """Convert float waveform [-1,1] to 16-bit little-endian PCM bytes."""
    return (np.clip(waveform, -1, 1) * 32767).astype("<i2").tobytes()


def to_wav_bytes(waveform, sr=SAMPLE_RATE):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(to_pcm16(waveform))
    return buf.getvalue()


class SampleBank:
    """Pre-built variation samples so playback has zero synthesis latency."""

    def __init__(self, profile_id, variations=6):
        self.profile_id = profile_id
        self.variations = variations
        self.press = {}
        self.release = {}
        self.rebuild(profile_id, variations)

    def rebuild(self, profile_id, variations=None):
        if variations is not None:
            self.variations = variations
        self.profile_id = profile_id
        self.press.clear()
        self.release.clear()
        for i in range(self.variations):
            v = (i / max(1, self.variations - 1)) * 2 - 1
            self.press[i] = to_pcm16(synthesize(profile_id, "press", variation=v))
            self.release[i] = to_pcm16(synthesize(profile_id, "release", variation=v))
        # Deeper variants for big keys (space, enter, backspace...)
        self.press_big = {}
        self.release_big = {}
        for i in range(self.variations):
            v = (i / max(1, self.variations - 1)) * 2 - 1
            self.press_big[i] = to_pcm16(
                synthesize(profile_id, "press", key="SPACE", variation=v))
            self.release_big[i] = to_pcm16(
                synthesize(profile_id, "release", key="SPACE", variation=v))

    def get(self, kind, big=False):
        import random
        i = random.randrange(self.variations)
        if kind == "press":
            return (self.press_big if big else self.press)[i]
        return (self.release_big if big else self.release)[i]
