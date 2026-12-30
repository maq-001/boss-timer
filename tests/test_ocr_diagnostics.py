import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from ocr_diagnostics import OcrDiagnostics


class OcrDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.directory = Path(self.temporary_directory.name)
        self.diagnostics = OcrDiagnostics(self.directory)
        self.crop = Image.new("RGB", (18, 9), color=(200, 150, 40))
        self.ocr_input = np.zeros((36, 72), dtype=np.uint8)
        self.metadata = {
            "target_pid": 1234,
            "target_hwnd": "0xABCDEF",
            "roi_name": "announcement",
            "client_relative_bounds": [96, 31, 1828, 504],
        }

    def test_saves_crop_and_metadata_before_ocr_and_finalizes_result(self):
        def fake_ocr(image, *, config):
            sidecars = list(self.directory.glob("ocr_*.json"))
            images = list(self.directory.glob("ocr_*.png"))
            self.assertEqual(len(sidecars), 1)
            self.assertEqual(len(images), 1)
            pending = json.loads(sidecars[0].read_text(encoding="utf-8"))
            self.assertEqual(pending["decision"], "pending")
            self.assertEqual(pending["roi_name"], "announcement")
            self.assertEqual(config, "--psm 6 --oem 3")
            self.assertEqual(image.shape, (36, 72))
            self.assertEqual(len(list(self.directory.glob("ocr_*.png"))), 1)
            return "Raw OCR sample"

        raw_result, sidecar_path = self.diagnostics.run(
            self.crop,
            self.ocr_input,
            fake_ocr,
            config="--psm 6 --oem 3",
            scale=4,
            metadata=self.metadata,
        )
        self.diagnostics.set_decision(
            sidecar_path,
            accepted=True,
            recognized={"boss": "Orc Lord", "map_type": "normal"},
            decision_reason="known boss and explicit map mode matched",
        )

        record = json.loads(sidecar_path.read_text(encoding="utf-8"))
        self.assertEqual(raw_result, "Raw OCR sample")
        self.assertEqual(record["raw_ocr_result"], "Raw OCR sample")
        self.assertEqual(record["target_pid"], 1234)
        self.assertEqual(record["target_hwnd"], "0xABCDEF")
        self.assertEqual(record["client_relative_bounds"], [96, 31, 1828, 504])
        self.assertEqual(
            record["coordinate_space"],
            "client-relative logical pixels",
        )
        self.assertEqual(record["source_crop_size"], [18, 9])
        self.assertEqual(record["ocr_input_size"], [72, 36])
        self.assertEqual(record["ocr_scale"], 4)
        self.assertEqual(record["ocr_engine"], "Tesseract via pytesseract")
        self.assertTrue(record["accepted"])
        self.assertEqual(
            record["recognized"],
            {"boss": "Orc Lord", "map_type": "normal"},
        )

    def test_retention_prunes_old_and_excess_captures(self):
        diagnostics = OcrDiagnostics(
            self.directory,
            max_images=3,
            max_age_days=7,
        )

        def fake_ocr(_image, *, config):
            return config

        paths = []
        for index in range(5):
            _, sidecar_path = diagnostics.run(
                self.crop,
                self.ocr_input,
                fake_ocr,
                config=f"attempt-{index}",
                scale=4,
                metadata=self.metadata,
            )
            paths.append(sidecar_path)

        kept = list(self.directory.glob("ocr_*.json"))
        self.assertEqual(len(kept), 3)
        self.assertFalse(paths[0].exists())
        self.assertFalse(paths[1].exists())
        self.assertTrue(paths[2].exists())
        for sidecar in kept:
            self.assertTrue(sidecar.with_suffix(".png").exists())

        oldest = kept[0]
        old_time = oldest.stat().st_mtime - 8 * 24 * 60 * 60
        os.utime(oldest, (old_time, old_time))
        diagnostics.prune()
        self.assertFalse(oldest.exists())
        self.assertFalse(oldest.with_suffix(".png").exists())

    def test_sidecar_replace_retries_transient_permission_error(self):
        destination = self.directory / "record.json"
        original_replace = os.replace
        attempts = 0

        def fail_once_then_replace(source, target):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise PermissionError("transient file access contention")
            return original_replace(source, target)

        with patch("ocr_diagnostics.os.replace", side_effect=fail_once_then_replace):
            OcrDiagnostics._write_record(destination, {"decision": "accepted"})

        self.assertEqual(attempts, 2)
        self.assertEqual(
            json.loads(destination.read_text(encoding="utf-8")),
            {"decision": "accepted"},
        )
        self.assertFalse(destination.with_suffix(".json.tmp").exists())


if __name__ == "__main__":
    unittest.main()
