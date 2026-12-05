"""YOLOX inference on the driveway crop only (COCO motor vehicles)."""
from pathlib import Path

import cv2
import numpy as np


class VehicleDetector:
    def __init__(self, providers, options):
        import onnxruntime as ort

        self.session = ort.InferenceSession(str(Path(__file__).with_name("vehicle.onnx")),
                                           providers=providers, sess_options=options)
        self.input = self.session.get_inputs()[0].name
        grids, strides = [], []
        for stride in (8, 16, 32):
            side = 640 // stride
            x, y = np.meshgrid(np.arange(side), np.arange(side))
            grids.append(np.stack((x, y), axis=-1).reshape(-1, 2))
            strides.append(np.full((side * side, 1), stride))
        self.grid = np.concatenate(grids)
        self.strides = np.concatenate(strides)

    def predict(self, crop):
        height, width = crop.shape[:2]
        scale = 640 / max(height, width)
        canvas = np.full((640, 640, 3), 114, dtype=np.float32)
        h, w = max(1, int(height * scale)), max(1, int(width * scale))
        canvas[:h, :w] = cv2.resize(crop, (w, h))
        tensor = np.ascontiguousarray(canvas.transpose(2, 0, 1)[None])
        raw = self.session.run(None, {self.input: tensor})[0][0]
        categories = raw[:, 5:].argmax(axis=1)
        scores = raw[:, 4] * raw[np.arange(len(raw)), 5 + categories]
        keep = (scores >= .4) & np.isin(categories, [2, 5, 7])
        selected = raw[keep]
        center = (selected[:, :2] + self.grid[keep]) * self.strides[keep]
        extent = np.exp(selected[:, 2:4]) * self.strides[keep]
        xywh = np.concatenate((center - extent / 2, extent), axis=1)
        indexes = cv2.dnn.NMSBoxes(xywh.tolist(), scores[keep].tolist(), .4, .45)
        boxes = []
        for index in indexes:
            x, y, a, b = xywh[index]
            box = (max(0., x / w), max(0., y / h), min(1., (x + a) / w), min(1., (y + b) / h))
            if box[2] > box[0] and box[3] > box[1]:
                boxes.append(box)
        return boxes
