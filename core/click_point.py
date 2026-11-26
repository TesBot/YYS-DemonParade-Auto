"""原版式神区域内拟人取点（复刻 RuleClick.coord_list）。

来源：对 F:/YYSJio/toolkit 运行时黑盒（rea-out/probe_random_click.py、
probe_sigma.py、blackbox_action_deep.py、probe_one_hook2.py）。
**决定性证据**：hook `RuleClick.coord_list` 后调用 `one()`，实测打印
`coord_list(target_area=(934, 298, 115, 306), scale=0.8)` —— one() 确实用检测框
bbox 调 coord_list(scale=0.8) 取落点，传入的是框左上角+宽高。原版有两层随机：

  1) one() 从 focus target 的 bbox (cx,cy,w,h) 用 RuleClick.coord_list()
     在框内做**正态分布**采样取落点 —— 这就是"式神区域内随机点击拟人"。
     coord_list 的 docstring 原文："在指定区域内生成正态分布的随机坐标点"。
     实测（box=600,300,100,100, scale=0.8, n=3000）：
       均值 = 框中心 (650,350)
       σ ≈ w * scale / 3.5  (scale 0.5/0.8/1.0 → σ≈13.7/22.6/28.2)
       落点 clamp 在 bbox 内（x∈[600,700], y∈[300,400]）
  2) do_action() 在传入坐标上再叠加 dx∈[-10,0], dy∈[-5,5] 的均匀小偏移，
     每次点击单独随机、只点 1 下（blackbox_action_deep.py 实测 300 次确认）。

类别数/框尺寸都来自检测结果，不写死。
"""
from __future__ import annotations

import random

# 原版 coord_list 默认 scale
DEFAULT_SCALE = 0.8
# σ = w * scale / SIGMA_DIV，实测 3.5（0.28*w*scale）
SIGMA_DIV = 3.5


def gauss_point_in_box(cx: int, cy: int, w: int, h: int,
                       scale: float = DEFAULT_SCALE) -> tuple[int, int]:
    """以框中心为均值、w/h*scale/3.5 为 σ 做高斯采样，clamp 在框内。

    复刻 RuleClick.coord_list((x, y, w, h), scale)，其中传入的 x,y 是框左上角。
    这里 Detection 给的是中心 cx,cy，先换算成左上角再算。
    """
    x, y = cx - w / 2.0, cy - h / 2.0
    # 框太小/无效时退化为中心点
    if w <= 0 or h <= 0:
        return int(cx), int(cy)

    sigma_x = (w * scale) / SIGMA_DIV
    sigma_y = (h * scale) / SIGMA_DIV
    # 防止 sigma=0（scale=0 或极小框）
    sigma_x = max(sigma_x, 1e-6)
    sigma_y = max(sigma_y, 1e-6)

    px = random.gauss(x + w / 2.0, sigma_x)
    py = random.gauss(y + h / 2.0, sigma_y)

    # clamp 到 bbox 内（原版实测落点不越出框）
    px = min(max(px, x), x + w)
    py = min(max(py, y), y + h)
    return int(round(px)), int(round(py))
