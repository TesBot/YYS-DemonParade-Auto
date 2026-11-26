"""标签系统 —— 动态可扩展，不写死类别数。

设计要点（相对原版的改进）：
  1. 类别数不硬编码：从 ONNX 模型输出 shape 推断 feature_num（见 vision.py）
  2. 类别名不写死：优先从模型 metadata['names'] 读取，其次从 labels.yaml 补充
  3. 新式神只需在 labels.yaml 里加一行，或在训练时扩充 names，无需改代码
  4. 按前缀自动分类到 ssr / sp / ur / sr / n / buff / error，用于决策优先级
"""
from __future__ import annotations

import ast
from pathlib import Path

RARITY_ORDER = {"ssr": 100, "sp": 95, "ur": 90, "sr": 50, "n": 10}


class LabelBook:
    """把类别索引映射到名字、稀有度，并提供决策用的分组。"""

    def __init__(self, names: dict[int, str] | None = None):
        self.names: dict[int, str] = {}
        self.overrides: dict[int, str] = {}
        if names:
            self.set_names(names)

    # ---------- 来源 1：模型 metadata ----------
    def load_from_metadata(self, metadata: dict) -> int:
        raw = metadata.get("names") if metadata else None
        if not raw:
            return 0
        if isinstance(raw, dict):
            names = raw
        else:
            try:
                names = ast.literal_eval(str(raw))
            except Exception:
                return 0
        self.set_names(names)
        return len(names)

    # ---------- 来源 2：外部 yaml 覆盖/补充 ----------
    def load_overrides(self, path: str | Path) -> int:
        p = Path(path)
        if not p.exists():
            return 0
        try:
            import yaml
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except ImportError:
            import json
            data = json.loads(p.read_text(encoding="utf-8"))
        # 兼容 {"labels": {id: name}} / 直接 {id: name} / 空文件 / labels: null
        if not isinstance(data, dict):
            data = {}
        labels = data.get("labels")
        if not isinstance(labels, dict):
            # 顶层直接映射时 labels 不存在；labels: null 时退回空 dict
            labels = data if "labels" not in data else {}
        result = 0
        for k, v in labels.items():
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue
            self.overrides[idx] = str(v)
            self.names[idx] = str(v)
            result += 1
        return result

    def set_names(self, names: dict[int, str]) -> None:
        for k, v in names.items():
            try:
                self.names[int(k)] = str(v)
            except (TypeError, ValueError):
                continue

    # ---------- 查询 ----------
    def name(self, cls: int) -> str:
        return self.names.get(cls, f"UNKNOWN({cls})")

    def rarity(self, cls: int) -> str | None:
        """从名字前缀判定稀有度，返回 ssr/sp/ur/sr/n/buff/error 或 None。"""
        name = self.name(cls)
        for key in RARITY_ORDER:
            if name.startswith(key + "-"):
                return key
        if name.startswith("BUFF-"):
            return "buff"
        if name.startswith("error-"):
            return "error"
        return None

    def priority(self, cls: int) -> int:
        r = self.rarity(cls)
        if r == "buff":
            return 80  # BUFF 目标优先级很高（豆子获取/UP）
        return RARITY_ORDER.get(r, 0)

    def is_hikigami(self, cls: int) -> bool:
        """是否是一个式神目标（而非 BUFF/错误/初始占位）。"""
        return self.rarity(cls) in ("ssr", "sp", "ur", "sr", "n")

    def groups(self) -> dict[str, list[int]]:
        """按稀有度分组的类别索引，供决策层使用。"""
        out: dict[str, list[int]] = {}
        for cls in self.names:
            r = self.rarity(cls)
            if r:
                out.setdefault(r, []).append(cls)
        for v in out.values():
            v.sort()
        return out

    def summary(self) -> str:
        g = self.groups()
        parts = [f"{k}={len(v)}" for k, v in sorted(g.items())]
        return f"LabelBook(total={len(self.names)}, " + ", ".join(parts) + ")"
