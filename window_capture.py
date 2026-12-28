"""DPI-safe window discovery and screen capture helpers for Windows."""

import asyncio
import ctypes
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from ctypes import wintypes

import numpy as np
import win32api
import win32con
import win32gui
import win32process
from PIL import Image, ImageGrab


_DPI_AWARENESS_CONTEXT_UNAWARE = -1
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE = -3
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_RAGNAROK_WINDOW_TITLE = "ragnarok : zero global"


@dataclass(frozen=True)
class WindowGeometry:
    hwnd: int
    physical_bounds: tuple
    logical_bounds: tuple

    @property
    def scale_x(self):
        return (self.physical_bounds[2] - self.physical_bounds[0]) / (
            self.logical_bounds[2] - self.logical_bounds[0]
        )

    @property
    def scale_y(self):
        return (self.physical_bounds[3] - self.physical_bounds[1]) / (
            self.logical_bounds[3] - self.logical_bounds[1]
        )


def _user32():
    return ctypes.WinDLL("user32", use_last_error=True)


def _process_dpi_awareness():
    try:
        user32 = _user32()
        get_context = user32.GetThreadDpiAwarenessContext
        get_context.argtypes = []
        get_context.restype = ctypes.c_void_p
        get_awareness = user32.GetAwarenessFromDpiAwarenessContext
        get_awareness.argtypes = [ctypes.c_void_p]
        get_awareness.restype = ctypes.c_int
        return get_awareness(get_context())
    except (AttributeError, OSError):
        return None


def enable_process_dpi_awareness():
    """Set process awareness before Tk or other windowing libraries initialize."""
    try:
        user32 = _user32()
        set_context = user32.SetProcessDpiAwarenessContext
        set_context.argtypes = [ctypes.c_void_p]
        set_context.restype = ctypes.c_bool
        if set_context(ctypes.c_void_p(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)):
            return True
        if _process_dpi_awareness() == 2:
            return True
        if set_context(ctypes.c_void_p(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE)):
            return True
        if _process_dpi_awareness() == 2:
            return True
    except (AttributeError, OSError):
        pass

    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        set_awareness = shcore.SetProcessDpiAwareness
        set_awareness.argtypes = [ctypes.c_int]
        set_awareness.restype = ctypes.c_long
        if set_awareness(2) == 0:
            return True
    except (AttributeError, OSError):
        pass
    return _process_dpi_awareness() == 2


@contextmanager
def _dpi_context(context_value):
    user32 = _user32()
    set_context = getattr(user32, "SetThreadDpiAwarenessContext", None)
    if set_context is None:
        if _process_dpi_awareness() == 2:
            yield
            return
        raise RuntimeError("Windows could not provide per-monitor DPI-aware coordinates")

    set_context.argtypes = [ctypes.c_void_p]
    set_context.restype = ctypes.c_void_p
    previous = set_context(ctypes.c_void_p(context_value))
    if not previous:
        if context_value != _DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2:
            raise ctypes.WinError(ctypes.get_last_error())
        previous = set_context(ctypes.c_void_p(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE))
        if not previous:
            raise ctypes.WinError(ctypes.get_last_error())

    try:
        yield
    finally:
        set_context(previous)


def is_ragnarok_window(title, pid, current_pid):
    normalized_title = " ".join(title.split()).casefold()
    return (
        pid != current_pid
        and normalized_title == _RAGNAROK_WINDOW_TITLE
    )


def _dwm_physical_bounds(hwnd):
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        get_attribute = dwmapi.DwmGetWindowAttribute
        get_attribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        get_attribute.restype = ctypes.c_long
        rect = wintypes.RECT()
        result = get_attribute(
            ctypes.c_void_p(hwnd),
            _DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if result == 0:
            return (rect.left, rect.top, rect.right, rect.bottom)
    except (AttributeError, OSError):
        return None
    return None


def get_window_geometry(hwnd):
    """Read physical frame bounds and matching legacy logical dimensions."""
    physical_bounds = _dwm_physical_bounds(hwnd)
    if physical_bounds is None:
        with _dpi_context(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            physical_bounds = tuple(win32gui.GetWindowRect(hwnd))

    with _dpi_context(_DPI_AWARENESS_CONTEXT_UNAWARE):
        logical_bounds = tuple(win32gui.GetWindowRect(hwnd))

    physical_width = physical_bounds[2] - physical_bounds[0]
    physical_height = physical_bounds[3] - physical_bounds[1]
    logical_width = logical_bounds[2] - logical_bounds[0]
    logical_height = logical_bounds[3] - logical_bounds[1]
    if min(physical_width, physical_height, logical_width, logical_height) <= 0:
        raise ValueError("The selected game window has invalid bounds")

    return WindowGeometry(hwnd, tuple(physical_bounds), logical_bounds)


def get_window_work_area(hwnd):
    """Return the usable desktop bounds for the monitor containing a window."""
    monitor = win32api.MonitorFromWindow(hwnd, 2)
    return tuple(win32api.GetMonitorInfo(monitor)["Work"])


def get_root_window_handle(hwnd):
    """Return the owning top-level HWND for a widget or child window."""
    return win32gui.GetAncestor(hwnd, win32con.GA_ROOT)


def position_window(hwnd, left, top):
    """Move a top-level window to physical screen coordinates without resizing."""
    hwnd = get_root_window_handle(hwnd)
    win32gui.SetWindowPos(
        hwnd,
        None,
        left,
        top,
        0,
        0,
        win32con.SWP_NOSIZE | win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE,
    )


def region_to_physical_bbox(geometry, logical_region):
    """Scale a region defined in the app's prior logical-pixel coordinate space."""
    left, top, right, bottom = logical_region
    window_left, window_top, window_right, window_bottom = geometry.physical_bounds
    bbox = (
        window_left + round(left * geometry.scale_x),
        window_top + round(top * geometry.scale_y),
        window_left + round(right * geometry.scale_x),
        window_top + round(bottom * geometry.scale_y),
    )
    clipped = (
        max(window_left, bbox[0]),
        max(window_top, bbox[1]),
        min(window_right, bbox[2]),
        min(window_bottom, bbox[3]),
    )
    if clipped[2] <= clipped[0] or clipped[3] <= clipped[1]:
        raise ValueError("The capture region is outside the selected game window")
    return clipped


def capture_window_region(geometry, logical_region):
    bbox = region_to_physical_bbox(geometry, logical_region)
    with _dpi_context(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
        return ImageGrab.grab(bbox=bbox, all_screens=True)


def region_to_frame_bbox(geometry, frame_size, logical_region):
    """Map app logical coordinates into a window-capture frame."""
    logical_width = geometry.logical_bounds[2] - geometry.logical_bounds[0]
    logical_height = geometry.logical_bounds[3] - geometry.logical_bounds[1]
    frame_width, frame_height = frame_size
    if min(logical_width, logical_height, frame_width, frame_height) <= 0:
        raise ValueError("The selected game window has invalid capture dimensions")

    left, top, right, bottom = logical_region
    bbox = (
        round(left * frame_width / logical_width),
        round(top * frame_height / logical_height),
        round(right * frame_width / logical_width),
        round(bottom * frame_height / logical_height),
    )
    clipped = (
        max(0, bbox[0]),
        max(0, bbox[1]),
        min(frame_width, bbox[2]),
        min(frame_height, bbox[3]),
    )
    if clipped[2] <= clipped[0] or clipped[3] <= clipped[1]:
        raise ValueError("The capture region is outside the selected game window")
    return clipped


def capture_frame_region(frame, geometry, logical_region):
    bbox = region_to_frame_bbox(geometry, frame.size, logical_region)
    return frame.crop(bbox)


class WindowsGraphicsCapture:
    """Capture an exact HWND through the supported Windows.Graphics.Capture API."""

    def __init__(self, hwnd):
        from winrt.windows.graphics.capture import (
            Direct3D11CaptureFramePool,
            GraphicsCaptureSession,
        )
        from winrt.windows.graphics.capture.interop import create_for_window
        from winrt.windows.graphics.directx import DirectXPixelFormat
        from winrt.windows.graphics.directx.direct3d11.interop import (
            create_direct3d11_device,
        )

        if not GraphicsCaptureSession.is_supported():
            raise RuntimeError("Windows.Graphics.Capture is not supported on this PC")

        self.item = None
        self.device = None
        self.frame_pool = None
        self.session = None
        self.frame_arrived_token = None
        self.frame_arrived = threading.Event()
        self.buffer_count = 2
        self.pixel_format = DirectXPixelFormat.B8_G8_R8_A8_UINT_NORMALIZED
        try:
            self.item = create_for_window(int(hwnd))
            self.device = create_direct3d11_device()
            self.frame_pool = Direct3D11CaptureFramePool.create_free_threaded(
                self.device,
                self.pixel_format,
                self.buffer_count,
                self.item.size,
            )
            self.frame_pool_size = (
                int(self.item.size.width),
                int(self.item.size.height),
            )
            self.session = self.frame_pool.create_capture_session(self.item)
            self.frame_arrived_token = self.frame_pool.add_frame_arrived(
                self._on_frame_arrived
            )
            self.session.start_capture()
        except Exception:
            self.close()
            raise

    def _on_frame_arrived(self, _sender, _args):
        self.frame_arrived.set()

    def capture(self, timeout=2):
        self.frame_arrived.clear()
        deadline = time.monotonic() + timeout
        latest_frame = None
        while latest_frame is None:
            frame = self.frame_pool.try_get_next_frame()
            while frame is not None:
                if latest_frame is not None:
                    latest_frame.close()
                latest_frame = frame
                frame = self.frame_pool.try_get_next_frame()
            if latest_frame is not None:
                content_size = latest_frame.content_size
                content_dimensions = (
                    int(content_size.width),
                    int(content_size.height),
                )
                if content_dimensions != self.frame_pool_size:
                    latest_frame.close()
                    latest_frame = None
                    self.frame_pool.recreate(
                        self.device,
                        self.pixel_format,
                        self.buffer_count,
                        content_size,
                    )
                    self.frame_pool_size = content_dimensions
                    continue
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self.frame_arrived.wait(remaining):
                raise TimeoutError("Windows.Graphics.Capture did not provide a frame")
            self.frame_arrived.clear()

        try:
            return self._frame_to_image(latest_frame)
        finally:
            latest_frame.close()

    @staticmethod
    def _frame_to_image(frame):
        from winrt.windows.graphics.imaging import (
            BitmapBufferAccessMode,
            SoftwareBitmap,
        )

        async def copy_surface():
            return await SoftwareBitmap.create_copy_from_surface_async(frame.surface)

        bitmap = asyncio.run(copy_surface())
        try:
            buffer = bitmap.lock_buffer(BitmapBufferAccessMode.READ)
            try:
                plane = buffer.get_plane_description(0)
                raw = np.frombuffer(buffer.create_reference(), dtype=np.uint8).copy()
            finally:
                buffer.close()

            width = int(frame.content_size.width)
            height = int(frame.content_size.height)
            stride = int(plane.stride)
            start = int(plane.start_index)
            if width <= 0 or height <= 0 or stride < width * 4:
                raise RuntimeError("Windows.Graphics.Capture returned an invalid frame")
            rows = raw[start:start + height * stride].reshape(height, stride)
            bgra = rows[:, :width * 4].reshape(height, width, 4)
            rgb = np.ascontiguousarray(bgra[:, :, :3][:, :, ::-1])
            return Image.fromarray(rgb, "RGB")
        finally:
            bitmap.close()

    def close(self):
        if self.frame_pool is not None and self.frame_arrived_token is not None:
            self.frame_pool.remove_frame_arrived(self.frame_arrived_token)
            self.frame_arrived_token = None
        for resource_name in ("session", "frame_pool", "item"):
            resource = getattr(self, resource_name, None)
            if resource is not None:
                close = getattr(resource, "close", None)
                if close is not None:
                    close()
                setattr(self, resource_name, None)
        self.device = None


def _window_is_cloaked(hwnd):
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        get_attribute = dwmapi.DwmGetWindowAttribute
        get_attribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        get_attribute.restype = ctypes.c_long
        cloaked = ctypes.c_uint()
        result = get_attribute(
            ctypes.c_void_p(hwnd),
            _DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return result == 0 and cloaked.value != 0
    except (AttributeError, OSError):
        return False


def _rectangles_intersect(first, second):
    return (
        first[0] < second[2]
        and second[0] < first[2]
        and first[1] < second[3]
        and second[1] < first[3]
    )


def find_occluding_window(target_hwnd, capture_bboxes):
    """Return a visible window covering a target capture region, if any."""
    z_order = []

    def enum_handler(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd):
            z_order.append(hwnd)

    with _dpi_context(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
        win32gui.EnumWindows(enum_handler, None)

    try:
        target_index = z_order.index(target_hwnd)
    except ValueError:
        return "selected game window is not visible"

    for hwnd in z_order[:target_index]:
        if _window_is_cloaked(hwnd):
            continue
        bounds = _dwm_physical_bounds(hwnd)
        if bounds is None:
            bounds = tuple(win32gui.GetWindowRect(hwnd))
        if any(_rectangles_intersect(bounds, bbox) for bbox in capture_bboxes):
            title = win32gui.GetWindowText(hwnd).strip()
            return title or f"window 0x{hwnd:X}"
    return None


def _process_image_path(pid):
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    query_path = kernel32.QueryFullProcessImageNameW
    query_path.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    query_path.restype = ctypes.c_bool
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = ctypes.c_bool

    handle = open_process(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        path_buffer = ctypes.create_unicode_buffer(32768)
        path_length = wintypes.DWORD(len(path_buffer))
        if not query_path(handle, 0, path_buffer, ctypes.byref(path_length)):
            raise ctypes.WinError(ctypes.get_last_error())
        return path_buffer.value
    finally:
        close_handle(handle)


def _monitor_dpi(monitor):
    try:
        shcore = ctypes.WinDLL("Shcore", use_last_error=True)
        get_dpi = shcore.GetDpiForMonitor
    except (AttributeError, OSError):
        return None

    get_dpi.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.POINTER(wintypes.UINT),
        ctypes.POINTER(wintypes.UINT),
    ]
    get_dpi.restype = ctypes.c_long
    dpi_x = wintypes.UINT()
    dpi_y = wintypes.UINT()
    result = get_dpi(
        ctypes.c_void_p(int(monitor)),
        0,
        ctypes.byref(dpi_x),
        ctypes.byref(dpi_y),
    )
    return dpi_x.value if result == 0 else None


def list_ragnarok_windows(current_pid=None):
    """Return every visible Ragnarok client, excluding this timer process."""
    if current_pid is None:
        current_pid = os.getpid()

    windows = []

    def enum_handler(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return
        title = win32gui.GetWindowText(hwnd)
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if not is_ragnarok_window(title, pid, current_pid):
            return

        geometry = get_window_geometry(hwnd)
        monitor = win32api.MonitorFromWindow(hwnd, 2)
        monitor_info = win32api.GetMonitorInfo(monitor)

        try:
            process_path = _process_image_path(pid)
            path_error = None
        except OSError as exc:
            process_path = None
            path_error = str(exc)

        windows.append({
            "hwnd": hwnd,
            "pid": pid,
            "title": title,
            "process_path": process_path,
            "path_error": path_error,
            "geometry": geometry,
            "monitor_device": monitor_info.get("Device", "Unknown display"),
            "monitor_bounds": tuple(monitor_info["Monitor"]),
            "monitor_dpi": _monitor_dpi(monitor),
        })

    with _dpi_context(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
        win32gui.EnumWindows(enum_handler, None)
    return sorted(
        windows,
        key=lambda window: (
            window["geometry"].physical_bounds[0],
            window["pid"],
            window["hwnd"],
        ),
    )


def is_valid_game_window(hwnd, expected_pid, current_pid=None):
    if current_pid is None:
        current_pid = os.getpid()
    if (
        not win32gui.IsWindow(hwnd)
        or not win32gui.IsWindowVisible(hwnd)
        or win32gui.IsIconic(hwnd)
    ):
        return False
    title = win32gui.GetWindowText(hwnd)
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    return pid == expected_pid and is_ragnarok_window(title, pid, current_pid)


def format_window_identity(window):
    geometry = window["geometry"]
    left, top, right, bottom = geometry.physical_bounds
    process_path = window["process_path"] or "process path unavailable"
    return (
        f'{window["title"]} | {process_path} | PID {window["pid"]} | '
        f'HWND 0x{window["hwnd"]:X} | {right - left}x{bottom - top} '
        f'at ({left}, {top}) on {window.get("monitor_device", "unknown display")}'
    )


def format_window_details(window):
    geometry = window["geometry"]
    process_path = window["process_path"]
    if not process_path:
        process_path = "unavailable"
        if window.get("path_error"):
            process_path += f' ({window["path_error"]})'
    monitor_bounds = window.get("monitor_bounds")
    if monitor_bounds and len(monitor_bounds) == 4:
        monitor_width = monitor_bounds[2] - monitor_bounds[0]
        monitor_height = monitor_bounds[3] - monitor_bounds[1]
        monitor_resolution = f"{monitor_width}x{monitor_height}"
    else:
        monitor_resolution = "unknown"
    return (
        f'Title: {window["title"]}\n'
        f'Process: {process_path}\n'
        f'PID: {window["pid"]}\n'
        f'HWND: 0x{window["hwnd"]:X}\n'
        f'Display: {window.get("monitor_device", "unknown")}\n'
        f'Display resolution: {monitor_resolution}\n'
        f'Display DPI: {window.get("monitor_dpi") or "unknown"}\n'
        f'Physical screen bounds: {geometry.physical_bounds[0]}, '
        f'{geometry.physical_bounds[1]}, {geometry.physical_bounds[2]}, '
        f'{geometry.physical_bounds[3]}'
    )
