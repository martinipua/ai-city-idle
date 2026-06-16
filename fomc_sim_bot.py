#!/usr/bin/env python3
"""
FOMC 反应型日内策略 —— 模拟盘自动执行机器人 (SIMULATE ONLY)

模型: 不赌方向，赌反应。以 FOMC 声明发布为催化剂，构建 14:00-14:05 ET
开盘区间(Opening Range)，在区间被有效突破时顺势进场，发布会前强制收紧/平仓。

安全设计:
  - 硬锁 TrdEnv.SIMULATE，拒绝实盘。
  - 默认 DRY_RUN=True：只打印决策，不真正下单。确认逻辑无误后再设 False。
  - 单笔风险 / 当日最大回撤 / 发布会前强平 三道风控。

未在真实 OpenD 上测试过。第一次务必 DRY_RUN 跑一遍，人工核对决策日志。
"""
import os
import time
import datetime as dt
from zoneinfo import ZoneInfo

from futu import (
    OpenQuoteContext, OpenSecTradeContext,
    TrdEnv, TrdMarket, TrdSide, OrderType, SecurityFirm,
    SubType, RET_OK,
)

# ============================ 配置 ============================
HOST = os.getenv("FUTU_OPEND_HOST", "127.0.0.1")
PORT = int(os.getenv("FUTU_OPEND_PORT", "11111"))
ET   = ZoneInfo("America/New_York")

WATCHLIST   = ["US.QQQ", "US.SPY"]   # 主用流动性最好的 ETF
DRY_RUN     = True                   # ★ 先 True 跑一遍核对，再改 False 真正模拟下单
ALLOW_SHORT = False                  # 模拟账户做空可能受限；默认只做上破做多

RISK_PCT          = 0.005            # 单笔风险 = 模拟本金 0.5%
MAX_DAILY_LOSS    = 0.02             # 当日最大回撤 2%，触及停手
TARGET_R          = 1.5             # 止盈 = 1.5R
POLL_SECONDS      = 5                # 轮询间隔

# 关键时间 (美东 ET) —— 按当次会议实际公布时间核对后再改
OR_START   = dt.time(14, 0)          # 声明发布、开盘区间起点
OR_END     = dt.time(14, 5)          # 开盘区间终点
FLAT_TIME  = dt.time(14, 28)         # 发布会前强制平仓/保本
EOD_TIME   = dt.time(15, 55)         # 收盘前清场
# =============================================================


def log(msg):
    print(f"[{dt.datetime.now(ET):%H:%M:%S}] {msg}", flush=True)


def now_et():
    return dt.datetime.now(ET)


class Bot:
    def __init__(self):
        self.q = OpenQuoteContext(host=HOST, port=PORT)
        self.t = OpenSecTradeContext(
            filter_trdmarket=TrdMarket.US, host=HOST, port=PORT,
            security_firm=SecurityFirm.FUTUSECURITIES,
        )
        self.trd_env = TrdEnv.SIMULATE          # 硬锁，不接受实盘
        assert self.trd_env == TrdEnv.SIMULATE, "本机器人仅允许模拟盘"
        self.acc_id = self._pick_sim_account()
        self.start_equity = self._equity()
        self.realized = 0.0
        self.ranges = {}                         # code -> (hi, lo)
        self.positions = {}                      # code -> dict(side, qty, stop, target)
        log(f"模拟账户 acc_id={self.acc_id} 初始权益={self.start_equity:.2f}")

    def _pick_sim_account(self):
        ret, data = self.t.get_acc_list()
        if ret != RET_OK:
            raise RuntimeError(f"get_acc_list 失败: {data}")
        sims = data[data["trd_env"] == "SIMULATE"]
        if sims.empty:
            raise RuntimeError("未找到模拟账户")
        return int(sims.iloc[0]["acc_id"])

    def _equity(self):
        ret, data = self.t.accinfo_query(
            trd_env=self.trd_env, acc_id=self.acc_id, refresh_cache=True)
        if ret != RET_OK:
            log(f"accinfo_query 失败: {data}")
            return self.start_equity if hasattr(self, "start_equity") else 0.0
        return float(data.iloc[0]["total_assets"])

    def _last_price(self, code):
        ret, data = self.q.get_market_snapshot([code])
        if ret != RET_OK or data.empty:
            return None
        return float(data.iloc[0]["last_price"])

    def build_opening_range(self):
        """用 14:00-14:05 的 1 分钟 K 线确定开盘区间高低点。"""
        for code in WATCHLIST:
            self.q.subscribe([code], [SubType.K_1M], subscribe_push=False)
        log("等待开盘区间形成 (14:00-14:05 ET)...")
        while now_et().time() < OR_END:
            time.sleep(POLL_SECONDS)
        for code in WATCHLIST:
            ret, kl = self.q.get_cur_kline(code, 10, SubType.K_1M)
            if ret != RET_OK or kl.empty:
                log(f"{code} 无法获取开盘区间 K 线，跳过"); continue
            window = kl.tail(5)
            hi, lo = float(window["high"].max()), float(window["low"].min())
            self.ranges[code] = (hi, lo)
            log(f"{code} 开盘区间: 高={hi:.2f} 低={lo:.2f}")

    def _size(self, entry, stop):
        risk_cash = self._equity() * RISK_PCT
        per_share = abs(entry - stop)
        if per_share <= 0:
            return 0
        return max(int(risk_cash / per_share), 0)

    def _place(self, code, side, qty, price):
        if qty <= 0:
            log(f"{code} 计算手数为 0，跳过"); return
        tag = "[DRY_RUN] " if DRY_RUN else ""
        log(f"{tag}下单 {side} {qty} {code} @ {price:.2f} (SIMULATE)")
        if DRY_RUN:
            return
        ret, data = self.t.place_order(
            price=price, qty=qty, code=code, trd_side=side,
            order_type=OrderType.NORMAL, trd_env=self.trd_env, acc_id=self.acc_id)
        log(f"   -> {'OK' if ret == RET_OK else 'ERR'}: "
            f"{data if ret != RET_OK else data.iloc[0]['order_id']}")

    def check_breakout(self, code):
        if code in self.positions or code not in self.ranges:
            return
        hi, lo = self.ranges[code]
        px = self._last_price(code)
        if px is None:
            return
        if px > hi:                                  # 上破做多
            stop = lo
            qty = self._size(px, stop)
            self._place(code, TrdSide.BUY, qty, px)
            self.positions[code] = dict(side="LONG", qty=qty, entry=px,
                                        stop=stop, target=px + TARGET_R * (px - stop))
        elif px < lo and ALLOW_SHORT:                # 下破做空(默认关闭)
            stop = hi
            qty = self._size(px, stop)
            self._place(code, TrdSide.SELL, qty, px)
            self.positions[code] = dict(side="SHORT", qty=qty, entry=px,
                                        stop=stop, target=px - TARGET_R * (stop - px))

    def manage(self, code):
        pos = self.positions.get(code)
        if not pos:
            return
        px = self._last_price(code)
        if px is None:
            return
        hit_stop = (pos["side"] == "LONG" and px <= pos["stop"]) or \
                   (pos["side"] == "SHORT" and px >= pos["stop"])
        hit_tgt  = (pos["side"] == "LONG" and px >= pos["target"]) or \
                   (pos["side"] == "SHORT" and px <= pos["target"])
        if hit_stop or hit_tgt:
            self._exit(code, px, "止损" if hit_stop else "止盈")

    def _exit(self, code, px, reason):
        pos = self.positions.pop(code)
        close_side = TrdSide.SELL if pos["side"] == "LONG" else TrdSide.BUY
        self._place(code, close_side, pos["qty"], px)
        pnl = (px - pos["entry"]) * pos["qty"] * (1 if pos["side"] == "LONG" else -1)
        self.realized += pnl
        log(f"{code} 平仓({reason}) 盈亏={pnl:.2f} 当日累计={self.realized:.2f}")

    def flat_all(self, reason):
        for code in list(self.positions):
            px = self._last_price(code) or self.positions[code]["entry"]
            self._exit(code, px, reason)

    def daily_loss_breached(self):
        return self.realized <= -abs(self.start_equity * MAX_DAILY_LOSS)

    def run(self):
        self.build_opening_range()
        log("进入交易循环")
        while True:
            t = now_et().time()
            if t >= EOD_TIME:
                self.flat_all("收盘清场"); break
            if t >= FLAT_TIME:
                self.flat_all("发布会前强平");
                log("发布会前已清场，停止开新仓"); break
            if self.daily_loss_breached():
                self.flat_all("触及当日最大回撤");
                log("当日回撤上限触发，停手"); break
            for code in WATCHLIST:
                self.check_breakout(code)
                self.manage(code)
            time.sleep(POLL_SECONDS)
        self.close()

    def close(self):
        try:
            self.q.close(); self.t.close()
        except Exception:
            pass
        log(f"结束。当日已实现盈亏={self.realized:.2f}")


if __name__ == "__main__":
    Bot().run()
