"""视觉识别层：YOLO ONNX 推理 + 模板匹配 + OCR。

关键改进（相对原版）：
  - feature_num 从 ONNX 实际推理输出形状自动推断，替换模型不用改代码
  - 兼容 [1,4+nc,N] 与 [1,N,4+nc] 两种导出布局
  - 类别名从模型 metadata 读取，新式神训练后自动生效
  - letterbox 还原时减去 padding 偏移，坐标与原图一致
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from .labels import LabelBook


@dataclass
class Detection:
    cls: int
    conf: float
    cx: int
    cy: int
    w: int
    h: int
    name: str = ""

    def __iter__(self):
        # 兼容原版 tracks 元组解包: (id, class, conf, cx, cy, w, h, v)
        return iter((-1, self.cls, self.conf, self.cx, self.cy,
                     self.w, self.h, 1))


class YOLODetector:
    """YOLOv8 ONNX 检测器。feature_num 自动推断，不写死类别数。"""

    def __init__(self, model_path: str | Path, conf_threshold: float = 0.6,
                 iou_threshold: float = 0.7, providers: list[str] | None = None):
        import onnxruntime as ort
        self.path = str(model_path)
        self.conf_threshold = conf_threshold
        self.iou_threshold = iou_threshold
        providers = providers or ["CPUExecutionProvider"]
        self.session = ort.InferenceSession(self.path, providers=providers)
        self.input_name = self.session.get_inputs()[0].name
        self.input_h = int(self.session.get_inputs()[0].shape[2])
        self.input_w = int(self.session.get_inputs()[0].shape[3])
        self.labels = LabelBook()
        self.labels.load_from_metadata(
            self.session.get_modelmeta().custom_metadata_map
        )
        self._probe_output()
        self.feature_num = self._feature_num

    def _probe_output(self):
        """用一次空输入推断真实输出布局，避免只看静态 shape 误判。"""
        dummy = np.zeros((1, 3, self.input_h, self.input_w), dtype=np.float32)
        out = self.session.run(None, {self.input_name: dummy})[0]
        if out.ndim != 3 or out.shape[0] != 1:
            raise RuntimeError(
                f"不支持的模型输出形状 {out.shape}，期望 [1, 4+类数, N] 或 [1, N, 4+类数]"
            )
        dim1, dim2 = out.shape[1], out.shape[2]
        # [1,4+nc,N] 时 dim1 < dim2；[1,N,4+nc] 时相反
        self._transposed = dim1 > dim2
        self._feature_num = dim1 - 4
        if self._feature_num <= 0:
            raise RuntimeError(f"无法从输出形状 {out.shape} 推断类别数")

    def _letterbox(self, img: np.ndarray):
        """保持比例缩放 + 灰边填充，返回 (blob, scale, pad_left, pad_top)。"""
        h, w = img.shape[:2]
        scale = min(self.input_w / w, self.input_h / h)
        nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
        resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
        canvas = np.full((self.input_h, self.input_w, 3), 114, dtype=np.uint8)
        left, top = (self.input_w - nw) // 2, (self.input_h - nh) // 2
        canvas[top:top + nh, left:left + nw] = resized
        rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)
        blob = rgb.transpose(2, 0, 1)[None].astype(np.float32) / 255.0
        return blob, scale, left, top

    def detect_raw(self, img: np.ndarray) -> list[Detection]:
        blob, scale, pad_left, pad_top = self._letterbox(img)
        pred = self.session.run(None, {self.input_name: blob})[0][0]
        # 不再对 pred 做 .T 得到 [4+nc,N]：
        # 原输出 [N,4+nc] 是连续的，argmax(axis=0) 在 193×19320 上会让 numpy
        # 额外申请一整块 (19320,193) float32 临时数组（14.2 MiB）来按行归约，
        # 长时间紧密循环时这块临时分配可能失败。直接按最后一维归约，无需转置。
        if self._transposed:
            # pred: [N, 4+nc]
            cls_raw, box_raw = pred[:, 4:], pred[:, :4]
            cls_ids = cls_raw.argmax(axis=1)
            confs = cls_raw.max(axis=1)

            def box(i, k):
                return float(pred[i, k])
        else:
            # pred: [4+nc, N]，cls_raw 是连续视图但按 axis=0 归约同样会复制，
            # 分块归约把峰值临时内存从 14MB 降到 2MB 以内。
            cls_raw, box_raw = pred[4:], pred[:4]
            n = pred.shape[1]
            cls_ids = np.zeros(n, dtype=np.int64)
            confs = np.full(n, -np.inf, dtype=np.float32)
            BLOCK = 32
            for start in range(0, cls_raw.shape[0], BLOCK):
                blk = cls_raw[start:start + BLOCK]   # (<=32, N)
                blk_conf = blk.max(axis=0)
                blk_id = blk.argmax(axis=0)
                upd = blk_conf > confs
                confs[upd] = blk_conf[upd]
                cls_ids[upd] = blk_id[upd] + start

            def box(i, k):
                return float(pred[k, i])

        keep = np.where(confs >= self.conf_threshold)[0]
        dets: list[Detection] = []
        for i in keep:
            cls = int(cls_ids[i])
            if cls >= self.feature_num:
                continue
            cx = (box(i, 0) - pad_left) / scale
            cy = (box(i, 1) - pad_top) / scale
            bw = box(i, 2) / scale
            bh = box(i, 3) / scale
            dets.append(Detection(cls, float(confs[i]), int(cx), int(cy),
                                  int(bw), int(bh), self.labels.name(cls)))
        return self._nms(dets)

    def _nms(self, dets: list[Detection]) -> list[Detection]:
        if not dets:
            return []
        boxes = np.array([[d.cx - d.w / 2, d.cy - d.h / 2,
                           d.cx + d.w / 2, d.cy + d.h / 2] for d in dets],
                         dtype=float)
        scores = np.array([d.conf for d in dets])
        x1, y1, x2, y2 = boxes.T
        areas = np.maximum(0, x2 - x1) * np.maximum(0, y2 - y1)
        order = scores.argsort()[::-1]
        keep = []
        while order.size:
            i = order[0]
            keep.append(i)
            if order.size == 1:
                break
            xx1 = np.maximum(x1[i], x1[order[1:]])
            yy1 = np.maximum(y1[i], y1[order[1:]])
            xx2 = np.minimum(x2[i], x2[order[1:]])
            yy2 = np.minimum(y2[i], y2[order[1:]])
            inter = np.maximum(0, xx2 - xx1) * np.maximum(0, yy2 - yy1)
            union = areas[i] + areas[order[1:]] - inter
            iou = inter / np.maximum(union, 1e-6)
            order = order[1:][iou < self.iou_threshold]
        return [dets[i] for i in keep]

    def inspect(self) -> dict:
        return {
            "path": self.path,
            "input": (self.input_w, self.input_h),
            "feature_num": self.feature_num,
            "layout": "transposed" if self._transposed else "standard",
            "labels": self.labels.summary(),
        }

    def __call__(self, img: np.ndarray, response=None, **kwargs) -> list[Detection]:
        return self.detect_raw(img)


class TemplateMatcher:
    """OpenCV 模板匹配，用于状态图标 / 新式神兜底识别。"""

    def __init__(self, threshold: float = 0.85):
        self.threshold = threshold
        self.templates: dict[str, np.ndarray] = {}
        self.rois: dict[str, tuple[int, int, int, int]] = {}

    def add(self, name: str, path_or_img, roi: tuple[int, int, int, int] | None = None):
        if isinstance(path_or_img, (str, Path)):
            img = cv2.imread(str(path_or_img), cv2.IMREAD_GRAYSCALE)
        else:
            img = path_or_img if path_or_img.ndim == 2 else cv2.cvtColor(
                path_or_img, cv2.COLOR_BGR2GRAY)
        if img is None:
            raise FileNotFoundError(str(path_or_img))
        self.templates[name] = img
        if roi:
            self.rois[name] = tuple(roi)

    def match(self, img: np.ndarray, name: str):
        tmpl = self.templates.get(name)
        if tmpl is None:
            return None
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
        # 原版每个状态模板有精确 ROI，限定区域匹配避免全屏误命中
        off_x = off_y = 0
        roi = self.rois.get(name)
        if roi:
            rx, ry, rw, rh = roi
            off_x, off_y = rx, ry
            gray = gray[ry:ry + rh, rx:rx + rw]
        if tmpl.shape[0] > gray.shape[0] or tmpl.shape[1] > gray.shape[1]:
            return None
        res = cv2.matchTemplate(gray, tmpl, cv2.TM_CCOEFF_NORMED)
        _, maxv, _, maxloc = cv2.minMaxLoc(res)
        loc = (maxloc[0] + off_x, maxloc[1] + off_y)
        return (float(maxv), loc, tmpl.shape[1], tmpl.shape[0]) \
            if maxv >= self.threshold else None

    def appear(self, img: np.ndarray, name: str) -> bool:
        return self.match(img, name) is not None


class OCRBeanReader:
    """豆子数量 OCR。可选 PaddleOCR；缺库时返回 None 让上层跳过豆数判断。"""

    def __init__(self, roi: tuple[int, int, int, int] = (119, 645, 45, 29)):
        self.roi = roi  # x, y, w, h
        self._engine = None
        self._init_tried = False

    def _init(self):
        if self._init_tried:
            return
        self._init_tried = True
        try:
            from paddleocr import PaddleOCR
            self._engine = PaddleOCR(use_angle_cls=False, lang="en", show_log=False)
        except Exception:
            self._engine = None

    def read(self, img: np.ndarray) -> int | None:
        x, y, w, h = self.roi
        crop = img[y:y + h, x:x + w]
        if crop.size == 0:
            return None
        self._init()
        if self._engine is None:
            return None
        try:
            result = self._engine.ocr(crop, cls=False)
            texts = []
            for page in (result or []):
                for item in (page or []):
                    texts.append(item[1][0])
            digits = "".join(c for c in "".join(texts) if c.isdigit())
            return int(digits) if digits else None
        except Exception:
            return None
