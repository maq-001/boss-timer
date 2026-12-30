import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path


class OcrDiagnostics:
    def __init__(self, directory, max_images=300, max_age_days=7):
        if max_images < 1:
            raise ValueError("max_images must be positive")
        if max_age_days < 1:
            raise ValueError("max_age_days must be positive")
        self.directory = Path(directory)
        self.max_images = max_images
        self.max_age = timedelta(days=max_age_days)
        self._lock = threading.Lock()

    def run(self, source_crop, ocr_input, ocr_callable, *, config, scale, metadata):
        self.directory.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().astimezone()
        stamp = timestamp.strftime("%Y%m%dT%H%M%S_%f%z")
        capture_id = f"ocr_{stamp}_{uuid.uuid4().hex[:8]}"
        image_path = self.directory / f"{capture_id}.png"
        sidecar_path = self.directory / f"{capture_id}.json"
        source_size = self._image_size(source_crop)
        input_size = self._image_size(ocr_input)
        record = {
            "timestamp": timestamp.isoformat(timespec="microseconds"),
            "target_pid": metadata["target_pid"],
            "target_hwnd": metadata["target_hwnd"],
            "roi_name": metadata["roi_name"],
            "client_relative_bounds": list(metadata["client_relative_bounds"]),
            "coordinate_space": metadata.get(
                "coordinate_space",
                "client-relative logical pixels",
            ),
            "image_file": image_path.name,
            "source_crop_size": source_size,
            "ocr_subregion_pixels": list(
                metadata.get(
                    "ocr_subregion_pixels",
                    [0, 0, source_size[0], source_size[1]],
                )
            ),
            "ocr_input_size": input_size,
            "ocr_engine": "Tesseract via pytesseract",
            "ocr_config": config,
            "ocr_scale": scale,
            "raw_ocr_result": None,
            "recognized": None,
            "accepted": None,
            "decision": "pending",
            "decision_reason": None,
            "error": None,
        }

        with self._lock:
            self.prune()
            source_crop.save(image_path, format="PNG")
            self._write_record(sidecar_path, record)
            self.prune()

        try:
            raw_result = ocr_callable(ocr_input, config=config)
        except Exception as error:
            record["accepted"] = False
            record["decision"] = "ocr_error"
            record["decision_reason"] = "OCR engine raised an exception"
            record["error"] = f"{type(error).__name__}: {error}"
            with self._lock:
                self._write_record(sidecar_path, record)
            raise

        record["raw_ocr_result"] = raw_result
        with self._lock:
            self._write_record(sidecar_path, record)
        return raw_result, sidecar_path

    def set_decision(
        self,
        sidecar_path,
        *,
        accepted,
        recognized=None,
        decision_reason,
    ):
        sidecar_path = Path(sidecar_path)
        with self._lock:
            record = json.loads(sidecar_path.read_text(encoding="utf-8"))
            record["accepted"] = bool(accepted)
            record["decision"] = "accepted" if accepted else "rejected"
            record["recognized"] = recognized
            record["decision_reason"] = decision_reason
            self._write_record(sidecar_path, record)

    def prune(self):
        cutoff = datetime.now().astimezone().timestamp() - self.max_age.total_seconds()
        records = sorted(
            self.directory.glob("ocr_*.json"),
            key=lambda path: path.stat().st_mtime,
        )
        kept = []
        for sidecar in records:
            image = sidecar.with_suffix(".png")
            if sidecar.stat().st_mtime < cutoff:
                self._remove_capture(sidecar, image)
            else:
                kept.append((sidecar, image))

        for sidecar, image in kept[: max(0, len(kept) - self.max_images)]:
            self._remove_capture(sidecar, image)

    @staticmethod
    def _image_size(image):
        if hasattr(image, "shape"):
            height, width = image.shape[:2]
            return [int(width), int(height)]
        width, height = image.size
        return [int(width), int(height)]

    @staticmethod
    def _write_record(path, record):
        temporary_path = path.with_suffix(".json.tmp")
        temporary_path.write_text(
            json.dumps(record, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        for attempt in range(5):
            try:
                os.replace(temporary_path, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.025 * (2 ** attempt))

    @staticmethod
    def _remove_capture(sidecar, image):
        for path in (sidecar, image):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
