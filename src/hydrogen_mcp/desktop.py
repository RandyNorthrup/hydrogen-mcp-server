"""Windows desktop access scoped to the configured Hydrogen executable."""

# Windows-only types appear in annotations. Python 3.13 on Linux and macOS must not evaluate them.
from __future__ import annotations

import ctypes
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from ctypes import wintypes
from io import BytesIO
from pathlib import Path
from threading import Lock
from time import sleep
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

if sys.platform == "win32":
    import win32api
    import win32con
    import win32gui
    import win32process
    import win32ui
    from PIL import Image

MAX_CAPTURE_PIXELS = 16_777_216
CAPTURE_FLAGS = 3  # PW_CLIENTONLY | PW_RENDERFULLCONTENT
PIXEL_BYTES = 4
INPUT_KEYBOARD = 1
KEY_RELEASE = 2
KEY_UNICODE = 4
DRAG_STEPS = 12
_INPUT_LOCK = Lock()
OEM_KEYS = {
    "PLUS": 0xBB,
    "COMMA": 0xBC,
    "MINUS": 0xBD,
    "PERIOD": 0xBE,
    "BACKSLASH": 0xDC,
}


class DesktopAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Pointer(DesktopAction):
    action: Literal["click", "double_click", "right_click", "scroll", "drag"]
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    to_x: int | None = Field(default=None, ge=0)
    to_y: int | None = Field(default=None, ge=0)
    scroll_steps: int = Field(default=0, ge=-20, le=20)


class Keyboard(DesktopAction):
    action: Literal["keys"]
    keys: list[Annotated[str, Field(min_length=1, max_length=16)]] = Field(
        min_length=1, max_length=5
    )


class Text(DesktopAction):
    action: Literal["text"]
    text: str = Field(min_length=1, max_length=1024)


type Command = Pointer | Keyboard | Text


class _Mouse(ctypes.Structure):
    _fields_ = [
        ("x", wintypes.LONG),
        ("y", wintypes.LONG),
        ("data", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("extra", ctypes.c_size_t),
    ]


class _Key(ctypes.Structure):
    _fields_ = [
        ("code", wintypes.WORD),
        ("scan", wintypes.WORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("extra", ctypes.c_size_t),
    ]


class _InputValue(ctypes.Union):
    _fields_ = [("mouse", _Mouse), ("key", _Key)]


class _Input(ctypes.Structure):
    _fields_ = [("kind", wintypes.DWORD), ("value", _InputValue)]


class _BitmapHeader(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("width", wintypes.LONG),
        ("height", wintypes.LONG),
        ("planes", wintypes.WORD),
        ("bit_count", wintypes.WORD),
        ("compression", wintypes.DWORD),
        ("image_size", wintypes.DWORD),
        ("x_resolution", wintypes.LONG),
        ("y_resolution", wintypes.LONG),
        ("colors_used", wintypes.DWORD),
        ("colors_important", wintypes.DWORD),
    ]


def _top_down_bitmap(device: int, bitmap: int, width: int, height: int) -> Image.Image:
    # A negative height explicitly requests rows from the top-left, in client coordinate order.
    size = width * height * PIXEL_BYTES
    header = _BitmapHeader(
        ctypes.sizeof(_BitmapHeader), width, -height, 1, 8 * PIXEL_BYTES, 0, size
    )
    pixels = ctypes.create_string_buffer(size)
    get_bits = ctypes.WinDLL("gdi32", use_last_error=True).GetDIBits
    get_bits.argtypes = (
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(_BitmapHeader),
        wintypes.UINT,
    )
    get_bits.restype = ctypes.c_int
    if get_bits(device, bitmap, 0, height, pixels, ctypes.byref(header), 0) != height:
        raise OSError("Windows could not read the Hydrogen window bitmap.")
    return Image.frombytes("RGB", (width, height), pixels.raw, "raw", "BGRX")


def _win32() -> ctypes.WinDLL:
    if sys.platform != "win32":
        raise ValueError(
            "Hydrogen desktop controls require an interactive Windows session."
        )
    return ctypes.WinDLL("user32", use_last_error=True)


@contextmanager
def _dpi_context() -> Iterator[ctypes.WinDLL]:
    user32 = _win32()
    set_dpi = user32.SetThreadDpiAwarenessContext
    set_dpi.argtypes = (ctypes.c_void_p,)
    set_dpi.restype = ctypes.c_void_p
    previous = set_dpi(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    try:
        yield user32
    finally:
        if previous:
            set_dpi(previous)


def _expected_app(executable: str) -> Path:
    found = shutil.which(executable)
    if found is None:
        raise FileNotFoundError("Configured Hydrogen application was not found.")
    return Path(found).resolve(strict=True)


def _owner(window: int) -> tuple[int, Path] | None:
    try:
        _, owner_pid = win32process.GetWindowThreadProcessId(window)
        access = win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ
        handle = win32api.OpenProcess(access, False, owner_pid)
        try:
            name = win32process.GetModuleFileNameEx(handle, 0)
        finally:
            win32api.CloseHandle(handle)
        return owner_pid, Path(name).resolve(strict=True)
    except (win32api.error, OSError):
        return None


def _validate_window(executable: str, window: int) -> tuple[int, int]:
    if not win32gui.IsWindowVisible(window) or win32gui.IsIconic(window):
        raise ValueError("Choose a visible, restored Hydrogen window.")
    owner = _owner(window)
    if (
        owner is None
        or owner[1] != _expected_app(executable)
        or win32gui.GetAncestor(window, win32con.GA_ROOT) != window
    ):
        raise ValueError(
            "The selected window does not belong to the configured Hydrogen application."
        )
    _, _, width, height = win32gui.GetClientRect(window)
    return width, height


def list_windows(executable: str) -> list[dict[str, object]]:
    with _dpi_context():
        expected = _expected_app(executable)
        windows: list[dict[str, object]] = []

        def collect(window: int, _unused: None) -> bool:
            if not win32gui.IsWindowVisible(window):
                return True
            owner = _owner(window)
            if owner is not None and owner[1] == expected:
                _, _, width, height = win32gui.GetClientRect(window)
                windows.append(
                    {
                        "window": window,
                        "pid": owner[0],
                        "title": win32gui.GetWindowText(window),
                        "class": win32gui.GetClassName(window),
                        "width": width,
                        "height": height,
                        "foreground": win32gui.GetForegroundWindow() == window,
                        "minimized": bool(win32gui.IsIconic(window)),
                    }
                )
            return True

        win32gui.EnumWindows(collect, None)
        return windows


def main_window_ready(executable: str, earlier: frozenset[int]) -> bool:
    """Report whether a newly started Hydrogen finished loading its main window.

    Hydrogen 1.2 titles its splash screen "Hydrogen" and its main window
    "Hydrogen <version> - <song>". The splash closes when loading is complete.
    Windows listed in earlier belong to instances that were already open.
    """
    titles = [
        str(item["title"])
        for item in list_windows(executable)
        if item["window"] not in earlier
    ]
    return "Hydrogen" not in titles and any(
        title.startswith("Hydrogen ") for title in titles
    )


def capture(executable: str, window: int) -> bytes:
    with _dpi_context() as user32:
        width, height = _validate_window(executable, window)
        if not 0 < width * height <= MAX_CAPTURE_PIXELS:
            raise ValueError("Window size is outside the supported capture range.")
        window_dc = win32gui.GetDC(window)
        origin = win32ui.CreateDCFromHandle(window_dc)
        bitmap = win32ui.CreateBitmap()
        try:
            bitmap.CreateCompatibleBitmap(origin, width, height)
            target = origin.CreateCompatibleDC()
            try:
                target.SelectObject(bitmap)
                printer = user32.PrintWindow
                printer.argtypes = (wintypes.HWND, wintypes.HDC, wintypes.UINT)
                printer.restype = wintypes.BOOL
                if not printer(window, target.GetSafeHdc(), CAPTURE_FLAGS):
                    raise OSError("Windows could not render this Hydrogen window.")
            finally:
                target.DeleteDC()
            screenshot = _top_down_bitmap(window_dc, bitmap.GetHandle(), width, height)
            if screenshot.getbbox() is None:
                raise OSError(
                    "Hydrogen returned a blank capture. Bring its window to the foreground and retry."
                )
            with BytesIO() as output:
                screenshot.save(output, format="PNG")
                return output.getvalue()
        finally:
            if bmp_handle := bitmap.GetHandle():
                win32gui.DeleteObject(bmp_handle)
            win32gui.ReleaseDC(window, window_dc)


def _key_code(key: str) -> int:
    name = key.upper()
    if len(name) == 1 and name.isascii() and name.isalnum():
        return ord(name)
    if name in OEM_KEYS:
        return OEM_KEYS[name]
    aliases = {
        "CTRL": "CONTROL",
        "ALT": "MENU",
        "ENTER": "RETURN",
        "ESC": "ESCAPE",
        "BACKSPACE": "BACK",
        "PAGEUP": "PRIOR",
        "PAGEDOWN": "NEXT",
    }
    supported = {
        "CONTROL",
        "MENU",
        "SHIFT",
        "RETURN",
        "ESCAPE",
        "BACK",
        "SPACE",
        "TAB",
        "UP",
        "DOWN",
        "LEFT",
        "RIGHT",
        "HOME",
        "END",
        "INSERT",
        "DELETE",
        "PRIOR",
        "NEXT",
    }
    name = aliases.get(name, name)
    if name not in supported and name not in {f"F{number}" for number in range(1, 25)}:
        raise ValueError(f"Unsupported keyboard key: {key}.")
    return int(getattr(win32con, f"VK_{name}"))


def _shortcut(keys: list[str]) -> list[_Input]:
    codes = [_key_code(key) for key in keys]
    code_set = set(codes)
    if (
        win32con.VK_MENU in code_set
        and bool({win32con.VK_TAB, win32con.VK_ESCAPE} & code_set)
    ) or {win32con.VK_CONTROL, win32con.VK_ESCAPE} <= code_set:
        raise ValueError(
            "Windows task-switching shortcuts are outside Hydrogen's window controls."
        )
    return [_event(code) for code in codes] + [
        _event(code, flags=KEY_RELEASE) for code in reversed(codes)
    ]


def _event(code: int, scan: int = 0, flags: int = 0) -> _Input:
    return _Input(INPUT_KEYBOARD, _InputValue(key=_Key(code, scan, flags, 0, 0)))


def _send_keys(user32: ctypes.WinDLL, events: list[_Input]) -> None:
    data = (_Input * len(events))(*events)
    send = user32.SendInput
    send.argtypes = (wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int)
    send.restype = wintypes.UINT
    if send(len(events), data, ctypes.sizeof(_Input)) != len(events):
        raise OSError("Windows rejected keyboard input to Hydrogen.")


def _screen_point(
    window: int, width: int, height: int, x: int, y: int
) -> tuple[int, int]:
    if not (0 <= x < width and 0 <= y < height):
        raise ValueError(
            "Pointer coordinates must be inside the Hydrogen window capture."
        )
    point = win32gui.ClientToScreen(window, (x, y))
    occupant = win32gui.WindowFromPoint(point)
    if win32gui.GetAncestor(occupant, win32con.GA_ROOT) != window:
        raise ValueError("A different window covers the selected Hydrogen coordinates.")
    return point


def _pointer(window: int, width: int, height: int, command: Pointer) -> None:
    x, y = _screen_point(window, width, height, command.x, command.y)
    paths: list[tuple[int, int]] = []
    if command.action == "drag":
        if command.to_x is None or command.to_y is None:
            raise ValueError("A drag requires to_x and to_y.")
        for step in range(1, DRAG_STEPS + 1):
            x_next = round(command.x + (command.to_x - command.x) * step / DRAG_STEPS)
            y_next = round(command.y + (command.to_y - command.y) * step / DRAG_STEPS)
            paths.append(_screen_point(window, width, height, x_next, y_next))
    win32api.SetCursorPos((x, y))
    if command.action == "scroll":
        if command.scroll_steps == 0:
            raise ValueError("Use a positive or negative scroll_steps value.")
        win32api.mouse_event(
            win32con.MOUSEEVENTF_WHEEL, 0, 0, 120 * command.scroll_steps, 0
        )
        return
    right = command.action == "right_click"
    down = win32con.MOUSEEVENTF_RIGHTDOWN if right else win32con.MOUSEEVENTF_LEFTDOWN
    up = win32con.MOUSEEVENTF_RIGHTUP if right else win32con.MOUSEEVENTF_LEFTUP
    repetitions = 2 if command.action == "double_click" else 1
    for _ in range(repetitions):
        win32api.mouse_event(down, 0, 0, 0, 0)
        try:
            for point in paths:
                if win32gui.GetForegroundWindow() != window:
                    raise ValueError("Hydrogen lost foreground during the drag.")
                win32api.SetCursorPos(point)
                sleep(0.012)
        finally:
            win32api.mouse_event(up, 0, 0, 0, 0)


def _click_titlebar(window: int) -> None:
    flags = win32con.SWP_NOSIZE | win32con.SWP_NOMOVE | win32con.SWP_NOACTIVATE
    # Windows ignores HWND_TOP from a background process. A pass through the
    # topmost band raises the window above the application that has focus.
    win32gui.SetWindowPos(window, win32con.HWND_TOPMOST, 0, 0, 0, 0, flags)
    win32gui.SetWindowPos(window, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
    left, top, right, _ = win32gui.GetWindowRect(window)
    _, client_top = win32gui.ClientToScreen(window, (0, 0))
    if client_top <= top:
        return
    x, y = (left + right) // 2, (top + client_top) // 2
    point = (x, y)
    occupant = win32gui.WindowFromPoint(point)
    if win32gui.GetAncestor(occupant, win32con.GA_ROOT) != window:
        return
    coordinate = (x & 0xFFFF) | ((y & 0xFFFF) << 16)
    _, location = win32gui.SendMessageTimeout(
        window, win32con.WM_NCHITTEST, 0, coordinate, win32con.SMTO_ABORTIFHUNG, 250
    )
    if location != win32con.HTCAPTION:
        return
    pointer = win32api.GetCursorPos()
    try:
        win32api.SetCursorPos(point)
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        for _ in range(10):
            if win32gui.GetForegroundWindow() == window:
                break
            sleep(0.025)
    finally:
        win32api.SetCursorPos(pointer)


def _foreground(window: int) -> None:
    if win32gui.GetForegroundWindow() == window:
        return
    # A click on the verified window title can activate it when Windows denies this request.
    with suppress(win32api.error):
        win32gui.SetForegroundWindow(window)
    if win32gui.GetForegroundWindow() == window:
        return
    try:
        _click_titlebar(window)
    except win32api.error as error:
        raise ValueError(
            "Bring the selected Hydrogen window to the foreground and retry."
        ) from error
    if win32gui.GetForegroundWindow() != window:
        raise ValueError(
            "Bring the selected Hydrogen window to the foreground and retry."
        )


def send_input(executable: str, window: int, command: Command) -> None:
    with _INPUT_LOCK, _dpi_context() as user32:
        width, height = _validate_window(executable, window)
        if isinstance(command, Pointer) and not (
            0 <= command.x < width and 0 <= command.y < height
        ):
            raise ValueError(
                "Pointer coordinates must be inside the Hydrogen window capture."
            )
        _foreground(window)
        if isinstance(command, Pointer):
            _pointer(window, width, height, command)
        elif isinstance(command, Keyboard):
            _send_keys(user32, _shortcut(command.keys))
        else:
            data = command.text.encode("utf-16-le")
            events: list[_Input] = []
            for position in range(0, len(data), 2):
                code = int.from_bytes(data[position : position + 2], "little")
                events.extend(
                    (
                        _event(0, code, KEY_UNICODE),
                        _event(0, code, KEY_UNICODE | KEY_RELEASE),
                    )
                )
            _send_keys(user32, events)
