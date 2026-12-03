"""
Lớp "adapter" (bộ chuyển đổi) cho mô hình nhận diện biển số.

Backend Node.js chỉ biết "hợp đồng" API (xem main.py). Muốn đổi mô hình khác
(YOLO tự huấn luyện, PaddleOCR, API bên ngoài...) chỉ cần viết 1 lớp mới có:
    name: str
    predict(image_bytes) -> dict theo đúng hợp đồng
rồi đổi hàm create_recognizer() — không phải sửa backend.

Mô hình đang dùng: fast-alpr (mã nguồn mở, chạy CPU qua ONNX Runtime)
  - Bước 1 PHÁT HIỆN vùng biển số: YOLOv9-tiny (open-image-models)
  - Bước 2 ĐỌC KÝ TỰ trên vùng đã cắt: mô hình OCR "global" (fast-plate-ocr)
Lần chạy đầu tiên thư viện tự tải mô hình (~11 MB) về máy, cần Internet.
"""
from __future__ import annotations

import base64
import time

import cv2
import numpy as np

# COCO classes used by the vehicle detector: car=2, motorcycle=3.
VEHICLE_CLASSES = {2: "CAR", 3: "MOTORBIKE"}

# Bỏ các vùng phát hiện quá kém tin cậy (thường là vật thể khác bị nhận nhầm là biển số)
MIN_DETECTION_CONFIDENCE = 0.35


class ImageDecodeError(ValueError):
    """Ảnh hỏng hoặc không phải ảnh."""


def decode_image(image_bytes: bytes) -> np.ndarray:
    image = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ImageDecodeError("Không đọc được ảnh")
    return image


def crop_to_base64(image: np.ndarray, box) -> str | None:
    """Cắt vùng biển số (nới rộng 4px) → JPEG base64 để hiển thị cho nhân viên."""
    h, w = image.shape[:2]
    x1, y1 = max(int(box.x1) - 4, 0), max(int(box.y1) - 4, 0)
    x2, y2 = min(int(box.x2) + 4, w), min(int(box.y2) + 4, h)
    if x2 <= x1 or y2 <= y1:
        return None
    ok, buf = cv2.imencode(".jpg", image[y1:y2, x1:x2], [cv2.IMWRITE_JPEG_QUALITY, 90])
    return base64.b64encode(buf.tobytes()).decode("ascii") if ok else None


class FastAlprRecognizer:
    name = "fast-alpr yolov9t+cct-xs-v2-global"

    def __init__(self) -> None:
        from fast_alpr import ALPR  # import ở đây để main.py vẫn chạy được khi chưa cài thư viện

        self._alpr = ALPR(
            detector_model="yolo-v9-t-384-license-plate-end2end",
            ocr_model="cct-xs-v2-global-model",
        )
        # Vehicle classification is an additional model; failure to load it must
        # never disable the existing license-plate recognition service.
        self._vehicle_model = None
        self.vehicle_model_error = None
        try:
            from ultralytics import YOLO
            self._vehicle_model = YOLO("yolov8n.pt")  # COCO: car=2, motorcycle=3
        except Exception as exc:
            self.vehicle_model_error = str(exc)

    def predict(self, image_bytes: bytes) -> dict:
        started = time.perf_counter()
        image = decode_image(image_bytes)
        results = self._alpr.predict(image)

        plates = []
        for r in results:
            det = r.detection
            if det.confidence < MIN_DETECTION_CONFIDENCE or r.ocr is None or not r.ocr.text:
                continue
            char_conf = r.ocr.confidence if isinstance(r.ocr.confidence, (list, tuple)) else [r.ocr.confidence]
            box = det.bounding_box
            plates.append({
                "text": r.ocr.text,
                # Lấy độ tin cậy THẤP NHẤT trong các ký tự: chỉ cần 1 ký tự mờ là cảnh báo nhân viên kiểm tra
                "confidence": round(float(min(char_conf)), 4),
                "detection_confidence": round(float(det.confidence), 4),
                "bbox": [int(box.x1), int(box.y1), int(box.x2), int(box.y2)],
                # Ước lượng số dòng từ tỉ lệ cao/rộng (biển xe máy 2 dòng gần vuông hơn)
                "lines": 2 if (box.y2 - box.y1) / max(box.x2 - box.x1, 1) > 0.5 else 1,
                "crop_jpeg_base64": crop_to_base64(image, box),
            })

        vehicle = self._classify_vehicle(image, plates)
        return {
            "plates": plates,
            "vehicle": vehicle,
            "vehicle_model_available": self._vehicle_model is not None,
            "engine": self.name + (" + yolov8n-vehicle" if self._vehicle_model is not None else ""),
            "processing_ms": int((time.perf_counter() - started) * 1000),
        }

    def _classify_vehicle(self, image: np.ndarray, plates: list[dict]) -> dict | None:
        """Detect car/motorcycle and associate the plate with its containing vehicle."""
        if self._vehicle_model is None:
            return None
        try:
            prediction = self._vehicle_model.predict(image, imgsz=640, conf=0.25, verbose=False)[0]
            h, w = image.shape[:2]
            detections = []
            for box in prediction.boxes:
                class_id = int(box.cls.item())
                if class_id not in VEHICLE_CLASSES:
                    continue
                x1, y1, x2, y2 = [float(v) for v in box.xyxy[0].tolist()]
                detections.append({
                    "code": VEHICLE_CLASSES[class_id],
                    "confidence": float(box.conf.item()),
                    "bbox": [int(x1), int(y1), int(x2), int(y2)],
                })
            if not detections:
                return None

            # Prefer the vehicle box containing the best detected license plate.
            if plates:
                px1, py1, px2, py2 = plates[0]["bbox"]
                pcx, pcy = (px1 + px2) / 2, (py1 + py2) / 2
                containing = [d for d in detections if
                    d["bbox"][0] <= pcx <= d["bbox"][2] and d["bbox"][1] <= pcy <= d["bbox"][3]]
                if containing:
                    selected = max(containing, key=lambda d: d["confidence"])
                else:
                    # Fallback: nearest vehicle center to plate center, normalized by image size.
                    selected = min(detections, key=lambda d: (
                        (( (d["bbox"][0]+d["bbox"][2])/2-pcx)/max(w,1))**2 +
                        (( (d["bbox"][1]+d["bbox"][3])/2-pcy)/max(h,1))**2
                    ))
            else:
                # No plate found: only provide a suggestion if there is one clear vehicle.
                if len(detections) != 1:
                    return None
                selected = detections[0]

            return {"code": selected["code"], "confidence": round(selected["confidence"], 4), "bbox": selected["bbox"]}
        except Exception as exc:
            # Classification is best-effort and must not break ALPR.
            self.vehicle_model_error = str(exc)
            return None


def create_recognizer():
    """Tạo mô hình nhận diện. Đổi mô hình: sửa duy nhất hàm này."""
    return FastAlprRecognizer()
