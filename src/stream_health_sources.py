"""摄像头适配器和 faults-v1 合成回放。"""

import cv2
import numpy as np

from .capture_task import _requested_backend


SCENARIOS = (
    "normal-moving", "normal-static", "near-black", "over-bright", "stall",
    "frame-drop", "slow-delivery", "read-failure", "failure-stop",
)


class CameraSource:
    def __init__(self, camera):
        self.camera = camera
        self.requested_backend = _requested_backend()
        self.capture = cv2.VideoCapture(camera, getattr(cv2, self.requested_backend))

    def is_opened(self):
        return self.capture.isOpened()

    def backend_name(self):
        return self.capture.getBackendName()

    def read_detailed(self):
        if not self.capture.grab():
            return False, None, None, None
        retrieved, frame = self.capture.retrieve()
        nonempty = isinstance(frame, np.ndarray) and frame.size > 0
        return True, bool(retrieved), frame if retrieved else None, nonempty

    def release(self):
        self.capture.release()


def _slots(scene):
    if scene == "slow-delivery":
        yield from range(300)
        yield from (330, 360, 390, 420, 450)
        yield from range(451, 600)
        return
    for slot in range(600):
        if scene == "frame-drop" and (200 <= slot <= 209 or slot == 400):
            continue
        yield slot


class ReplaySource:
    def __init__(self, scene):
        if scene not in SCENARIOS:
            raise ValueError(f"未知合成场景 {scene}")
        self.scene = scene
        self.slots = iter(_slots(scene))
        self.rng = np.random.default_rng(20261016)
        self.time_s = 0.0
        self.last_frame = None
        ramp = np.linspace(40, 200, 640, dtype=np.float32)
        self.background = ramp[:, None] + np.array([0, 5, -5], dtype=np.float32)

    def clock(self):
        return self.time_s

    def _pixels(self, slot):
        noise = self.rng.standard_normal((480, 640, 1), dtype=np.float32)
        if self.scene == "near-black" and (150 <= slot <= 209 or 360 <= slot <= 374):
            pixels = np.broadcast_to(5 + noise, (480, 640, 3))
        elif self.scene == "over-bright" and 300 <= slot <= 344:
            pixels = np.broadcast_to(250 + noise, (480, 640, 3))
        else:
            x = 0 if self.scene == "normal-static" else (4 * slot) % 560
            pixels = np.broadcast_to(self.background, (480, 640, 3)).copy()
            pixels[200:280, x:x + 80] = 180
            pixels += 2 * noise
        return np.clip(np.rint(pixels), 0, 255).astype(np.uint8)

    def read_detailed(self):
        slot = next(self.slots, None)
        if slot is None:
            return None
        self.time_s = slot / 30
        if self.scene == "slow-delivery" and slot > 450:
            self.time_s = 15 + (slot - 450) / 30
        if self.scene == "failure-stop" and slot >= 200:
            return False, None, None, None
        if self.scene == "read-failure":
            if slot == 120:
                return True, False, None, True
            if 300 <= slot <= 309:
                return False, None, None, None
        if self.scene == "stall" and (
            100 <= slot <= 114 or 250 <= slot <= 279
            or 400 <= slot <= 459 or 520 <= slot <= 525
        ):
            frame = self.last_frame.copy()
        else:
            frame = self._pixels(slot)
        self.last_frame = frame
        return True, True, frame, True

    def release(self):
        self.last_frame = None
        self.slots = iter(())
