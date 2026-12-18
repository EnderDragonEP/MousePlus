r"""Record what a mouse wheel really sends, to tune Scroll Inertia against a real free-spinning wheel.

    python tools\wheel_recorder.py [out.json]

A small window opens: flick the wheel, let it spin out, and save. It needs nothing but Python
(tkinter and ctypes), and Mouse Plus may keep running: the wheel is read with Raw Input, which sees
what the mouse itself sends, before any hook swallows or replaces it. Events that programs inject
(Mouse Plus's own notches among them) come with no device and are kept apart.

The recording is a JSON file:
    devices  device handle -> its name (the name holds the USB or Bluetooth IDs)
    events   [seconds since the first event, wheel delta (120 = one notch), device handle (0 = injected),
              the event's extra information, Windows' own time stamp in ms]

`--fit recording.json` prints what a recording says about the wheel: how fast it spins, how it slows
down (dv/dt = -(friction + drag * v), the law of mouseplus/smooth.py's Real wheel glide) and how
slow it is when it stops. `--selftest` checks that Raw Input works here, by sending itself a wheel
event that scrolls nothing.
"""
import ctypes
import json
import sys
import threading
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

NOTCH = 120
GAP = 1.0                      # seconds without a wheel event that end a spin
BIN = 0.05                     # seconds of wheel movement per point of the speed curve
PUSH_GAP = 0.12                # a pause this long inside a spin: the wheel was flicked again
WINDOW, STEP = 0.12, 0.04      # the fit measures speed over windows this long, this far apart
MOUSEPLUS_MAGIC = 0x48534352   # mouseplus.winapi.MAGIC: marks what Mouse Plus injects
SELFTEST_MAGIC = 0x57484C52

WM_INPUT, WM_QUIT = 0x00FF, 0x0012
RID_INPUT, RIDI_DEVICENAME = 0x10000003, 0x20000007
RIDEV_INPUTSINK = 0x00000100   # receive input even when another window has the focus
RI_MOUSE_WHEEL = 0x0400
HWND_MESSAGE = wintypes.HWND(-3)
LRESULT = ctypes.c_ssize_t

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HANDLE),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [("usUsagePage", wintypes.USHORT), ("usUsage", wintypes.USHORT),
                ("dwFlags", wintypes.DWORD), ("hwndTarget", wintypes.HWND)]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [("dwType", wintypes.DWORD), ("dwSize", wintypes.DWORD),
                ("hDevice", wintypes.HANDLE), ("wParam", wintypes.WPARAM)]


class _Buttons(ctypes.Structure):
    _fields_ = [("usButtonFlags", wintypes.USHORT), ("usButtonData", wintypes.USHORT)]


class _ButtonsUnion(ctypes.Union):
    _fields_ = [("ulButtons", wintypes.ULONG), ("buttons", _Buttons)]


class RAWMOUSE(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("usFlags", wintypes.USHORT), ("u", _ButtonsUnion), ("ulRawButtons", wintypes.ULONG),
                ("lLastX", wintypes.LONG), ("lLastY", wintypes.LONG), ("ulExtraInformation", wintypes.ULONG)]


class RAWINPUT(ctypes.Structure):
    _fields_ = [("header", RAWINPUTHEADER), ("mouse", RAWMOUSE)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("mi", MOUSEINPUT)]


user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassW.argtypes = (ctypes.POINTER(WNDCLASSW),)
user32.CreateWindowExW.argtypes = (wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                   wintypes.HANDLE, wintypes.HINSTANCE, wintypes.LPVOID)
user32.CreateWindowExW.restype = wintypes.HWND
user32.RegisterRawInputDevices.argtypes = (ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT)
user32.GetRawInputData.argtypes = (wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID,
                                   ctypes.POINTER(wintypes.UINT), wintypes.UINT)
user32.GetRawInputData.restype = wintypes.UINT
user32.GetRawInputDeviceInfoW.argtypes = (wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID,
                                          ctypes.POINTER(wintypes.UINT))
user32.GetRawInputDeviceInfoW.restype = wintypes.UINT
user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
user32.PostThreadMessageW.argtypes = (wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.GetMessageTime.restype = wintypes.LONG
user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
kernel32.GetModuleHandleW.restype = wintypes.HMODULE


class Recorder:
    """Collects every wheel event on a thread of its own, so the window never delays a time stamp."""

    def __init__(self):
        self.events = []    # (time, delta, device handle, extra information, message time)
        self.devices = {}   # device handle -> name
        self.error = ""
        self._tid = 0
        self._ready = threading.Event()
        self._proc = WNDPROC(self._window_proc)  # must stay referenced while the window lives
        self._thread = threading.Thread(target=self._run, name="WheelRecorder", daemon=True)

    def start(self) -> bool:
        self._thread.start()
        self._ready.wait(5)
        return not self.error

    def stop(self):
        if self._thread.is_alive():
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
            self._thread.join(2)

    def _run(self):
        self._tid = kernel32.GetCurrentThreadId()
        instance = kernel32.GetModuleHandleW(None)
        name = "MousePlusWheelRecorder"
        user32.RegisterClassW(ctypes.byref(WNDCLASSW(lpfnWndProc=self._proc, hInstance=instance,
                                                     lpszClassName=name)))
        hwnd = user32.CreateWindowExW(0, name, name, 0, 0, 0, 0, 0, HWND_MESSAGE, None, instance, None)
        mouse = RAWINPUTDEVICE(0x01, 0x02, RIDEV_INPUTSINK, hwnd)  # generic desktop page, mouse
        if not hwnd or not user32.RegisterRawInputDevices(ctypes.byref(mouse), 1, ctypes.sizeof(mouse)):
            self.error = f"Raw Input isn't available (error {ctypes.get_last_error()})."
            self._ready.set()
            return
        self._ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.DispatchMessageW(ctypes.byref(msg))

    def _window_proc(self, hwnd, message, wparam, lparam):
        if message == WM_INPUT:
            now = time.perf_counter()
            raw = RAWINPUT()
            size = wintypes.UINT(ctypes.sizeof(raw))
            got = user32.GetRawInputData(lparam, RID_INPUT, ctypes.byref(raw), ctypes.byref(size),
                                         ctypes.sizeof(RAWINPUTHEADER))
            if got != 0xFFFFFFFF and raw.header.dwType == 0 and raw.mouse.buttons.usButtonFlags & RI_MOUSE_WHEEL:
                delta = ctypes.c_short(raw.mouse.buttons.usButtonData).value
                device = raw.header.hDevice or 0
                if device not in self.devices:
                    self.devices[device] = device_name(device)
                self.events.append((now, delta, device, raw.mouse.ulExtraInformation, user32.GetMessageTime()))
        return user32.DefWindowProcW(hwnd, message, wparam, lparam)


def device_name(device: int) -> str:
    if not device:
        return "(injected by a program)"
    size = wintypes.UINT(0)
    user32.GetRawInputDeviceInfoW(device, RIDI_DEVICENAME, None, ctypes.byref(size))
    name = ctypes.create_unicode_buffer(size.value + 1)
    user32.GetRawInputDeviceInfoW(device, RIDI_DEVICENAME, name, ctypes.byref(size))
    return name.value


def wheel_events(events) -> list:
    """The events of the wheel itself; if none came from a device (some software takes the wheel over
    and injects its own), the injected ones that aren't Mouse Plus's."""
    return [e for e in events if e[2]] or [e for e in events if e[3] != MOUSEPLUS_MAGIC]


def spins(events, gap: float = GAP) -> list:
    """Wheel events grouped into spins: runs the same way with no pause longer than `gap`."""
    found, spin = [], []
    for event in events:
        if not event[1]:
            continue
        if spin and (event[0] - spin[-1][0] > gap or (event[1] > 0) != (spin[-1][1] > 0)):
            found.append(spin)
            spin = []
        spin.append(event)
    if spin:
        found.append(spin)
    return found


def speed_curve(spin) -> list:
    """(seconds into the spin, notches per second) for every BIN of it."""
    start = spin[0][0]
    bins = [0.0] * (int((spin[-1][0] - start) / BIN) + 1)
    for event in spin:
        bins[int((event[0] - start) / BIN)] += abs(event[1])
    return [((i + 0.5) * BIN, units / NOTCH / BIN) for i, units in enumerate(bins)]


def describe(spin) -> str:
    notches = sum(abs(e[1]) for e in spin) / NOTCH
    peak = max(speed for _, speed in speed_curve(spin))
    way = "up" if spin[0][1] > 0 else "down"
    return f"{way:<4}  {notches:6.1f} notches in {spin[-1][0] - spin[0][0]:4.1f} s, {peak:4.0f} a second at most"


def coasts(events) -> list:
    """Every stretch in which the wheel only slowed down: (its speeds in notches a second, one
    every STEP from the fastest on; whether it stopped by itself; its last events)."""
    found = []
    for run in spins(events, PUSH_GAP):
        times = [e[0] for e in run]
        if times[-1] - times[0] < 0.3:
            continue
        total, turned = 0.0, []
        for event in run:
            total += abs(event[1]) / NOTCH
            turned.append(total)
        speeds, at, first, last = [], times[0], 0, 0
        while at + WINDOW <= times[-1]:
            # Between two events, so the mouse's report rate doesn't show up as a ripple.
            while times[first] < at:
                first += 1
            while last + 1 < len(times) and times[last + 1] <= at + WINDOW:
                last += 1
            if last > first:
                speeds.append((turned[last] - turned[first]) / (times[last] - times[first]))
            at += STEP
        if len(speeds) < 4:
            continue
        natural = speeds[-1] < 120  # a finger stops it while it's still fast
        speeds = speeds[speeds.index(max(speeds)):len(speeds) if natural else -2]
        found.append((speeds, natural, run[-4:]))
    return found


def fit(events) -> dict:
    """Friction (notches a second, every second) and drag (per second) of dv/dt = -(friction + drag * v),
    by least squares over every coast, plus the speeds the wheel reached and stopped at."""
    found = coasts(events)
    apart = round(WINDOW / STEP)  # windows this many steps apart share no events
    samples = [((speeds[i] + speeds[i + apart]) / 2, (speeds[i] - speeds[i + apart]) / WINDOW)
               for speeds, _, _ in found for i in range(1, len(speeds) - apart)]
    samples = [(speed, slowdown) for speed, slowdown in samples if speed > 60]
    if len(samples) < 10:
        return {}
    count = len(samples)
    mean_speed = sum(speed for speed, _ in samples) / count
    mean_slowdown = sum(slowdown for _, slowdown in samples) / count
    drag = (sum((speed - mean_speed) * (slowdown - mean_slowdown) for speed, slowdown in samples)
            / sum((speed - mean_speed) ** 2 for speed, _ in samples))
    stops = sorted(sum(abs(e[1]) for e in tail[1:]) / NOTCH / (tail[-1][0] - tail[0][0])
                   for _, natural, tail in found if natural and tail[-1][0] > tail[0][0])
    launches = sorted(speeds[0] for speeds, _, _ in found)
    return {"coasts": len(found), "friction": mean_slowdown - drag * mean_speed, "drag": drag,
            "stop": stops[len(stops) // 2] if stops else 0.0, "slowest": launches[0], "fastest": launches[-1]}


def report(path: Path) -> int:
    recording = json.loads(path.read_text(encoding="utf-8"))
    events = wheel_events([tuple(event) for event in recording["events"]])
    for i, spin in enumerate(spins(events)):
        print(f"{i + 1:>3}  {describe(spin)}")
    result = fit(events)
    if not result:
        print("Too little spinning to fit: record more flicks, and let the wheel spin out.")
        return 1
    print(f"\n{result['coasts']} coasts, in notches a second:")
    print(f"  spinning at   {result['slowest']:.0f} to {result['fastest']:.0f} after a flick")
    print(f"  slowing down  {result['friction']:.0f} + {result['drag']:.2f} x speed, every second")
    print(f"  stopping at   {result['stop']:.0f}")
    return 0


def save(recorder: Recorder, path: Path):
    events = list(recorder.events)
    start = events[0][0] if events else 0.0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "recorded": datetime.now().isoformat(timespec="seconds"),
        "devices": {str(device): name for device, name in recorder.devices.items()},
        "events": [[round(t - start, 6), delta, device, extra, stamp] for t, delta, device, extra, stamp in events],
    }), encoding="utf-8")


def selftest() -> int:
    recorder = Recorder()
    if not recorder.start():
        print(recorder.error)
        return 1
    # A wheel event that turns nothing: it reaches Raw Input like any other but scrolls no window.
    event = INPUT(0, MOUSEINPUT(0, 0, 0, 0x0800, 0, SELFTEST_MAGIC))
    user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT))
    time.sleep(0.3)
    recorder.stop()
    seen = [e for e in recorder.events if e[3] == SELFTEST_MAGIC]
    print("events:", recorder.events)
    print("ok" if seen and seen[0][1:3] == (0, 0) else "FAILED: the test event didn't arrive")
    return 0 if seen else 1


def main(path: Path) -> int:
    import tkinter as tk
    from tkinter import ttk

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    recorder = Recorder()
    if not recorder.start():
        print(recorder.error)
        return 1

    root = tk.Tk()
    root.title("Mouse Plus wheel recorder")
    root.attributes("-topmost", True)
    scale = root.winfo_fpixels("1i") / 96
    width, height = round(560 * scale), round(190 * scale)
    frame = ttk.Frame(root, padding=round(16 * scale))
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="Record your wheel's free spin", font=("Segoe UI", 14, "bold")).pack(anchor="w")
    ttk.Label(frame, justify="left", wraplength=width, font=("Segoe UI", 10), text=(
        "1.  Let the wheel spin freely (free-spin mode, or SmartShift on).\n"
        "2.  Keep the cursor over this window, so nothing else scrolls.\n"
        "3.  Flick the wheel and let it spin until it stops by itself. Count to two, then flick again.\n"
        "4.  Do about 15 flicks: gentle, medium and as hard as you can, some up and some down.\n"
        "5.  For the last few, stop the spinning wheel with your finger, as you would to stop scrolling.\n"
        "6.  Click Save and close.")).pack(anchor="w", pady=(round(6 * scale), round(10 * scale)))
    status = ttk.Label(frame, font=("Segoe UI", 10, "bold"), text="Waiting for the wheel...")
    status.pack(anchor="w")
    canvas = tk.Canvas(frame, width=width, height=height, background="white", highlightthickness=1,
                       highlightbackground="#c8c8c8")
    canvas.pack(pady=round(8 * scale))
    log = tk.Text(frame, width=70, height=8, font=("Consolas", 9), state="disabled", relief="flat",
                  background=root.cget("background"))
    log.pack(anchor="w")
    shown = [-1]  # events drawn so far

    def draw(spin):
        canvas.delete("all")
        curve = speed_curve(spin)
        top = max(max(speed for _, speed in curve), 10.0)
        end = max(curve[-1][0], 1.0)
        pad = round(8 * scale)
        points = [coordinate for t, speed in curve for coordinate in
                  (pad + t / end * (width - 2 * pad), height - pad - speed / top * (height - 2 * pad))]
        if len(points) >= 4:
            canvas.create_line(*points, fill="#0269c1", width=max(2, round(2 * scale)))
        canvas.create_text(width - pad, pad, anchor="ne", fill="#606060", font=("Segoe UI", 9),
                           text=f"last spin: speed over {end:.1f} s, up to {top:.0f} notches a second")

    def refresh():
        count = len(recorder.events)
        if count != shown[0]:
            shown[0] = count
            found = spins(wheel_events(recorder.events[:count]))
            if found:
                draw(found[-1])
                status.config(text=f"{len(found)} spin{'s' if len(found) != 1 else ''} recorded")
                lines = [f"{i + 1:>3}  {describe(spin)}" for i, spin in enumerate(found)][-8:]
                log.config(state="normal")
                log.delete("1.0", "end")
                log.insert("1.0", "\n".join(lines))
                log.config(state="disabled")
        root.after(150, refresh)

    def close():
        recorder.stop()
        save(recorder, path)
        root.destroy()

    ttk.Button(frame, text="Save and close", command=close).pack(anchor="e", pady=(round(8 * scale), 0))
    root.protocol("WM_DELETE_WINDOW", close)
    refresh()
    root.mainloop()

    found = spins(wheel_events(recorder.events))
    print(f"Saved {len(recorder.events)} wheel events, {len(found)} spins, to {path}")
    for device, name in recorder.devices.items():
        print(f"  device {device}: {name}")
    for i, spin in enumerate(found):
        print(f"{i + 1:>3}  {describe(spin)}")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv[1:]:
        sys.exit(selftest())
    if sys.argv[1:2] == ["--fit"] and len(sys.argv) == 3:
        sys.exit(report(Path(sys.argv[2])))
    out = sys.argv[1] if len(sys.argv) > 1 else f"wheel-{datetime.now():%Y%m%d-%H%M%S}.json"
    sys.exit(main(Path(out)))
