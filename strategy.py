#!/usr/bin/env python3
"""
国际黄金 (XAU/USD) 买卖点策略模块 (V2.0)

V2.0 核心改进：
1. 活跃交易时段采用标准 open_ts + Europe/London & America/New_York 时区，自动适配夏冬令时，
   消除国内收盘时间标注导致的 1 小时偏移问题。
2. 慢线趋势斜率改为按 ATR 归一化 (无量纲)，避免绝对美元阈值在 15m / 1h / 1d 上含义失真。
3. 支持无未来函数的高周期 (4H/1D) 多周期共振过滤 (仅读取已收盘的高周期 K 线)。
4. 支持关闭固定止盈上限 (tp_atr_mult=0) 及可选的分批止盈 (partial_tp_r)，释放趋势肥尾收益。
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional
from zoneinfo import ZoneInfo

CST = timezone(timedelta(hours=8))
TZ_LONDON = ZoneInfo("Europe/London")
TZ_NY = ZoneInfo("America/New_York")


@dataclass
class StrategyConfig:
    # 策略模式: 'trend_breakout' (伦敦金4H主力) | 'jicunjin_1d' (银行积存金1D牛熊长拿) | 'combo' | 'trend_pullback'
    mode: str = "trend_breakout"

    # 趋势均线参数
    ema_fast: int = 34
    ema_slow: int = 120
    dca_ema_period: int = 20           # 积存金牛市回踩零费率加仓提示参考快线 (EMA20)
    jicunjin_buffer_pct: float = 1.0   # 积存金牛熊分界线防抖缓冲带 (% ，上下各 1% 消灭隔日假金叉/死叉)
    slope_lookback: int = 3
    slope_min_atr: float = 0.0         # 归一化慢线斜率下限: (EMA_slow[t]-EMA_slow[t-3])/ATR >= 0.0

    # 突破通道与震荡过滤参数
    donchian_period: int = 20          # 突破前 N 根 K 线极值 (不含当前 K 线)
    er_period: int = 14                # Kaufman 效率系数周期
    er_min: float = 0.22               # 最小趋势效率 (过滤横盘震荡)

    # 回踩策略参数 (已收紧，仅在 mode 包含 pullback 时启用)
    rsi_period: int = 14
    pullback_rsi_long_max: float = 52.0
    pullback_rsi_long_min: float = 35.0
    pullback_rsi_short_min: float = 48.0
    pullback_rsi_short_max: float = 65.0
    pullback_ema_dist_atr: float = 0.50  # 收紧回踩距离，避免贴近快线随便触发

    # 动态风控与止盈止损参数 (基于 ATR 自适应波动率)
    atr_period: int = 14
    sl_atr_mult: float = 3.0           # V3风险效率前沿最优：宽初损 3.0×ATR 抗洗盘 (23.6年DD -5.1%, Calmar 0.81)
    breakeven_trigger_atr: float = 1.6 # 浮盈达 1.6 * ATR 后，止损推至保本微利位 (0表示不启用保本)
    trail_start_atr: float = 1.6       # 独立控制吊灯移动止盈的启动浮盈阈值 (× ATR，与保本彻底解耦)
    trailing_atr_mult: float = 2.0     # V3风险效率前沿最优：紧吊灯 2.0×ATR 锁利润 (t=5.03, PF=2.08, DSR=91.3%)
    tp_atr_mult: float = 0.0           # 固定止盈上限 (0=不封顶纯吊灯)
    partial_tp_r: float = 0.0          # 分批止盈触发 R 倍数 (例如 2.0 表示浮盈 2R 先平仓一半，0关闭)
    partial_tp_frac: float = 0.5       # 分批止盈平仓比例

    # 交易时段、大周期共振与方向控制
    session_filter: bool = False       # 4H波段主力默认关闭；15m/1h日内开启自动夏冬令时活跃盘过滤
    mtf_filter: bool = False           # 默认关闭 1D 日线大周期过滤 (4H+sl3.0/tr2.0无1D：23.6年+157.2%, DD-5.8%, Calmar 0.71, t=4.78)
    mtf_strict: bool = False           # True: 大周期必须同向; False: 大周期不能反向
    allow_long: bool = True
    allow_short: bool = False          # 4H波段仅做多配置

    # 模拟账户与交易成本参数
    initial_capital: float = 10000.0
    risk_per_trade_pct: float = 1.0    # 单笔最大初始亏损占比 (1% = $100，用于伦敦金ATR定仓)
    max_leverage: float = 5.0
    max_position_alloc_pct: float = 100.0  # 积存金模式最大持金仓位上限 (100%=进取满仓 / 65%=稳健平衡 / 45%=低波防守)
    spread_slippage_usd: float = 0.45  # 双边点差 + 滑点成本 ($/盎司，仅在非真实Bid/Ask且非百分比费率模式下生效)
    buy_fee_pct: float = 0.0           # 非对称买入费率 (% 成交额，银行积存金填 0.0)
    sell_fee_pct: float = 0.0          # 非对称卖出费率 (% 卖出总额，银行积存金填 0.5)
    swap_usd_per_oz_day: float = 0.0   # 兼容旧参数：固定美元隔夜息 ($/盎司/天)
    funding_rate_long_pct: float = 0.0   # 多头年化融资费率 (% 年化，正数=扣费，如CFD填5.0；现货/ETF填0.0)
    funding_rate_short_pct: float = 0.0  # 空头年化融资费率 (% 年化，负数=利息收入，如CFD空头填-2.0)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ========================= 基础技术指标计算 =========================

def calc_ema(values: List[float], period: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(values)
    if len(values) < period or period <= 0:
        return out
    k = 2.0 / (period + 1.0)
    sma = sum(values[:period]) / period
    out[period - 1] = sma
    prev = sma
    for i in range(period, len(values)):
        val = values[i] * k + prev * (1.0 - k)
        out[i] = val
        prev = val
    return out


def calc_atr(bars: List[Dict[str, Any]], period: int = 14) -> List[Optional[float]]:
    n = len(bars)
    out: List[Optional[float]] = [None] * n
    if n < period + 1:
        return out
    trs: List[float] = [bars[0]["high"] - bars[0]["low"]]
    for i in range(1, n):
        h, l, pc = bars[i]["high"], bars[i]["low"], bars[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    first_atr = sum(trs[1 : period + 1]) / period
    out[period] = first_atr
    prev = first_atr
    for i in range(period + 1, n):
        curr = (prev * (period - 1) + trs[i]) / period
        out[i] = curr
        prev = curr
    return out


def calc_rsi(closes: List[float], period: int = 14) -> List[Optional[float]]:
    n = len(closes)
    out: List[Optional[float]] = [None] * n
    if n < period + 1:
        return out
    gains = [max(closes[i] - closes[i - 1], 0.0) for i in range(1, period + 1)]
    losses = [max(closes[i - 1] - closes[i], 0.0) for i in range(1, period + 1)]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    out[period] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    for i in range(period + 1, n):
        diff = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(diff, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-diff, 0.0)) / period
        out[i] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    return out


def calc_efficiency_ratio(closes: List[float], period: int = 14) -> List[Optional[float]]:
    n = len(closes)
    out: List[Optional[float]] = [None] * n
    if n <= period:
        return out
    for i in range(period, n):
        net_change = abs(closes[i] - closes[i - period])
        volatility = sum(abs(closes[j] - closes[j - 1]) for j in range(i - period + 1, i + 1))
        out[i] = (net_change / volatility) if volatility > 1e-9 else 0.0
    return out


def calc_donchian_prev(bars: List[Dict[str, Any]], period: int = 20) -> tuple[List[Optional[float]], List[Optional[float]]]:
    """严格取【不含当前 K 线】的前 N 根极值，杜绝未来函数"""
    n = len(bars)
    upper: List[Optional[float]] = [None] * n
    lower: List[Optional[float]] = [None] * n
    for i in range(period, n):
        window = bars[i - period : i]
        upper[i] = max(b["high"] for b in window)
        lower[i] = min(b["low"] for b in window)
    return upper, lower


def is_in_active_session(open_ts: int, cfg: StrategyConfig) -> bool:
    """
    基于 K 线真实开盘时间戳 (open_ts) + 伦敦/纽约时区自动处理夏冬令时：
    覆盖伦敦早盘预热 (London >= 06:00) 至 纽约午盘前 (NY < 13:00)：
    - 冬令时 = 北京时间 14:00 ~ 次日 02:00
    - 夏令时 = 北京时间 13:00 ~ 次日 01:00
    """
    if not cfg.session_filter:
        return True
    dt_utc = datetime.fromtimestamp(open_ts, tz=timezone.utc)
    if dt_utc.weekday() >= 5:  # 周六、周日国际现货黄金休市，过滤 7×24 锚定币周末低流动性段
        return False
    lon_h = dt_utc.astimezone(TZ_LONDON).hour
    ny_h = dt_utc.astimezone(TZ_NY).hour
    return lon_h >= 6 and ny_h < 13


def compute_regime_series(bars: List[Dict[str, Any]], cfg: StrategyConfig) -> List[str]:
    """独立计算任意周期 K 线的多空状态序列 (用于单周期或高周期 MTF 过滤)"""
    closes = [b["close"] for b in bars]
    ema_fast = calc_ema(closes, cfg.ema_fast)
    ema_slow = calc_ema(closes, cfg.ema_slow)
    atr = calc_atr(bars, cfg.atr_period)
    lb = cfg.slope_lookback

    regimes: List[str] = []
    for i, b in enumerate(bars):
        ef, es, at = ema_fast[i], ema_slow[i], atr[i]
        reg = "neutral"
        if ef is not None and es is not None and at and at > 0 and i >= lb and ema_slow[i - lb] is not None:
            slope_norm = (es - ema_slow[i - lb]) / at
            if b["close"] > es and ef > es and slope_norm >= cfg.slope_min_atr:
                reg = "bull"
            elif b["close"] < es and ef < es and slope_norm <= -cfg.slope_min_atr:
                reg = "bear"
        regimes.append(reg)
    return regimes


def _align_htf_regimes(
    ltf_bars: List[Dict[str, Any]],
    htf_bars: Optional[List[Dict[str, Any]]],
    cfg: StrategyConfig,
) -> List[Optional[str]]:
    """
    无未来函数多周期对齐：
    对每根低周期 K 线，只查找【close_ts <= 当前低周期 close_ts】的最新一根已收盘高周期 K 线状态。
    """
    if not htf_bars:
        return [None] * len(ltf_bars)
    htf_regimes = compute_regime_series(htf_bars, cfg)
    aligned: List[Optional[str]] = []
    j = -1
    m = len(htf_bars)
    for b in ltf_bars:
        ltf_close = int(b.get("close_ts", b["timestamp"]))
        while j + 1 < m and int(htf_bars[j + 1].get("close_ts", htf_bars[j + 1]["timestamp"])) <= ltf_close:
            j += 1
        aligned.append(htf_regimes[j] if j >= 0 else None)
    return aligned


# ========================= 策略指标与信号标注 =========================

def enrich_indicators_and_signals(
    bars: List[Dict[str, Any]],
    cfg: StrategyConfig,
    htf_bars: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    closes = [b["close"] for b in bars]
    ema_fast = calc_ema(closes, cfg.ema_fast)
    ema_slow = calc_ema(closes, cfg.ema_slow)
    ema_dca = calc_ema(closes, cfg.dca_ema_period)
    atr = calc_atr(bars, cfg.atr_period)
    rsi = calc_rsi(closes, cfg.rsi_period)
    er = calc_efficiency_ratio(closes, cfg.er_period)
    dc_upper, dc_lower = calc_donchian_prev(bars, cfg.donchian_period)
    regimes = compute_regime_series(bars, cfg)
    htf_aligned = _align_htf_regimes(bars, htf_bars, cfg) if cfg.mtf_filter else [None] * len(bars)

    enriched: List[Dict[str, Any]] = []
    last_dca_idx = -999
    for i, b in enumerate(bars):
        row = dict(b)
        ef, es, edca, at, rs, er_val, du, dl = (
            ema_fast[i], ema_slow[i], ema_dca[i], atr[i], rsi[i], er[i], dc_upper[i], dc_lower[i]
        )
        row["ema_fast"] = round(ef, 2) if ef is not None else None
        row["ema_slow"] = round(es, 2) if es is not None else None
        row["ema_dca"] = round(edca, 2) if edca is not None else None
        row["atr"] = round(at, 2) if at is not None else None
        row["rsi"] = round(rs, 1) if rs is not None else None
        row["er"] = round(er_val, 3) if er_val is not None else None
        row["dc_upper"] = round(du, 2) if du is not None else None
        row["dc_lower"] = round(dl, 2) if dl is not None else None
        row["regime"] = regimes[i]
        row["htf_regime"] = htf_aligned[i]
        row["dca_hint"] = False

        dir_signal = 0
        signal_tag = ""
        signal_reason = ""

        ready = all(v is not None for v in (ef, es, at, rs, er_val, du, dl)) and i >= 2
        open_ts = int(b.get("open_ts", b["timestamp"]))
        in_session = is_in_active_session(open_ts, cfg)

        htf_reg = htf_aligned[i]
        htf_allow_long = True
        htf_allow_short = True
        if cfg.mtf_filter and htf_reg is not None:
            if cfg.mtf_strict:
                htf_allow_long = htf_reg == "bull"
                htf_allow_short = htf_reg == "bear"
            else:
                htf_allow_long = htf_reg != "bear"
                htf_allow_short = htf_reg != "bull"

        # 信号生成与开仓方向权限彻底解耦：dir_signal 用于反向信号平仓，raw_signal 用于开新仓
        if ready and at > 0:
            prev_b = bars[i - 1]
            regime = regimes[i]

            # --- 专属模式: 银行积存金 1D 牛熊长拿 (买0%/卖0.5%，严控一年仅卖~1次) ---
            if cfg.mode == "jicunjin_1d":
                buf = max(0.0, cfg.jicunjin_buffer_pct) / 100.0
                if regime == "bull" and b["close"] > es * (1.0 + buf) and ef > es:
                    dir_signal = 1
                    signal_tag = "日线牛市建仓"
                    signal_reason = (
                        f"日线站稳牛熊分界线 EMA{cfg.ema_slow}({es:.2f})+{cfg.jicunjin_buffer_pct:.1f}%缓冲 "
                        f"且快线 EMA{cfg.ema_fast}({ef:.2f}) 多头斜率共振"
                    )
                    # 牛市趋势内回踩快线 (EMA20/EMA34) 给出零费率分批补仓/定投提示点（至少间隔5个交易日防刷屏）
                    touched_fast = (edca is not None and b["low"] <= edca * 1.003) or (b["low"] <= ef * 1.005)
                    if touched_fast and (i - last_dca_idx >= 5):
                        row["dca_hint"] = True
                        last_dca_idx = i
                elif b["close"] < es * (1.0 - buf) and ef < es:
                    dir_signal = -1
                    signal_tag = "日线熊市清仓"
                    signal_reason = (
                        f"日线跌破牛熊分界线 EMA{cfg.ema_slow}({es:.2f})-{cfg.jicunjin_buffer_pct:.1f}%缓冲 且快慢线死叉确认熊市，清仓避险"
                    )

            # --- 规则 1: 顺势唐奇安突破信号 (3根宽限窗修复首根被ER/状态挡住后永久踏空主升浪Bug) ---
            elif in_session and cfg.mode in ("trend_breakout", "combo"):
                recent_unbroken_up = any(
                    bars[i - k]["close"] <= (dc_upper[i - k] or du)
                    for k in range(1, min(4, i + 1))
                )
                recent_unbroken_dn = any(
                    bars[i - k]["close"] >= (dc_lower[i - k] or dl)
                    for k in range(1, min(4, i + 1))
                )
                if (
                    regime == "bull"
                    and b["close"] > du
                    and recent_unbroken_up
                    and er_val >= cfg.er_min
                ):
                    dir_signal = 1
                    signal_tag = "顺势突破做多"
                    signal_reason = (
                        f"多头趋势(EMA{cfg.ema_fast}>{cfg.ema_slow}) + 突破前{cfg.donchian_period}周期高点(${du:.2f}) "
                        f"+ 效率ER={er_val:.2f}"
                    )
                elif (
                    regime == "bear"
                    and b["close"] < dl
                    and recent_unbroken_dn
                    and er_val >= cfg.er_min
                ):
                    dir_signal = -1
                    signal_tag = "顺势破位做空"
                    signal_reason = (
                        f"空头趋势(EMA{cfg.ema_fast}<{cfg.ema_slow}) + 跌破前{cfg.donchian_period}周期低点(${dl:.2f}) "
                        f"+ 效率ER={er_val:.2f}"
                    )

            # --- 规则 2: 趋势回踩企稳 (已收紧条件) ---
            if in_session and dir_signal == 0 and cfg.mode in ("trend_pullback", "combo"):
                touched_fast_long = (
                    min(b["low"], prev_b["low"]) <= ef + cfg.pullback_ema_dist_atr * at
                    and b["low"] >= es
                )
                bullish_rebound = (
                    b["close"] > b["open"]
                    and b["close"] > ef
                    and b["close"] > prev_b["high"]
                )
                if (
                    regime == "bull"
                    and touched_fast_long
                    and bullish_rebound
                    and (cfg.pullback_rsi_long_min <= rs <= cfg.pullback_rsi_long_max)
                ):
                    dir_signal = 1
                    signal_tag = "回踩企稳做多"
                    signal_reason = (
                        f"多头回踩EMA{cfg.ema_fast}(${ef:.2f})企稳 + RSI({rs:.1f})健康 + 阳线反包前高"
                    )

                touched_fast_short = (
                    max(b["high"], prev_b["high"]) >= ef - cfg.pullback_ema_dist_atr * at
                    and b["high"] <= es
                )
                bearish_reject = (
                    b["close"] < b["open"]
                    and b["close"] < ef
                    and b["close"] < prev_b["low"]
                )
                if (
                    dir_signal == 0
                    and regime == "bear"
                    and touched_fast_short
                    and bearish_reject
                    and (cfg.pullback_rsi_short_min <= rs <= cfg.pullback_rsi_short_max)
                ):
                    dir_signal = -1
                    signal_tag = "反抽受阻做空"
                    signal_reason = (
                        f"空头反抽EMA{cfg.ema_fast}(${ef:.2f})受阻 + RSI({rs:.1f})衰竭 + 阴线破前低"
                    )

        entry_signal = 0
        if dir_signal == 1 and cfg.allow_long and htf_allow_long:
            entry_signal = 1
        elif dir_signal == -1 and cfg.allow_short and htf_allow_short:
            entry_signal = -1

        row["dir_signal"] = dir_signal
        row["raw_signal"] = entry_signal
        row["signal_tag"] = signal_tag if entry_signal != 0 else ""
        row["signal_reason"] = signal_reason if entry_signal != 0 else ""
        enriched.append(row)

    return enriched
