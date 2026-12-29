
from __future__ import annotations

import ctypes
import math
import random
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes
from typing import Callable, Literal

import cv2
import numpy as np


def _setPerMonitorDpiAwareness() -> None:
    if not hasattr(ctypes, "windll"):
        raise RuntimeError("Chrome frame streaming requires Windows")
    shcore = ctypes.windll.shcore
    shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
    shcore.SetProcessDpiAwareness.restype = ctypes.c_long
    result = shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    if result not in (0, -2147024891):  # E_ACCESSDENIED means already set.
        raise OSError(result, "Could not enable physical screen coordinates")
    awareness = ctypes.c_int()
    shcore.GetProcessDpiAwareness.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_int)]
    shcore.GetProcessDpiAwareness.restype = ctypes.c_long
    if (shcore.GetProcessDpiAwareness(None, ctypes.byref(awareness)) == 0
            and awareness.value != 2):
        raise RuntimeError("Chrome frame streaming needs per-monitor DPI awareness")


def _rootWindowAt(x: int, y: int) -> int:
    user32 = ctypes.windll.user32
    window_from_point = user32.WindowFromPoint
    window_from_point.argtypes = [wintypes.POINT]
    window_from_point.restype = wintypes.HWND
    get_ancestor = user32.GetAncestor
    get_ancestor.argtypes = [wintypes.HWND, wintypes.UINT]
    get_ancestor.restype = wintypes.HWND
    hit = window_from_point(wintypes.POINT(x, y))
    return get_ancestor(hit, 2) if hit else 0  # GA_ROOT


class WindowOccludedError(RuntimeError):
    """Signal that the Chrome client cannot be captured or clicked safely because required geometry or window exposure checks failed."""


class FrameStreamError(RuntimeError):
    """Report a closed stream or failed recovery after fresh Chrome frames stop arriving, allowing capture callers to distinguish acquisition failure."""


class ChromeScreenCapture:

    _STREAM_MAX_AGE_S = 1.5
    _STREAM_WAIT_S = 2.0

    def __init__(
        self,
        title_substr: str = "chess",
        window_id: int | None = None,
        capture_mode: Literal["stream", "screenshot"] = "stream",
        on_frame: Callable[[np.ndarray, float], None] | None = None,
    ) -> None:
        if capture_mode not in ("stream", "screenshot"):
            raise ValueError("capture_mode must be 'stream' or 'screenshot'")
        # MSS used to set this implicitly. WGC delivers physical pixels.
        _setPerMonitorDpiAwareness()
        self._title_substr = title_substr
        self._fixed_window = window_id is not None
        self._hwnd = window_id if window_id is not None else self._find(title_substr)
        self._capture_mode = capture_mode
        self._on_frame = on_frame
        self._frame_sequence = 0
        if capture_mode == "screenshot":
            import mss

            self._sct = mss.mss()
            return
        self._frame_ready = threading.Condition()
        self._latest_frame: np.ndarray | None = None
        self._latest_at = 0.0
        self._after_click_at = 0.0
        self._stream_error: Exception | None = None
        self._closed = False
        self._stream_restart_lock = threading.Lock()
        self._startStream()

    def _startStream(self) -> None:

        from windows_capture import WindowsCapture

        self._capture = WindowsCapture(
            window_hwnd=self._hwnd,
            cursor_capture=False,
            draw_border=False,
            minimum_update_interval=33,
        )

        def onFrameArrived(frame, control):
            try:
                self._publishFrame(frame.frame_buffer, time.monotonic())
            except Exception as exc:
                with self._frame_ready:
                    self._stream_error = exc
                    self._frame_ready.notify_all()
                control.stop()

        def onClosed():
            with self._frame_ready:
                if not self._closed and self._stream_error is None:
                    self._stream_error = OSError(1400, "Chrome frame stream closed")
                self._frame_ready.notify_all()

        # windows-capture dispatches these events using each callback's name.
        # Keep the external event names while our functions use camelCase.
        onFrameArrived.__name__ = "on_frame_arrived"
        onClosed.__name__ = "on_closed"
        self._capture.event(onFrameArrived)
        self._capture.event(onClosed)
        self._capture_control = self._capture.start_free_threaded()

    def _restartStream(self) -> None:
        with self._stream_restart_lock:
            with self._frame_ready:
                if self._closed:
                    raise FrameStreamError("Chrome frame stream is closed")
                old_control = self._capture_control
            try:
                old_control.stop()
                old_control.wait()
            except Exception as exc:
                raise FrameStreamError("Could not stop the stale Chrome frame stream") from exc
            with self._frame_ready:
                if self._closed:
                    raise FrameStreamError("Chrome frame stream is closed")
                self._latest_frame = None
                self._latest_at = 0.0
                self._stream_error = None
                self._capture_control = None
            try:
                self._startStream()
            except Exception as exc:
                raise FrameStreamError("Could not restart the Chrome frame stream") from exc

    @staticmethod
    def _matchingWindows(title_substr: str) -> list[tuple[int, int]]:
        matches: list[tuple[int, int]] = []  # (area, hwnd)

        @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd: int, _lp: int) -> bool:
            if ctypes.windll.user32.IsWindowVisible(hwnd):
                n = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
                if n:
                    buf = ctypes.create_unicode_buffer(n + 1)
                    ctypes.windll.user32.GetWindowTextW(hwnd, buf, n + 1)
                    if title_substr.lower() in buf.value.lower():
                        rect = wintypes.RECT()
                        if ctypes.windll.user32.GetClientRect(hwnd, ctypes.byref(rect)):
                            area = (rect.right - rect.left) * (rect.bottom - rect.top)
                            if area > 0:
                                matches.append((area, hwnd))
            return True

        ctypes.windll.user32.EnumWindows(cb, 0)
        matches.sort(reverse=True)
        return matches

    @classmethod
    def matchingHandles(cls, title_substr: str) -> set[int]:
        return {hwnd for _area, hwnd in cls._matchingWindows(title_substr)}

    @classmethod
    def waitForNewWindow(
        cls, title_substr: str, existing_handles: set[int], timeout: float = 20.0,
    ) -> int:
        """Wait for a matching window outside the supplied handle set with a client area of at least 400 by 300 pixels. Timeout raises FileNotFoundError."""
        deadline = time.monotonic() + timeout
        while True:
            for area, hwnd in cls._matchingWindows(title_substr):
                if hwnd not in existing_handles and area >= 400 * 300:
                    return hwnd
            if time.monotonic() >= deadline:
                raise FileNotFoundError(
                    f"No new Chrome window titled like '{title_substr}' appeared"
                )
            time.sleep(0.2)

    @classmethod
    def _find(cls, title_substr: str) -> int:
        matches = cls._matchingWindows(title_substr)
        if not matches:
            raise FileNotFoundError(f"No visible window titled like '{title_substr}'")
        return matches[0][1]

    def _clientRectUnchecked(self) -> tuple[int, int, int, int]:
        """Return the client origin in physical screen coordinates followed by width and height. Failed Windows geometry calls raise OSError."""
        user32 = ctypes.windll.user32
        user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetClientRect.restype = wintypes.BOOL
        user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        user32.ClientToScreen.restype = wintypes.BOOL
        rect = wintypes.RECT()
        if not user32.GetClientRect(self._hwnd, ctypes.byref(rect)):
            raise OSError(ctypes.windll.kernel32.GetLastError(), "Could not read Chrome client rectangle")
        pt = wintypes.POINT(0, 0)
        if not user32.ClientToScreen(self._hwnd, ctypes.byref(pt)):
            raise OSError(ctypes.windll.kernel32.GetLastError(), "Could not locate Chrome client area")
        return pt.x, pt.y, rect.right, rect.bottom

    def _windowFrameBoundsUnchecked(self) -> tuple[int, int, int, int]:
        rect = wintypes.RECT()
        dwm = ctypes.windll.dwmapi.DwmGetWindowAttribute
        dwm.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwm.restype = ctypes.c_long
        if dwm(self._hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)) == 0:
            if rect.right > rect.left and rect.bottom > rect.top:
                return rect.left, rect.top, rect.right, rect.bottom
        user32 = ctypes.windll.user32.GetWindowRect
        user32.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.restype = wintypes.BOOL
        if not user32(self._hwnd, ctypes.byref(rect)):
            raise OSError(ctypes.windll.kernel32.GetLastError(), "Could not locate Chrome frame")
        return rect.left, rect.top, rect.right, rect.bottom

    def _clientImage(self, bgra: np.ndarray) -> np.ndarray | None:
        """Convert window BGRA capture into contiguous BGR client pixels at physical client dimensions. Reject transient frame and geometry mismatches during window resizing."""
        left, top, width, height = self._clientRectUnchecked()
        if width < 400 or height < 300:
            return None
        x0, y0, x1, y1 = self._windowFrameBoundsUnchecked()
        frame_height, frame_width = bgra.shape[:2]
        if x1 <= x0 or y1 <= y0 or bgra.ndim != 3 or bgra.shape[2] != 4:
            return None
        scale_x = frame_width / (x1 - x0)
        scale_y = frame_height / (y1 - y0)
        cx0 = round((left - x0) * scale_x)
        cy0 = round((top - y0) * scale_y)
        cx1 = round((left + width - x0) * scale_x)
        cy1 = round((top + height - y0) * scale_y)
        if not (0 <= cx0 < cx1 <= frame_width and 0 <= cy0 < cy1 <= frame_height):
            return None  # A resize can briefly pair old frames with new geometry.
        bgr = np.ascontiguousarray(bgra[cy0:cy1, cx0:cx1, :3])
        if bgr.shape[:2] != (height, width):
            bgr = cv2.resize(bgr, (width, height), interpolation=cv2.INTER_AREA)
        return bgr

    def _publishFrame(self, bgra: np.ndarray, arrived_at: float) -> None:
        """Publish accepted client pixels with arrival time and an incremented sequence under the condition lock. Invoke the optional callback after releasing the lock."""
        client = self._clientImage(bgra)
        if client is None:
            return
        with self._frame_ready:
            if self._closed:
                return
            self._latest_frame = client
            self._latest_at = arrived_at
            self._frame_sequence += 1
            self._frame_ready.notify_all()
        if self._on_frame is not None:
            self._on_frame(client, arrived_at)

    def clientRect(self) -> tuple[int, int, int, int]:
        with self._temporarilyOnTop():
            return self._clientRectUnchecked()

    @contextmanager
    def _temporarilyOnTop(self):
        """Raise Chrome temporarily and leave a minimised window restored. After capture or input, return the window to the previous topmost status."""
        SW_RESTORE = 0x09
        HWND_TOPMOST = -1
        HWND_NOTOPMOST = -2
        SWP_NOSIZE = 0x0001
        SWP_NOMOVE = 0x0002
        SWP_SHOWWINDOW = 0x0040
        flags = SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
        user32 = ctypes.windll.user32
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        hwnd = self._hwnd
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
            time.sleep(0.15)
        was_topmost = bool(user32.GetWindowLongW(hwnd, -20) & 0x00000008)
        if not user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags):
            raise OSError(
                ctypes.windll.kernel32.GetLastError(),
                "Could not bring the Chess.com window above other windows",
            )
        try:
            time.sleep(0.02)  # compositor needs a moment to reorder windows.
            yield
        finally:
            if not was_topmost:
                user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags)

    def _assertClientExposed(self, left: int, top: int, w: int, h: int) -> None:
        for fx in (0.25, 0.4, 0.55):
            for fy in (0.3, 0.5, 0.7, 0.85):
                x, y = left + round(w * fx), top + round(h * fy)
                root = _rootWindowAt(x, y)
                if root != self._hwnd:
                    raise WindowOccludedError(
                        f"Chess.com is covered by another window at ({x},{y}): {root}; "
                        f"expected {self._hwnd}"
                    )

    def _grabScreenshot(self) -> np.ndarray:
        for attempt in range(2):
            with self._temporarilyOnTop():
                left, top, w, h = self._clientRectUnchecked()
                if w >= 400 and h >= 300:
                    self._assertClientExposed(left, top, w, h)
                    shot = self._sct.grab({"left": left, "top": top, "width": w, "height": h})
                    return cv2.cvtColor(np.asarray(shot), cv2.COLOR_BGRA2BGR)
                if self._fixed_window:
                    raise RuntimeError("The launched Chess.com window is not ready for capture")
            if attempt == 0:
                self._hwnd = self._find(self._title_substr)
        raise RuntimeError("No Chess.com window is ready for capture")

    def grab(self, *, max_age_s: float | None = None) -> np.ndarray:
        image, _sequence = self.grabWithSequence(max_age_s=max_age_s)
        return image

    def grabWithSequence(self, *, max_age_s: float | None = None) -> tuple[np.ndarray, int]:
        """Return client BGR pixels with the matching sequence. Cached stream reads retain that sequence; stale or finished acquisition receives one restart attempt before FrameStreamError."""
        if self._capture_mode == "screenshot":
            image = self._grabScreenshot()
            self._frame_sequence += 1
            return image, self._frame_sequence
        age_limit = self._STREAM_MAX_AGE_S if max_age_s is None else max_age_s
        if not math.isfinite(age_limit) or age_limit <= 0:
            raise ValueError("max_age_s must be a positive finite number")
        deadline = time.monotonic() + self._STREAM_WAIT_S
        restarted = False
        while True:
            _left, _top, width, height = self._clientRectUnchecked()
            if width < 400 or height < 300:
                raise WindowOccludedError("The Chrome window is not ready for capture")
            with self._frame_ready:
                if isinstance(self._stream_error, OSError):
                    raise self._stream_error
                if self._stream_error is not None:
                    raise RuntimeError("Chrome frame stream failed") from self._stream_error
                if self._closed:
                    raise FrameStreamError("Chrome frame stream is closed")
                now = time.monotonic()
                finished = (self._capture_control is not None
                            and self._capture_control.is_finished())
                if (self._latest_frame is not None
                        and self._latest_at >= self._after_click_at
                        and now - self._latest_at <= age_limit
                        and not finished):
                    if self._latest_frame.shape[:2] == (height, width):
                        return self._latest_frame.copy(), self._frame_sequence
                stale = self._latest_frame is not None and now - self._latest_at > age_limit
                remaining = deadline - now
                if not finished and not stale and remaining > 0:
                    self._frame_ready.wait(min(.1, remaining))
                    continue
            if restarted:
                raise FrameStreamError("No fresh Chrome frame arrived after restarting the stream")
            self._restartStream()
            restarted = True
            deadline = time.monotonic() + self._STREAM_WAIT_S

    def close(self) -> None:
        if self._capture_mode == "screenshot":
            self._sct.close()
            return
        with self._stream_restart_lock:
            with self._frame_ready:
                if self._closed:
                    return
                self._closed = True
                self._frame_ready.notify_all()
                control = self._capture_control
            if control is not None:
                control.stop()
                control.wait()

    @staticmethod
    def _moveCursorSmoothly(x: int, y: int) -> None:
        user32 = ctypes.windll.user32
        start = wintypes.POINT()
        if not user32.GetCursorPos(ctypes.byref(start)):
            raise OSError("Could not read cursor position")
        distance = math.hypot(x - start.x, y - start.y)
        steps = max(2, min(18, math.ceil(distance / 55)))
        duration = min(0.14, max(0.06, distance / 5500.0))
        for step in range(1, steps + 1):
            fraction = step / steps
            eased = fraction * fraction * (3 - 2 * fraction)
            sx = round(start.x + (x - start.x) * eased)
            sy = round(start.y + (y - start.y) * eased)
            if not user32.SetCursorPos(sx, sy):
                raise OSError(f"Could not position cursor at ({sx},{sy})")
            if step < steps:
                time.sleep(duration / steps)

    def click(self, x: int, y: int) -> None:
        """Accept client coordinates, reject obstructed destinations and deliver mouse events. Mark stream freshness before mouse down so rapid click updates remain available to subsequent readers."""
        with self._temporarilyOnTop():
            left, top, w, h = self._clientRectUnchecked()
            if not (0 <= x < w and 0 <= y < h):
                raise ValueError(f"Click ({x},{y}) is outside Chrome client {w}x{h}")
            ux, uy = left + x, top + y
            self._moveCursorSmoothly(ux, uy)
            time.sleep(0.06 + random.uniform(0, 0.05))
            if _rootWindowAt(ux, uy) != self._hwnd:
                raise WindowOccludedError("Chess.com click was blocked by another window")
            if self._capture_mode == "stream":
                # WGC may publish the click's only update before mouse-up.
                with self._frame_ready:
                    self._after_click_at = time.monotonic()
            ctypes.windll.user32.mouse_event(0x0002, 0, 0, 0, 0)
            try:
                time.sleep(0.05 + random.uniform(0, 0.04))
            finally:
                ctypes.windll.user32.mouse_event(0x0004, 0, 0, 0, 0)
