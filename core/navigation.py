"""界面导航层：把原版 活动入口进入→选鬼王押注→开始→砸豆 抽象成模板步骤序列。

不需要硬编码窗口坐标：按钮用模板匹配，鬼王用 1280x720 逻辑坐标 ROI 中心。
在 config/default.yaml 的 navigation.steps 里按顺序声明即可。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, fields


@dataclass
class NavStep:
    name: str
    click_template: str = ""     # 要点击的模板名（不含扩展名）
    click_point: tuple = ()      # 固定逻辑坐标 (x, y)，与 click_template 二选一
    require_template: str = ""   # 前置条件：该模板出现才执行本步，否则整步跳过
    wait_template: str = ""      # 点击后等待出现的模板名
    wait_disappear: str = ""     # 点击后等待消失的模板名（确认离开某界面）
    timeout: float = 10.0
    optional: bool = False       # 模板缺失/等待超时是否可跳过
    post_delay: float = 0.6
    repeats: int = 1


class Navigator:
    def __init__(self, device, matcher, steps: list[NavStep], log=None):
        self.device = device
        self.matcher = matcher
        self.steps = steps
        self.log = log

    def _say(self, msg, *a):
        if self.log:
            self.log.info(msg, *a)

    def _match(self, name):
        if not name or name not in self.matcher.templates:
            return None
        return self.matcher.match(self.device.screenshot(), name)

    def wait_appear(self, name: str, timeout: float = 10.0):
        """轮询等待模板出现，返回匹配结果或 None。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            hit = self._match(name)
            if hit:
                return hit
            time.sleep(0.3)
        return None

    def wait_gone(self, name: str, timeout: float = 10.0) -> bool:
        """轮询等待模板消失。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._match(name) is None:
                return True
            time.sleep(0.3)
        return False

    def click_if_appear(self, name: str) -> bool:
        hit = self._match(name)
        if not hit:
            return False
        _conf, (x, y), w, h = hit
        self.device.click_human(x + w // 2, y + h // 2)
        return True

    def run(self) -> bool:
        """依次执行导航步骤；任一步失败且非 optional 时返回 False。"""
        for step in self.steps:
            # 前置条件：模板不出现则整步跳过（例如已在局内就不选鬼王）
            if step.require_template and self._match(step.require_template) is None:
                self._say("导航步骤 %s: 前置 %s 未出现，跳过", step.name, step.require_template)
                continue

            did_click = False
            if step.click_template:
                if step.click_template not in self.matcher.templates:
                    self._say("导航模板缺失，跳过: %s (%s)", step.click_template, step.name)
                    if not step.optional:
                        return False
                else:
                    clicked = False
                    for _ in range(step.repeats):
                        clicked = self.click_if_appear(step.click_template) or clicked
                        time.sleep(step.post_delay)
                    did_click = clicked
                    self._say("导航步骤 %s: click=%s", step.name, clicked)
                    if not clicked and not step.optional:
                        return False
            elif step.click_point:
                px, py = step.click_point
                for _ in range(step.repeats):
                    self.device.click_human(int(px), int(py))
                    time.sleep(step.post_delay)
                did_click = True
                self._say("导航步骤 %s: click_point=(%s,%s)", step.name, px, py)

            # 只有本步真的点击了才等待后续模板；否则在局内时空等 timeout 秒
            if not did_click:
                self._say("导航步骤 %s: 未点击，跳过后续等待", step.name)
                continue

            if step.wait_template:
                if step.wait_template not in self.matcher.templates:
                    self._say("等待模板缺失，跳过: %s", step.wait_template)
                else:
                    ok = self.wait_appear(step.wait_template, step.timeout)
                    self._say("导航步骤 %s: wait=%s", step.name, bool(ok))
                    if not ok and not step.optional:
                        return False

            if step.wait_disappear:
                ok = self.wait_gone(step.wait_disappear, step.timeout)
                self._say("导航步骤 %s: wait_gone(%s)=%s", step.name, step.wait_disappear, ok)
                if not ok and not step.optional:
                    return False
        return True


def build_navigator(config, device, matcher, log=None) -> Navigator:
    """从配置构造 Navigator；没有配置时返回空步骤实例。"""
    valid = {f.name for f in fields(NavStep)}
    steps = []
    for item in (config.get("navigation.steps", []) or []):
        if not isinstance(item, dict):
            continue
        kwargs = {k: v for k, v in item.items() if k in valid}
        if "name" not in kwargs:
            continue
        if "click_point" in kwargs and isinstance(kwargs["click_point"], list):
            kwargs["click_point"] = tuple(kwargs["click_point"])
        steps.append(NavStep(**kwargs))
    return Navigator(device, matcher, steps, log=log)
