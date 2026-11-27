"""动作执行层：点击、滑豆条、模板点击。

砸豆落点严格对齐原版两层随机（黑盒实测，见 rea-out/）：
  1) one(): RuleClick.coord_list 在式神 bbox 内做正态分布采样取点（区域内拟人）
  2) do_action(): 在该点上叠加 dx∈[-10,0], dy∈[-5,5] 均匀小偏移，点 1 下
不再叠加设备层 jitter，避免双重随机。
"""
from __future__ import annotations

import random

from .device import DeviceBase
from .decision import Decision
from .click_point import gauss_point_in_box


class ActionExecutor:
    def __init__(self, device: DeviceBase, click_roi_offset=(0, 0),
                 click_scale: float = 0.8):
        self.device = device
        self.offset = click_roi_offset
        self.click_scale = click_scale  # 原版 coord_list 默认 0.8

    def throw(self, decision: Decision) -> bool:
        """执行砸豆：严格对齐原版 one()+do_action()，一次检测只点 1 下。

        原版 do_action 黑盒实测每次调用只触发一次 fast_click，不存在连发；
        落点是两层随机：bbox 内正态采样 + [-10,0]/[-5,5] 小偏移。
        """
        if decision.target is None:
            return False
        d = decision.target
        # 第 1 层：bbox 内正态随机（式神区域内拟人）
        bx, by = gauss_point_in_box(d.cx, d.cy, d.w, d.h, self.click_scale)
        # 第 2 层：do_action 的固定小偏移，每次点击单独随机
        xr = random.randint(-10, 0)
        yr = random.randint(-5, 5)
        self.device.click(bx + self.offset[0] + xr,
                          by + self.offset[1] + yr)
        return True

    def swipe_beans(self, from_xy: tuple[int, int], to_xy: tuple[int, int],
                    duration_ms: int = 300) -> bool:
        """滑动豆量条（0.5豆 <-> 1豆），走设备抽象层。"""
        try:
            self.device.swipe(from_xy[0], from_xy[1],
                              to_xy[0], to_xy[1], duration_ms)
            return True
        except NotImplementedError:
            return False

    def click_template(self, matcher, img, name: str) -> bool:
        """若模板出现则点击其中心。"""
        hit = matcher.match(img, name)
        if not hit:
            return False
        _conf, (x, y), w, h = hit
        self.device.click_human(x + w // 2, y + h // 2)
        return True
