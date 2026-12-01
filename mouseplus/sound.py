"""Scroll Sound: a wheel click for every notch.

The clicks are made here in code (no sound files): a soft tap and a few quickly fading rings, like
the detent of a mouse wheel. A click holds nothing harsh and nothing that thumps:
- The tap is noise with its highs filtered away, so it never crackles.
- The whole click goes through a high-pass filter, so it has no low end or offset that would push
  the speaker one way and back (a pop), and it fades in and out of silence.
Each sound comes in a few takes that differ a little in pitch and level and play in turn, so a run
of clicks doesn't sound like a machine gun.
ClickPlayer plays them through Windows' waveOut on its own thread, so asking for a click never
holds up the mouse hook. A click is never cut short: one asked for while another still plays
follows right behind it, and any more than that are skipped, so fast scrolling ticks steadily.
Many audio chips (onboard ones on the audio jack, for one) power their output down whenever
nothing plays, and pop as it comes back. A click on its own would wake it, and pop, every time,
so while clicks come a second stream plays silence that keeps the output awake. It's one looping
buffer that Windows plays by itself, so it costs this thread nothing.
The devices stay open between clicks (opening one takes a moment) and close after a while
without any.
"""
import ctypes
import math
import random
import threading
import time
from array import array
from collections import deque
from ctypes import wintypes

RATE = 44100             # samples per second, 16-bit mono
TAKES = 4                # variations of each sound, played in turn
MIN_GAP = 0.012          # seconds between clicks: a fast glide ticks, it doesn't buzz
_IDLE_CLOSE = 300.0      # seconds without a click before the audio device is closed (opening takes ~80 ms)
_KEEP_AWAKE = 60.0       # seconds after the last click that the silent stream keeps the output awake
_SILENCE = 0.2           # seconds of silence in that stream's looping buffer
_FULL = 0.45             # peak level at 100% volume, as a share of full scale
_ATTACK = 0.0004         # seconds a click takes to come up from silence (a smooth curve)
_RELEASE = 0.003         # seconds its end takes to fade to silence
_TAP = (0.0002, 0.0008)  # seconds the tap's noise takes to come up and to fade
_TAP_HIGHS = 5000        # Hz: the tap's noise is filtered (twice) to stay below this

# name -> (seconds, [(frequency in Hz, fade time in seconds, level)], level of the tap,
#          high-pass cutoff in Hz, loudness next to the other sounds)
SOUNDS = {
    "click": (0.012, [(3000, 0.0015, 1.0), (4600, 0.0007, 0.40), (1800, 0.0022, 0.35)], 0.20, 900, 1.0),
    "tick": (0.014, [(2100, 0.0022, 1.0), (3500, 0.0010, 0.30), (1300, 0.0030, 0.25)], 0.12, 700, 0.95),
    "thock": (0.022, [(820, 0.0042, 1.0), (1550, 0.0024, 0.55), (2700, 0.0011, 0.30)], 0.20, 400, 1.0),
}


def _tap(count: int, seed: str) -> list:
    """The tap: a burst of noise without its highs, the same for every take of a sound."""
    rng = random.Random(seed)
    keep = 1 - math.exp(-2 * math.pi * _TAP_HIGHS / RATE)
    rise, fade = _TAP
    first = second = 0.0
    burst = []
    for i in range(count):
        t = i / RATE
        first += keep * (rng.uniform(-1, 1) - first)
        second += keep * (first - second)
        burst.append(second * (1 - math.exp(-t / rise)) * math.exp(-t / fade))
    peak = max(map(abs, burst)) or 1.0
    return [value / peak for value in burst]


def _highpass(wave: list, cutoff: float) -> list:
    """Remove everything below `cutoff` (two 2nd-order Butterworth stages, 24 dB per octave)."""
    w0 = 2 * math.pi * cutoff / RATE
    alpha, cos = math.sin(w0) / math.sqrt(2), math.cos(w0)
    a0 = 1 + alpha
    b0, b1, a1, a2 = (1 + cos) / 2 / a0, -(1 + cos) / a0, -2 * cos / a0, (1 - alpha) / a0
    for _ in range(2):
        x1 = x2 = y1 = y2 = 0.0
        out = []
        for x in wave:
            y = b0 * x + b1 * x1 + b0 * x2 - a1 * y1 - a2 * y2
            x2, x1, y2, y1 = x1, x, y1, y
            out.append(y)
        wave = out
    return wave


def _envelope(i: int, count: int) -> float:
    """Up from silence along a smooth curve, and down to silence again at the end."""
    rise = min(i / (_ATTACK * RATE), 1.0)
    return (0.5 - 0.5 * math.cos(math.pi * rise)) * min(1.0, (count - 1 - i) / (_RELEASE * RATE))


def samples(sound: str, volume: float, take: int = 0) -> list:
    """One click as 16-bit samples. `volume` is 0..1 as on a volume slider (the level follows its square)."""
    seconds, rings, tap, cutoff, gain = SOUNDS[sound]
    rng = random.Random(f"{sound}/{take}")  # the same take always sounds the same
    pitch = 1 + rng.uniform(-0.04, 0.04) if take else 1.0
    loudness = 1 - rng.uniform(0, 0.12) if take else 1.0
    count = round(seconds * RATE)
    burst = _tap(count, sound)
    wave = []
    for i in range(count):
        t = i / RATE
        value = tap * burst[i]
        for frequency, fade, level in rings:
            value += level * math.sin(2 * math.pi * frequency * pitch * t) * math.exp(-t / fade)
        wave.append(value)
    wave = [value * _envelope(i, count) for i, value in enumerate(_highpass(wave, cutoff))]
    peak = max(map(abs, wave)) or 1.0
    scale = 32767 * _FULL * gain * loudness * min(max(volume, 0.0), 1.0) ** 2 / peak
    return [round(value * scale) for value in wave]


def pcm(sound: str, volume: float, take: int = 0) -> bytes:
    return array("h", samples(sound, volume, take)).tobytes()


# -- waveOut ------------------------------------------------------------------

class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD), ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD), ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD), ("cbSize", wintypes.WORD)]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [("lpData", ctypes.c_void_p), ("dwBufferLength", wintypes.DWORD), ("dwBytesRecorded", wintypes.DWORD),
                ("dwUser", ctypes.c_size_t), ("dwFlags", wintypes.DWORD), ("dwLoops", wintypes.DWORD),
                ("lpNext", ctypes.c_void_p), ("reserved", ctypes.c_size_t)]


_WAVE_MAPPER = 0xFFFFFFFF  # the default output device
_WHDR_DONE = 0x1
_WHDR_LOOP = 0x4 | 0x8     # WHDR_BEGINLOOP | WHDR_ENDLOOP: a buffer that plays over and over
_LOOPS = 0x7FFFFFFF        # how often: 0.2 s of silence this often is more than 10 years
_HDR_SIZE = ctypes.sizeof(_WAVEHDR)


def _winmm():
    winmm = ctypes.WinDLL("winmm")
    winmm.waveOutOpen.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.UINT, ctypes.POINTER(_WAVEFORMATEX),
                                  ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD]
    for name in ("waveOutPrepareHeader", "waveOutUnprepareHeader", "waveOutWrite"):
        getattr(winmm, name).argtypes = [wintypes.HANDLE, ctypes.POINTER(_WAVEHDR), wintypes.UINT]
    for name in ("waveOutReset", "waveOutClose"):
        getattr(winmm, name).argtypes = [wintypes.HANDLE]
    return winmm


class ClickPlayer:
    """Plays wheel clicks. `click()` and `configure()` may be called from any thread and return at once."""

    def __init__(self, sound: str = "click", volume: float = 0.5):
        self._settings = (sound, volume)
        self._wanted = threading.Event()
        self._lock = threading.Lock()
        self._pending = 0        # clicks asked for and not played yet
        self._stale = True       # the takes need making again: new sound or volume
        self._closing = False
        self._thread = None
        # owned by the player thread
        self._winmm = None
        self._device = None
        self._takes = []
        self._take = 0
        self._playing = deque()  # (header, its data) of the clicks in the device, oldest first
        self._awake = None       # (device, header, data) of the silent stream that keeps the output awake
        self._last = 0.0

    def configure(self, sound: str, volume: float):
        with self._lock:
            self._settings, self._stale = (sound, volume), True

    def click(self):
        with self._lock:
            self._pending = 1    # clicks don't queue up: a late one would only play out of time
            if self._thread is None and not self._closing:
                self._thread = threading.Thread(target=self._run, name="ScrollSound", daemon=True)
                self._thread.start()
        self._wanted.set()

    def close(self):
        with self._lock:
            self._closing, thread = True, self._thread
        self._wanted.set()
        if thread:
            thread.join(1)

    # -- player thread ---------------------------------------------------

    def _run(self):
        self._winmm = _winmm()
        try:
            while True:
                if not self._wanted.wait(self._until_idle()):
                    self._rest()
                    continue
                self._wanted.clear()
                with self._lock:
                    if self._closing:
                        return
                    wanted, self._pending = self._pending, 0
                    if self._stale:
                        (sound, volume), self._stale = self._settings, False
                        self._takes = [pcm(sound, volume, take) for take in range(TAKES)] if volume > 0 else []
                now = time.perf_counter()
                if wanted and self._takes and now - self._last >= MIN_GAP:
                    self._last = now
                    self._play()
        finally:
            self._stop_silence()
            self._close_device()

    def _until_idle(self):
        """Seconds until the next stream should be let go of, or None when none is open."""
        ends = [limit for limit, stream in ((_KEEP_AWAKE, self._awake), (_IDLE_CLOSE, self._device)) if stream]
        return max(min(ends) - (time.perf_counter() - self._last), 0.0) if ends else None

    def _rest(self):
        """A while without clicks: let the output sleep, and later close the click stream too."""
        idle = time.perf_counter() - self._last
        if self._awake and idle >= _KEEP_AWAKE:
            self._stop_silence()
        if self._device is not None and idle >= _IDLE_CLOSE:
            self._close_device()

    def _play(self):
        data = self._takes[self._take]
        for _ in range(2):  # once more with a fresh device if this one is gone (unplugged, say)
            if self._device is None:
                self._device = self._open()
                if self._device is None:
                    return
            self._collect()
            if len(self._playing) > 1:
                return  # one plays and one waits behind it: a third would only come late
            buffer = ctypes.create_string_buffer(data, len(data))
            header = _WAVEHDR(lpData=ctypes.addressof(buffer), dwBufferLength=len(data))
            if (self._winmm.waveOutPrepareHeader(self._device, ctypes.byref(header), _HDR_SIZE) == 0
                    and self._winmm.waveOutWrite(self._device, ctypes.byref(header), _HDR_SIZE) == 0):
                self._playing.append((header, buffer))  # behind a click still playing, it follows without a gap
                self._take = (self._take + 1) % len(self._takes)
                self._play_silence()  # after the click, so the click doesn't wait for it
                return
            self._close_device()
            self._stop_silence()  # the output may have changed: wake the new one

    def _collect(self):
        """Take back the clicks the device has finished playing."""
        while self._playing and self._playing[0][0].dwFlags & _WHDR_DONE:
            header, _ = self._playing.popleft()
            self._winmm.waveOutUnprepareHeader(self._device, ctypes.byref(header), _HDR_SIZE)

    def _play_silence(self):
        """Keep the output awake with a stream of silence, unless one already plays."""
        if self._awake:
            return
        device = self._open()
        if device is None:
            return
        size = round(_SILENCE * RATE) * 2
        buffer = ctypes.create_string_buffer(size)
        header = _WAVEHDR(lpData=ctypes.addressof(buffer), dwBufferLength=size, dwFlags=_WHDR_LOOP, dwLoops=_LOOPS)
        if (self._winmm.waveOutPrepareHeader(device, ctypes.byref(header), _HDR_SIZE) == 0
                and self._winmm.waveOutWrite(device, ctypes.byref(header), _HDR_SIZE) == 0):
            self._awake = (device, header, buffer)
        else:
            self._winmm.waveOutReset(device)
            self._winmm.waveOutUnprepareHeader(device, ctypes.byref(header), _HDR_SIZE)
            self._winmm.waveOutClose(device)

    def _stop_silence(self):
        if self._awake:
            device, header, _ = self._awake
            self._winmm.waveOutReset(device)
            self._winmm.waveOutUnprepareHeader(device, ctypes.byref(header), _HDR_SIZE)
            self._winmm.waveOutClose(device)
            self._awake = None

    def _open(self):
        """A new stream on the default output, or None."""
        form = _WAVEFORMATEX(1, 1, RATE, RATE * 2, 2, 16, 0)  # PCM, mono, 16 bit
        device = wintypes.HANDLE()
        if self._winmm.waveOutOpen(ctypes.byref(device), _WAVE_MAPPER, ctypes.byref(form), 0, 0, 0) != 0:
            return None
        return device

    def _close_device(self):
        if self._device is not None:
            self._winmm.waveOutReset(self._device)  # hands every click back, played or not
            for header, _ in self._playing:
                self._winmm.waveOutUnprepareHeader(self._device, ctypes.byref(header), _HDR_SIZE)
            self._playing.clear()
            self._winmm.waveOutClose(self._device)
            self._device = None
