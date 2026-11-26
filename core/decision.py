"""决策引擎 —— 严格对齐原版 GhostRun._get_hyakkiyakou_focus_target()。

来源：对 ghosts.pyd 的真实函数做运行时黑盒（rea-out/blackbox_decision_full.py、
blackbox_states.py、原版决策逻辑_黑盒还原.md），不是猜测。

原版规则（黑盒实测的完整组合矩阵，见 rea-out/原版决策逻辑_黑盒还原.md）：
  开关 = self.has_prob_up（由 one() 用 I_HAS_PROB_UP 模板算出）

  up_target   = 第一个 178 BUFF-UP
  bean_target = 第一个 175 BUFF-豆子获取
  ssr_hit     = 第一个 ssr/sp/ur —— 仅当 has_prob_up=True 时才参与

  组合顺序：
    1) up_target 存在 且 ssr_hit 为空        -> 178
    2) bean_target 存在                      -> 175
    3) ssr_hit 存在                          -> 第一个 ssr/sp/ur（不看 conf）
    4) 兜底 up_target                        -> 178
    5) 都没有                                -> None（不砸）

  推论：无 UP 时只认 175/178，且 178 优先于 175（[175,178] -> 178）；
        有 UP 且 178+SSR 同屏时选 175（BUFF 豆子），178+SSR 无 175 时选 SSR。
        SR/N 在所有状态下都不会被 focus target 选中。

  结尾清场（one() 层，probe_one_endgame.py 黑盒实测）：
    当 focus_target 没选中目标 且 I_LIMIT_TIME_0(倒计时归零) 出现时：
      - 有 SR -> 置信度最高的 SR；否则置信度最高的 N
      - reason = countdown_clear（ThrowReason.COUNTDOWN_CLEAR）
      - 与 focus_target 不同：清场看 conf，且不受 has_prob_up 影响
    这是"结尾按稀有度清空豆子"逻辑，之前遗漏，现已补上。

  do_action 每次点击 1 下，坐标带拟人随机偏移：dx∈[-10,0], dy∈[-5,5]，
  由 action.py 每次点击现算；本类上的 x_rand/y_rand 仅为兼容字段。

类别分组用 LabelBook 的名字前缀判定（与原版按 label 前缀一致），类别数不写死。
"""
from __future__ import annotations

import random
from dataclasses import dataclass

from .labels import LabelBook
from .vision import Detection


@dataclass
class Decision:
    target: Detection | None
    reason: str          # none/buff/prob_up/ssr/countdown_clear
    count: int = 1
    x_rand: int = 0      # 拟人偏移，对齐 do_action 的 [-10,0]/[-5,5]
    y_rand: int = 0

    def jittered(self, x: int, y: int) -> tuple[int, int]:
        return x + self.x_rand, y + self.y_rand


class DecisionEngine:
    # 原版 BUFF 类别 id（来自模型 names）
    BEAN_BUFF_CLS = 175       # BUFF-豆子获取
    UP_BUFF_CLS = 178         # BUFF-UP

    def __init__(self, labels: LabelBook, countdown_threshold: int = 5):
        self.labels = labels
        self.countdown_threshold = countdown_threshold

    @staticmethod
    def _rarity_of(d: Detection, labels: LabelBook) -> str | None:
        """focus_target 用的稀有度：只认 ssr/sp/ur（SR/N 不参与常规决策）。"""
        name = d.name or labels.name(d.cls)
        for key in ("ur", "ssr", "sp"):
            if name.startswith(key + "-"):
                return key
        return None

    @staticmethod
    def _rarity_any(d: Detection, labels: LabelBook) -> str | None:
        """含 sr/n 的全稀有度，供结尾清场用。"""
        name = d.name or labels.name(d.cls)
        for key in ("ur", "ssr", "sp", "sr", "n"):
            if name.startswith(key + "-"):
                return key
        return None

    def decide(self, dets: list[Detection], *, has_prob_up_icon: bool,
               player_has_up_buff: bool = False, limit_time_zero: bool = False,
               seconds_left: int | None = None, beans: int | None = None) -> Decision:
        """严格复刻原版 focus_target 的选目标逻辑。

        has_prob_up_icon 对应原版 self.has_prob_up（唯一开关）。
        player_has_up_buff / beans 是本项目额外状态，保留参数但不参与选目标核心，
        以保证与原版目标选择一致。
        """
        up = bool(has_prob_up_icon)

        # 分桶（保持 tracks 原始顺序 —— 原版 SSR 之间取靠前者，不看 conf）
        bean = [d for d in dets if d.cls == self.BEAN_BUFF_CLS]
        up_buff = [d for d in dets if d.cls == self.UP_BUFF_CLS]
        rare = [d for d in dets if self._rarity_of(d, self.labels) is not None]

        up_target = up_buff[0] if up_buff else None
        bean_target = bean[0] if bean else None
        # 原版 has_ssr_on_screen 只在概率UP生效时参与决策
        ssr_hit = rare[0] if (up and rare) else None

        # 原版组合顺序（完整矩阵黑盒还原）：
        #   1) up_target 存在 且 没有(UP+SSR) -> up_target
        #   2) bean_target 存在 -> bean_target
        #   3) UP+SSR 命中 -> 第一个 SSR
        #   4) 兜底 up_target
        if up_target is not None and ssr_hit is None:
            target, reason = up_target, "prob_up"
        elif bean_target is not None:
            target, reason = bean_target, "buff"
        elif ssr_hit is not None:
            target, reason = ssr_hit, "ssr"
        elif up_target is not None:
            target, reason = up_target, "prob_up"
        else:
            target, reason = None, "none"

        # 结尾按稀有度清场（原版 one() 层，黑盒 probe_one_endgame.py 实测）：
        # 仅当 focus_target 没选中任何目标(I_LIMIT_TIME_0 倒计时归零)时触发：
        #   - 有 SR -> 选置信度最高的 SR；否则 N 里选置信度最高的
        #   - reason = COUNTDOWN_CLEAR（不是 NORMAL/SSR）
        # 与 focus_target 不同：清场看 conf（sr_targets 内按 conf 取最大），且不受 has_prob_up 影响。
        if target is None and limit_time_zero:
            sr = [d for d in dets if self._rarity_any(d, self.labels) == "sr"]
            n = [d for d in dets if self._rarity_any(d, self.labels) == "n"]
            pool = sr or n
            if pool:
                target = max(pool, key=lambda d: d.conf)
                reason = "countdown_clear"

        if target is None:
            return Decision(None, "none")

        # 拟人随机偏移，严格对齐 do_action 实测范围
        return Decision(target, reason, count=1,
                        x_rand=random.randint(-10, 0),
                        y_rand=random.randint(-5, 5))
