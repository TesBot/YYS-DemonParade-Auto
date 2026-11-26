"""主任务循环：run -> one，串起 设备/视觉/决策/动作。"""
from __future__ import annotations

import logging
import json
import time
import random
from pathlib import Path

from .config import Config
from .device import build_device
from .vision import YOLODetector, TemplateMatcher, OCRBeanReader
from .decision import DecisionEngine
from .action import ActionExecutor
from .navigation import build_navigator

log = logging.getLogger("hyakki")
ROOT = Path(__file__).resolve().parent.parent
LOGICAL_W = 1280   # 截图统一缩放后的逻辑宽度（与 Win32Device.LOGICAL_W 一致）


def _resolve(p, root: Path = ROOT) -> str:
    """配置里的相对路径统一按项目根目录解析。"""
    if not p:
        return ""
    q = Path(str(p))
    return str(q if q.is_absolute() else root / q)


class HyakkiTask:
    def __init__(self, config: Config):
        self.config = config
        self.device = build_device(config)

        tracker_path = _resolve(config.get("models.tracker", ""))
        if not tracker_path or not Path(tracker_path).exists():
            raise FileNotFoundError(
                f"检测模型不存在: {tracker_path}\n"
                "请先放一个 ONNX 到 models/，或用 models/train.py 自训后 export.py 导出"
            )
        self.tracker = YOLODetector(
            tracker_path,
            conf_threshold=float(config.get("models.conf_threshold", 0.6)),
            iou_threshold=float(config.get("models.iou_threshold", 0.7)),
        )
        self.labels = self.tracker.labels

        # 外部标签覆盖：新式神可在 labels.yaml 里改显示名和优先级
        override_path = _resolve(config.get("labels.override_file", ""))
        if override_path:
            n = self.labels.load_overrides(override_path)
            log.info("标签覆盖 %d 条: %s", n, override_path)

        self.rarity_detector = None
        rarity_path = _resolve(config.get("models.rarity", ""))
        if rarity_path and Path(rarity_path).exists():
            self.rarity_detector = YOLODetector(
                rarity_path, conf_threshold=0.5, iou_threshold=0.6)

        self.templates = TemplateMatcher(
            threshold=float(config.get("templates.threshold", 0.85)))
        tdir = _resolve(config.get("templates.dir", ""))
        # 原版 assets.py 的精确 ROI，限定状态模板匹配区域，避免全屏误命中
        TEMPLATE_ROIS = {
            "time_over": (650, 328, 46, 59),
            "bean_0": (129, 642, 28, 36),
            "hfreeze": (1092, 665, 187, 54),
            "limit_time_0": (611, 15, 40, 40),
            "check_run": (95, 598, 92, 45),
        }
        if tdir and Path(tdir).is_dir():
            for f in sorted(Path(tdir).iterdir()):
                if f.suffix.lower() in (".png", ".jpg", ".jpeg"):
                    self.templates.add(f.stem, f, roi=TEMPLATE_ROIS.get(f.stem))

        self.navigator = build_navigator(config, self.device, self.templates, log=log)

        self.beans_reader = OCRBeanReader(
            tuple(config.get("ocr.bean_roi", [119, 645, 45, 29])))
        self.decision = DecisionEngine(
            self.labels,
            countdown_threshold=int(config.get("decision.countdown_threshold", 5)),
        )
        self.action = ActionExecutor(self.device)
        self.limit_count = int(config.get("task.limit_count", 9999))
        self.interval = float(config.get("task.interval", 0.3))
        # 砸中目标后用极短间隔紧密连砸（对齐原版无 sleep 的紧密循环）。
        # 加速4倍下稀有卡停留时间缩短到1/4，固定0.3s sleep 会导致"砸砸停停错过"。
        self.rapid_interval = float(config.get("task.rapid_interval", 0.0))
        # 概率UP砸击时机（可选）：无稀有式神时等 UP 飞到目标位置再砸，让加成覆盖后续稀有
        self.up_timing_enable = bool(config.get("up_timing.enable", True))
        self.up_ratio1 = float(config.get("up_timing.ratio_at_speed1", 0.25))
        self.up_ratio4 = float(config.get("up_timing.ratio_at_speed4", 0.75))
        self.up_speed_source = str(config.get("up_timing.speed_source", "auto")).lower()
        self.up_speed_manual = float(config.get("up_timing.speed_manual", 1.0))
        self._speedhack_backup = ROOT / "output" / "speedhack_backup.json"
        # rounds=完整局数(入口→押注→开始→砸豆→结算→返回)，checks=砸豆检测轮数
        self.stats = {"rounds": 0, "throws": 0, "checks": 0, "by_reason": {}}
        self._clearing = False   # 结尾清场状态：一旦倒计时0触发，持续到豆子耗尽/新局
        self._target_rounds = 0     # 目标局数，0=不限（run 里由 limit_count 注入）
        self._stop_requested = False  # 结算后达成局数目标，请求停止（不再重开下一局）

        # 自动重开配置（对齐原版 run_start 多局循环）
        self.auto_restart = bool(config.get("auto_restart.enable", True))
        self.back_button = tuple(config.get("auto_restart.back_button", [45, 42]))
        self.boss_point = tuple(config.get("auto_restart.boss_point", [257, 454]))
        # 三个鬼王位 ROI（原版 C_HSELECT_1/2/3），按稀有度选最稀有的押注
        self.boss_rois = [tuple(v) for v in config.get(
            "auto_restart.boss_rois",
            [[200, 318, 115, 273], [570, 307, 142, 285], [934, 298, 115, 306]])]
        # 选鬼王策略：reveal=逐个点击揭晓真实式神再挑(准) / predict=一次推理盲猜剪影(快)
        self.boss_strategy = str(config.get("auto_restart.boss_strategy", "reveal")).lower()
        self.boss_reveal_wait = float(config.get("auto_restart.boss_reveal_wait", 0.7))
        self.bean_to_10 = bool(config.get("auto_restart.bean_to_10", True))
        bs = config.get("auto_restart.bean_swipe", [[390, 648], [577, 647]])
        self.bean_swipe = (tuple(bs[0]), tuple(bs[1])) if bs and len(bs) >= 2 else ((390, 648), (577, 647))
        self._bean_adjusted = False   # 每局只拖一次豆条，结算后重置

        # 拟人化延迟（秒）：界面切换不要机械地固定间隔，模拟真人反应时间
        self.nav_delay = tuple(config.get("auto_restart.nav_delay", [1.2, 2.4]))
        # 清场阶段短间隔：倒计时30秒触发后加快砸豆，确保结算前清空豆子
        self.clear_interval = float(config.get("clear.interval", 0.12))

    def _nav_sleep(self, scale: float = 1.0):
        """界面切换后的随机等待，避免过快过整齐像机器。"""
        lo, hi = self.nav_delay
        time.sleep(max(0.0, random.uniform(lo, hi) * scale))

    # 鬼王位稀有度：用 rarity 模型的"初始-*"类别。ur>ssr>sp>sr>r>n。
    # 原版 _select_best_boss 黑盒：按 boss1→2→3 选第一个稀有的（ur/ssr/sp/sr），
    # 稀有度高低不影响先后；全是非稀有(r/n)时按置信度取最高（用户要求：剪影也按匹配置信度选）。
    BOSS_RARITY_RANK = {
        "初始-ur": 5, "初始-ssr": 4, "初始-sp": 3, "初始-sr": 2,
        "初始-r": 1, "初始-n": 0,
    }

    # tracker 识别的揭晓式神名前缀 -> 稀有度排序（用于 reveal 策略）
    TRACKER_RARITY_RANK = {"ur-": 5, "ssr-": 4, "sp-": 3, "sr-": 2, "r-": 1, "n-": 0}

    @staticmethod
    def _tracker_rank(name):
        for k, v in HyakkiTask.TRACKER_RARITY_RANK.items():
            if name and name.startswith(k):
                return v
        return -1

    def _reveal_and_pick_boss(self):
        """逐个点击揭晓三个鬼王的真实式神，用 tracker 识别稀有度，
        最后再点一次最稀有的那个完成押注。返回 (x,y,描述)。
        剪影看不出稀有度，只有点击揭晓后才能准确识别（实地验证）。"""
        t0 = time.perf_counter()
        results = {}  # idx -> (rank, conf, name)
        for i, (rx, ry, rw, rh) in enumerate(self.boss_rois):
            bx, by = rx + rw // 2, ry + rh // 2
            self.device.click_human(bx, by)      # 点击揭晓该位
            time.sleep(self.boss_reveal_wait)     # 等揭晓动画
            img = self.device.screenshot()
            dets = self.tracker.detect_raw(img)
            # 揭晓的式神立绘出现在该位上方，取该位附近的检测
            near = [d for d in dets if abs(d.cx - bx) < 130 and 200 < d.cy < 520]
            valid = [(self._tracker_rank(d.name), d.conf, d.name) for d in near]
            valid = [v for v in valid if v[0] >= 0]
            best = max(valid, key=lambda v: (v[0], v[1])) if valid else (-1, 0, "未识别")
            results[i] = best
            log.info("  鬼王%d 揭晓: %s", i + 1, best[2])
        # 选最稀有的位（rank 优先，其次 conf）
        best_i = max(results, key=lambda i: (results[i][0], results[i][1]))
        rx, ry, rw, rh = self.boss_rois[best_i]
        bx, by = rx + rw // 2, ry + rh // 2
        # 最后再点一次，让押注停在选中的鬼王上
        self.device.click_human(bx, by)
        elapsed = (time.perf_counter() - t0) * 1000
        log.info("挑中鬼王%d %s（逐个揭晓耗时 %.0fms）",
                 best_i + 1, results[best_i][2], elapsed)
        return bx, by, f"鬼王{best_i + 1}-{results[best_i][2]}"

    def _select_boss_point(self, img):
        """用 rarity 模型检测三个鬼王剪影，选稀有度最高、置信度最高的押注。
        返回 (点击坐标x,y, 描述)。"""
        per_boss = []  # [(rank, conf, x, y, name), ...] 每位取最优检测
        # 只做一次全图推理（多名推理很慢，避免拖慢循环）
        rdets = self.rarity_detector.detect_raw(img) if self.rarity_detector is not None else []
        for (rx, ry, rw, rh) in self.boss_rois:
            cx, cy = rx + rw / 2, ry + rh / 2
            best_here = None
            for d in rdets:
                if not (rx <= d.cx <= rx + rw and ry <= d.cy <= ry + rh):
                    continue
                name = d.name or self.rarity_detector.labels.name(d.cls)
                rank = self.BOSS_RARITY_RANK.get(name, -1)
                if rank < 0:
                    continue
                cand = (rank, d.conf, int(cx), int(cy), name)
                if best_here is None or cand[:2] > best_here[:2]:
                    best_here = cand
            per_boss.append(best_here)
        # 在所有有检测的鬼王位里选 (rank, conf) 最大的
        valid = [b for b in per_boss if b is not None]
        if not valid:
            bx, by = self.boss_point
            return bx, by, f"默认boss1@{self.boss_point}"
        best = max(valid, key=lambda b: (b[0], b[1]))
        return best[2], best[3], f"{best[4]}({best[0]}级,conf={best[1]:.2f})"

    # ---------- 状态识别 ----------
    def _state(self, img):
        # 原版 self.has_prob_up 由 I_HAS_PROB_UP 模板(hya/has_prob_up.png)判定，
        # 是决策的唯一开关。这里用同名模板；模板缺失时恒 False（等价原版无UP分支）。
        has_up = self.templates.appear(img, "has_prob_up")
        has_buff = self.templates.appear(img, "buff_up")
        beans = self.beans_reader.read(img)
        # 原版 one() 的结束条件：appear([I_BEAN_0, I_TIME_OVER, I_HFREEZE])
        # 任一出现 => 本轮不砸（黑盒 probe_one_states2.py 实测 do_action=0）
        ended = (self.templates.appear(img, "bean_0")
                 or self.templates.appear(img, "time_over")
                 or self.templates.appear(img, "hfreeze"))
        return has_up, has_buff, beans, ended

    # ---------- 概率UP砸击时机 ----------
    def _current_speed(self) -> float:
        """当前整体变速倍率：auto=读加速备份(applied_speed/speed)，没开加速=1.0。"""
        if self.up_speed_source == "manual":
            return self.up_speed_manual
        try:
            if self._speedhack_backup.exists():
                data = json.loads(self._speedhack_backup.read_text(encoding="utf-8"))
                if data.get("applied_speed") and float(data.get("speed", 1)) > 0:
                    return float(data["speed"])
        except Exception:
            pass
        return 1.0

    def _up_target_x(self) -> int:
        """UP 放行砸击的 x 阈值（逻辑坐标，宽1280）。
        倍率线性插值：1x→ratio1(0.25→x320)，4x→ratio4(0.75→x960)，越高倍越靠右(越早砸)。"""
        speed = self._current_speed()
        t = (speed - 1.0) / 3.0
        t = max(0.0, min(1.0, t))  # clamp 到 1x~4x 区间，避免极端倍率越界
        ratio = self.up_ratio1 + (self.up_ratio4 - self.up_ratio1) * t
        return int(LOGICAL_W * ratio)

    def _gate_up(self, dets: list, has_up_icon: bool = False):
        """无稀有式神时，等 UP 飞到目标位置再砸；有稀有则放行（先砸UP再砸稀有）。
        返回 (过滤后的dets, 是否被拦下)。只临时过滤 178，不改决策引擎本身。

        放行条件（满足任一即放行，不拦）：
          - 玩家已处于UP状态(has_up_icon) —— 已有加成，没有理由再等
          - 清场中 / 门控关闭
          - 场上有 ssr/sp/ur 稀有式神
          - UP已飞过目标x（cx <= 阈值）
        """
        if not self.up_timing_enable or self._clearing:
            return dets, False
        ups = [d for d in dets if d.cls == self.decision.UP_BUFF_CLS]
        if not ups:
            return dets, False

        # 放行条件（任一满足即不拦截）：
        #   玩家已处于UP状态 / 场上有 ssr/sp/ur 稀有 / UP已飞过目标x
        if has_up_icon:
            return dets, False
        has_rare = any(self.decision._rarity_of(d, self.labels) is not None
                       for d in dets)
        if has_rare:
            return dets, False
        up = ups[0]  # 原版取第一个178
        if up.cx <= self._up_target_x():
            return dets, False

        # 无稀有、无UP状态、UP还没到位 -> 拦下（过滤178，决策空转等待）
        return [d for d in dets if d.cls != self.decision.UP_BUFF_CLS], True

    # ---------- 界面状态机：确保处于砸豆局内 ----------
    def _match(self, name):
        if name not in self.templates.templates:
            return None
        return self.templates.match(self.device.screenshot(), name)

    def _click_center(self, hit):
        if not hit:
            return
        _c, (x, y), w, h = hit
        self.device.click_human(x + w // 2, y + h // 2)

    def _wait_gone(self, name, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._match(name) is None:
                return True
            time.sleep(0.3)
        return False

    def in_game(self, img=None) -> bool:
        """是否在砸豆局内：check_run 模板命中，或局内元素出现。"""
        if img is None:
            img = self.device.screenshot()
        # check_run 是原版 I_CHECK_RUN（train_check_run.png）判断在百鬼局内
        if self.templates.match(img, "check_run"):
            return True
        # 兜底：局内常见元素（豆数/结束条件/UP 图标之一出现即认为在局内）
        if (self.templates.appear(img, "bean_0")
                or self.templates.appear(img, "time_over")
                or self.templates.appear(img, "has_prob_up")
                or self.templates.appear(img, "bean10")
                or self.templates.appear(img, "bean05")):
            return True
        return False

    def _adjust_bean(self):
        """进局后把砸豆数量从 0.5 拖到 10（原版 bean_05to10）。"""
        if not self.bean_to_10 or self._bean_adjusted:
            return
        img = self.device.screenshot()
        # 已经是 10 豆则不必拖
        if self.templates.match(img, "bean10"):
            self._bean_adjusted = True
            log.info("豆量已是 10，跳过拖动")
            return
        (x1, y1), (x2, y2) = self.bean_swipe
        try:
            self.device.swipe(x1, y1, x2, y2, duration_ms=400)
            self._bean_adjusted = True
            log.info("豆量 0.5 -> 10（拖动 %s->%s）", (x1, y1), (x2, y2))
        except Exception as e:
            log.warning("豆量拖动失败: %s", e)

    def ensure_in_game(self) -> bool:
        """检测界面状态，必要时自动走 结算->返回->入口->押注->开始 重开。
        返回 True 表示当前处于（或已成功进入）砸豆局内。"""
        if not self.auto_restart:
            return True
        img = self.device.screenshot()
        if img is None:
            return False

        # 已在局内：确保豆量调到 10
        if self.in_game(img):
            self._adjust_bean()
            return True

        # 结算画面 -> 点左上角返回
        hend = self.templates.match(img, "hend")
        if hend:
            # 已玩够目标局数：本局已结算，直接请求停止，不再点返回重开下一局。
            # 这样"设 2 局"= 完整玩完 2 局（含结算）后停，而不是第 2 局刚进入就退出。
            if self._target_rounds and self.stats["rounds"] >= self._target_rounds:
                log.info("已完成 %d 局，本局结算后停止（不再开下一局）", self.stats["rounds"])
                self._stop_requested = True
                return False
            self._bean_adjusted = False  # 新局重置豆量标记
            log.info("检测到结算画面，点返回键 %s", self.back_button)
            self._nav_sleep(0.6)   # 结算后先看一眼结果再点
            self.device.click_human(*self.back_button)
            self._nav_sleep()
            return False

        # 活动入口 -> 点"进入"
        haccess = self.templates.match(img, "haccess")
        if haccess:
            log.info("检测到活动入口，点『进入』")
            self._nav_sleep(0.5)
            self._click_center(haccess)
            # 等入口界面消失，避免动画期间重复点击（原版 appear_then_click 语义）
            self._wait_gone("haccess", timeout=8.0)
            self._nav_sleep(0.5)
            return False

        # 选鬼王界面 -> 先押注 boss1（押注与点开始拆成两次调用，间隔稳定动画）
        hstart = self.templates.match(img, "hstart")
        if hstart:
            if not self.templates.match(img, "hselected"):
                self._nav_sleep(0.5)   # 进选鬼王界面后先停顿观察
                if self.boss_strategy == "reveal":
                    # 逐个点击揭晓真实式神 → 识别 → 最后点选最稀有的（内部已完成点击）
                    bx, by, desc = self._reveal_and_pick_boss()
                    log.info("押注鬼王 %s @(%s,%s)", desc, bx, by)
                else:
                    # 一次推理盲猜剪影（快）
                    bx, by, desc = self._select_boss_point(img)
                    log.info("押注鬼王 %s @(%s,%s)", desc, bx, by)
                    self.device.click_human(bx, by)
                self._nav_sleep()
                return False   # 下次调用再确认押注稳定后点开始
            # 已押注 -> 点开始（真人会犹豫一下再点）
            log.info("点『开始』")
            self._nav_sleep(0.8)
            self._click_center(hstart)
            ok = self._wait_gone("hstart", timeout=15.0)
            if ok:
                self._bean_adjusted = False
                self._clearing = False   # 新局重置结尾清场状态
                self.stats["rounds"] += 1  # 完整一局计数
                log.info("=== 第 %d 局开始 ===", self.stats["rounds"])
                self._nav_sleep(0.7)
                # 新进局后把豆量拖到10（原版 bean_05to10）
                self._adjust_bean()
                return True
            log.warning("点开始后未进局（hstart 未消失）")
            return False

        # 其它界面（庭院/加载中）：短暂等待
        return False

    # ---------- 单轮 ----------
    def one(self, verbose: bool = False) -> bool:
        img = self.device.screenshot()
        if img is None:
            log.warning("截图失败")
            time.sleep(self.interval)
            return False

        dets = self.tracker.detect_raw(img)
        has_up, has_buff, beans, ended = self._state(img)

        # 逐目标检测详情只在显式 verbose 时输出，且降级为 DEBUG，
        # 正常 INFO 模式（menu.bat [6]）只显示关键决策日志，不刷屏。
        if verbose:
            log.debug("检测=%d 目标, UP=%s, 豆=%s, 结束=%s",
                      len(dets), has_up, beans, ended)
            for d in sorted(dets, key=lambda x: -x.conf):
                log.debug("   cls=%d conf=%.2f @(%d,%d) %s",
                          d.cls, d.conf, d.cx, d.cy, d.name)

        # 对齐原版：豆子耗尽/时间到/冻结时不砸，仅空转等待下一轮
        if ended:
            time.sleep(self.interval)
            return False

        # 结尾清场：I_LIMIT_TIME_0(倒计时"0"，ROI 顶部中央)。一旦触发就保持
        # _clearing=True，持续按稀有度清 SR/N 直到豆子耗尽/新局，避免"0"只显示
        # 一瞬间导致清场半途而废（用户反馈的"没清完豆子"）。
        if self.templates.appear(img, "limit_time_0"):
            self._clearing = True
        # 概率UP砸击时机：无稀有式神时等UP飞到目标位置再砸（临时过滤178让决策空转），
        # 有稀有/清场时放行，完全走原版决策。不改决策引擎本身。
        dets, _up_held = self._gate_up(dets, has_up_icon=has_up)
        decision = self.decision.decide(
            dets, has_prob_up_icon=has_up,
            player_has_up_buff=has_buff, beans=beans,
            limit_time_zero=self._clearing)

        hit = decision.target is not None
        if hit:
            self.action.throw(decision)
            self.stats["throws"] += 1
            r = decision.reason
            self.stats["by_reason"][r] = self.stats["by_reason"].get(r, 0) + 1
            # 分发包日志精简：只打印稀有目标 SSR/SP/UR，SR/N/BUFF 静默砸不刷屏
            name = self.labels.name(decision.target.cls)
            if name.strip().lower().startswith(("ssr", "sp", "ur")):
                log.info("砸 %s conf=%.2f @(%d,%d) reason=%s",
                         name, decision.target.conf,
                         decision.target.cx, decision.target.cy, r)
        # 砸中后紧密连砸（对齐原版无 sleep 的循环），加速下才不会漏掉稀有卡；
        # 清场用 clear_interval；没砸中才用常规 interval 空转轮询。
        if hit:
            time.sleep(self.clear_interval if self._clearing else self.rapid_interval)
        else:
            time.sleep(self.interval)
        return hit

    def run(self, verbose: bool = False, deadline: float = 0):
        log.info("任务启动 | feature_num=%d | %s",
                 self.tracker.feature_num, self.labels.summary())
        if self.auto_restart:
            log.info("自动重开已启用：结算→返回→入口→押注→开始→砸豆，循环往复")
        else:
            log.info("自动重开关闭：只做单次导航后砸豆")
        log.info("循环已开始，Ctrl+C 停止")
        # limit_count = 完整局数上限（默认9999=不限）。局数在结算后判定，
        # 保证"设 N 局"= 完整玩完 N 局（含第 N 局结算）才停，不会第 N 局刚进就退出。
        self._target_rounds = self.limit_count if self.limit_count < 9999 else 0
        self._stop_requested = False
        try:
            while not self._stop_requested:
                if deadline and time.time() >= deadline:
                    log.info("达到设定时长，自动停止")
                    break
                # 每轮先确保局内；结算后自动重开下一局（达成局数则 ensure_in_game 内置停止）
                if not self.ensure_in_game():
                    if self._stop_requested:
                        break
                    time.sleep(self.interval)
                    continue
                self.one(verbose=verbose)
                self.stats["checks"] += 1
        except KeyboardInterrupt:
            log.info("用户中断")
        finally:
            self.device.close()
            # 结束统计用可读文本，不打印 dict
            reasons = "、".join(f"{k} {v}次" for k, v in self.stats["by_reason"].items()) or "无"
            log.info("任务结束：共 %d 局，砸豆 %d 次（%s）",
                     self.stats["rounds"], self.stats["throws"], reasons)
