from contextlib import nullcontext
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import Mock, patch

from window_capture import (
    WindowsGraphicsCapture,
    WindowGeometry,
    capture_frame_region,
    capture_window_region,
    find_occluding_window,
    format_window_details,
    format_window_identity,
    get_window_work_area,
    list_ragnarok_windows,
    region_to_physical_bbox,
    region_to_frame_bbox,
)


class WindowCaptureTests(unittest.TestCase):
    def setUp(self):
        self.geometry = WindowGeometry(
            hwnd=266312,
            physical_bounds=(914, 653, 2838, 1913),
            logical_bounds=(452, 327, 1425, 963),
        )

    def test_logical_capture_region_scales_to_physical_dwm_bounds(self):
        self.assertEqual(
            region_to_physical_bbox(self.geometry, (10, 50, 250, 110)),
            (934, 752, 1408, 871),
        )

    def test_window_work_area_uses_the_owner_monitor_bounds(self):
        with patch("window_capture.win32api.MonitorFromWindow", return_value=42) as monitor, \
                patch(
                    "window_capture.win32api.GetMonitorInfo",
                    return_value={"Work": (100, 50, 1900, 1040)},
                ) as info:
            self.assertEqual(get_window_work_area(266312), (100, 50, 1900, 1040))

        monitor.assert_called_once_with(266312, 2)
        info.assert_called_once_with(42)

    def test_capture_uses_physical_bbox_across_all_monitors(self):
        with patch("window_capture.ImageGrab.grab", return_value="image") as grab:
            result = capture_window_region(self.geometry, (10, 50, 250, 110))

        self.assertEqual(result, "image")
        grab.assert_called_once_with(
            bbox=(934, 752, 1408, 871),
            all_screens=True,
        )

    def test_capture_region_is_clipped_to_selected_window(self):
        self.assertEqual(
            region_to_physical_bbox(self.geometry, (-10, -10, 2000, 2000)),
            self.geometry.physical_bounds,
        )

    def test_logical_region_maps_to_actual_graphics_capture_size(self):
        self.assertEqual(
            region_to_frame_bbox(self.geometry, (1924, 1260), (10, 50, 250, 110)),
            (20, 99, 494, 218),
        )

    def test_logical_region_scales_for_a_smaller_secondary_monitor_client(self):
        secondary_geometry = WindowGeometry(
            hwnd=811,
            physical_bounds=(4096, 247, 5124, 1075),
            logical_bounds=(3277, 198, 4117, 869),
        )

        self.assertEqual(
            region_to_frame_bbox(
                secondary_geometry,
                (1028, 828),
                (10, 50, 250, 110),
            ),
            (12, 62, 306, 136),
        )

    def test_high_dpi_secondary_display_regions_map_to_physical_frame_pixels(self):
        secondary_geometry = WindowGeometry(
            hwnd=812,
            physical_bounds=(120, 150, 1148, 978),
            logical_bounds=(60, 75, 574, 489),
        )

        self.assertEqual(
            region_to_frame_bbox(
                secondary_geometry,
                (1028, 828),
                (22, 26, 120, 42),
            ),
            (44, 52, 240, 84),
        )
        self.assertEqual(
            region_to_physical_bbox(secondary_geometry, (22, 26, 120, 42)),
            (164, 202, 360, 234),
        )

    def test_graphics_capture_recreates_frame_pool_after_size_change(self):
        old_frame = Mock(
            content_size=SimpleNamespace(width=1280, height=1024),
        )
        resized_frame = Mock(
            content_size=SimpleNamespace(width=1280, height=1024),
        )
        frame_pool = Mock()
        frame_pool.try_get_next_frame.side_effect = [
            old_frame,
            None,
            resized_frame,
            None,
        ]
        capture = WindowsGraphicsCapture.__new__(WindowsGraphicsCapture)
        capture.frame_pool = frame_pool
        capture.frame_pool_size = (1028, 828)
        capture.frame_arrived = threading.Event()
        capture.device = "device"
        capture.pixel_format = "format"
        capture.buffer_count = 2

        with patch.object(
            WindowsGraphicsCapture,
            "_frame_to_image",
            return_value="captured-frame",
        ):
            result = capture.capture(timeout=1)

        self.assertEqual(result, "captured-frame")
        frame_pool.recreate.assert_called_once_with(
            "device",
            "format",
            2,
            old_frame.content_size,
        )
        self.assertEqual(capture.frame_pool_size, (1280, 1024))
        old_frame.close.assert_called_once()
        resized_frame.close.assert_called_once()

    def test_capture_frame_region_crops_the_selected_game_frame(self):
        from PIL import Image

        frame = Image.new("RGB", (1924, 1260), "black")
        frame.putpixel((20, 99), (255, 0, 0))

        image = capture_frame_region(frame, self.geometry, (10, 50, 250, 110))

        self.assertEqual(image.size, (474, 119))
        self.assertEqual(image.getpixel((0, 0)), (255, 0, 0))

    def test_out_of_window_region_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "outside the selected game window"):
            region_to_physical_bbox(self.geometry, (-500, -500, -200, -200))

    def test_occlusion_guard_identifies_window_above_capture_region(self):
        windows = [20, 10, 30]

        def enum_windows(callback, context):
            for hwnd in windows:
                callback(hwnd, context)

        def bounds(hwnd):
            return {
                20: (900, 700, 1500, 900),
                10: self.geometry.physical_bounds,
                30: (900, 700, 1500, 900),
            }[hwnd]

        with (
            patch("window_capture._dpi_context", side_effect=lambda _: nullcontext()),
            patch("window_capture.win32gui.EnumWindows", side_effect=enum_windows),
            patch("window_capture.win32gui.IsWindowVisible", return_value=True),
            patch("window_capture.win32gui.IsIconic", return_value=False),
            patch("window_capture._window_is_cloaked", return_value=False),
            patch("window_capture._dwm_physical_bounds", side_effect=bounds),
            patch("window_capture.win32gui.GetWindowText", return_value="Browser"),
        ):
            occluder = find_occluding_window(10, ((934, 752, 1408, 871),))

        self.assertEqual(occluder, "Browser")

    def test_occlusion_guard_ignores_windows_below_target(self):
        def enum_windows(callback, context):
            callback(10, context)
            callback(20, context)

        with (
            patch("window_capture._dpi_context", side_effect=lambda _: nullcontext()),
            patch("window_capture.win32gui.EnumWindows", side_effect=enum_windows),
            patch("window_capture.win32gui.IsWindowVisible", return_value=True),
            patch("window_capture.win32gui.IsIconic", return_value=False),
        ):
            occluder = find_occluding_window(10, ((934, 752, 1408, 871),))

        self.assertIsNone(occluder)

    def test_enumeration_excludes_timer_and_keeps_duplicate_game_clients(self):
        windows = {
            1: ("Ragnarok : Zero Global", 100, "/games/RO/Ragexe.exe", (0, 0, 1920, 1080)),
            2: ("Ragnarok : Zero Global", 101, "/games/RO Copy/Ragexe.exe", (2000, 0, 3920, 1080)),
            3: ("Ragnarok : Zero Global", 102, "/games/RO Copy 2/Ragexe.exe", (4000, 0, 5920, 1080)),
            4: ("Boss Respawn Timer - Ragnarok Global Zero", 103, None, (0, 0, 1000, 700)),
            5: ("Ragnarok : Zero Global", 999, "/games/RO/Ragexe.exe", (0, 0, 1920, 1080)),
            6: ("Ragnarok : Zero Global", 104, "/games/RO Secondary/Ragexe.exe", (6000, 100, 6480, 380)),
        }

        def enum_windows(callback, context):
            for hwnd in windows:
                callback(hwnd, context)

        def geometry_for(hwnd):
            bounds = windows[hwnd][3]
            return WindowGeometry(hwnd, bounds, bounds)

        def monitor_info(monitor):
            return {
                "Device": "\\\\.\\DISPLAY2" if monitor == 1002 else "\\\\.\\DISPLAY1",
                "Monitor": (0, 0, 2560, 1440) if monitor == 1002 else (2560, 0, 5120, 1440),
            }

        with (
            patch("window_capture.win32gui.EnumWindows", side_effect=enum_windows),
            patch("window_capture.win32gui.IsWindowVisible", return_value=True),
            patch("window_capture.win32gui.IsIconic", return_value=False),
            patch("window_capture.win32gui.GetWindowText", side_effect=lambda hwnd: windows[hwnd][0]),
            patch(
                "window_capture.win32process.GetWindowThreadProcessId",
                side_effect=lambda hwnd: (1, windows[hwnd][1]),
            ),
            patch("window_capture.get_window_geometry", side_effect=geometry_for),
            patch("window_capture.win32api.MonitorFromWindow", side_effect=lambda hwnd, _: hwnd + 1000),
            patch("window_capture.win32api.GetMonitorInfo", side_effect=monitor_info),
            patch("window_capture._monitor_dpi", return_value=144),
            patch(
                "window_capture._process_image_path",
                side_effect=lambda pid: next(
                    window[2] for window in windows.values() if window[1] == pid
                ),
            ),
        ):
            clients = list_ragnarok_windows(current_pid=999)

        self.assertEqual([window["hwnd"] for window in clients], [1, 2, 3, 6])
        labels = [format_window_identity(window) for window in clients]
        self.assertEqual(len(set(labels)), 4)
        self.assertIn("PID 100", labels[0])
        self.assertIn("HWND 0x1", labels[0])
        self.assertIn("/games/RO Copy/Ragexe.exe", labels[1])
        self.assertIn("DISPLAY1", labels[0])
        self.assertIn("DISPLAY2", labels[1])
        self.assertEqual(clients[-1]["monitor_device"], "\\\\.\\DISPLAY1")
        self.assertEqual(clients[0]["monitor_bounds"], (2560, 0, 5120, 1440))
        self.assertEqual(clients[0]["monitor_dpi"], 144)
        details = format_window_details(clients[0])
        self.assertIn("Display resolution: 2560x1440", details)
        self.assertIn("Display DPI: 144", details)


if __name__ == "__main__":
    unittest.main()
