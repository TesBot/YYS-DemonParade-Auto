"""配置管理：加载 YAML/JSON，提供点号访问与默认值。"""
from __future__ import annotations

import json
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None


class Config:
    def __init__(self, data: dict | None = None):
        self._data = data or {}

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        p = Path(path)
        text = p.read_text(encoding="utf-8")
        if p.suffix.lower() in (".yaml", ".yml"):
            if yaml is None:
                raise RuntimeError("需要 pyyaml: pip install pyyaml")
            data = yaml.safe_load(text) or {}
        else:
            data = json.loads(text)
        return cls(data)

    def get(self, dotted: str, default=None):
        cur = self._data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def set(self, dotted: str, value) -> None:
        parts = dotted.split(".")
        cur = self._data
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = value

    def as_dict(self) -> dict:
        return self._data

    def __repr__(self) -> str:
        return f"Config({self._data})"
