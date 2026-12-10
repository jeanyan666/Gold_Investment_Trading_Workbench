#!/usr/bin/env python3
"""
国际黄金策略回测与专业评估引擎 (V2.0)

V2.0 修复的撮合与统计问题：
1. 修复入场 K 线未来函数：highest_since_entry / lowest_since_entry 严格从 entry_price 初始化，
   不再把入场前盘中 High/Low 误计入持仓浮盈。
2. 修复跳空穿止损撮合：开盘直接跳空越过止损线时，按开盘价与止损价中更差价成交。
3. 补齐盘中真实最大回撤 (Intrabar Max Drawdown)，不再只看收盘净值低估回撤。
4. 支持隔夜利息 (swap_usd_per_oz_day) 与分批止盈 (partial_tp_r)。
5. 补齐机构级指标：买入持有对比、CAGR、Sharpe、Calmar、持仓时间占比、
   剔除保本单后的真实胜率、平均 R 期望值、R 分布、MFE/MAE、按年拆解、成本敏感性与 Walk-Forward。
"""

from __future__ import annotations

import math
import random
import statistics
import time
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional, Tuple

from strategy import StrategyConfig, enrich_indicators_and_signals, is_in_active_session

CST = timezone(timedelta(hours=8))


def _calc_funding_cost(cfg: StrategyConfig, direction: int, entry_price: float, initial_ounces: float, hold_days: float) -> float:
    """计算持仓融资/展期成本：支持多空分设年化百分比费率(正=扣费, 负=收益) + 兼容旧固定美元参数"""
    rate_pct = cfg.funding_rate_long_pct if direction == 1 else cfg.funding_rate_short_pct
    pct_cost = (entry_price * initial_ounces) * (rate_pct / 100.0) * (hold_days / 365.0)
    fixed_cost = hold_days * initial_ounces * cfg.swap_usd_per_oz_day
    return pct_cost + fixed_cost


def run_backtest(
    bars: List[Dict[str, Any]],
    cfg: Optional[StrategyConfig] = None,
    htf_bars: Optional[List[Dict[str, Any]]] = None,
    eval_start_ts: Optional[int] = None,
    now_ts: Optional[int] = None,
    use_bid_ask: bool = False,
    extra_slippage_usd: float = 0.0,
    settle_at_end: bool = False,
    enriched_override: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    执行单策略回测，支持：
      - eval_start_ts: 预热段仅算指标、严格禁止开仓，杜绝 Walk-Forward 预热仓位穿透占仓；
      - now_ts: 当提供当前 UTC 时间戳时，close_ts > now_ts 的未收盘 K 线只检查既有持仓盘中止损/止盈，
        绝不推进止损线、绝不触发新开仓，与实盘状态机 100% 口径一致；
      - use_bid_ask: 当 K 线包含真实历史 Bid/Ask OHLC 时，直接按 Ask 买 / Bid 卖（含真实历史变动点差）撮合；
      - settle_at_end: 为 True 时，窗口末尾未平仓按末根可执行收盘价结算入 trades（用于 WF 边界不丢单）；
      - 保守盘中最大回撤：每根 K 线先用当根有利极值更新峰值，再计算至当根最差价的回撤，不漏算冲高回落。
    """
    if cfg is None:
        cfg = StrategyConfig()

    if enriched_override is not None:
        enriched = [dict(b) for b in enriched_override]
    else:
        enriched = enrich_indicators_and_signals(bars, cfg, htf_bars=htf_bars)
    equity = cfg.initial_capital
    peak_close_equity = equity
    peak_intrabar_equity = equity
    peak_uw_equity = equity
    peak_uw_ts = int(enriched[0].get("close_ts", enriched[0]["timestamp"])) if enriched else 0
    max_underwater_days = 0
    max_dd_close_pct = 0.0
    max_dd_intrabar_pct = 0.0
    max_dd_usd = 0.0
    total_fees_usd = 0.0

    position: Optional[Dict[str, Any]] = None
    trades: List[Dict[str, Any]] = []
    equity_curve: List[Dict[str, Any]] = []
    bars_in_market = 0

    is_jicunjin = (cfg.mode == "jicunjin_1d")
    use_pct_fees = is_jicunjin or (cfg.buy_fee_pct > 0.0) or (cfg.sell_fee_pct > 0.0)
    half_cost = 0.0 if use_pct_fees else (cfg.spread_slippage_usd / 2.0)
    half_extra_slip = extra_slippage_usd / 2.0
    warmup_idx = max(cfg.ema_slow, cfg.donchian_period, cfg.atr_period)

    for i, bar in enumerate(enriched):
        bar_open_ts = int(bar.get("open_ts", bar["timestamp"]))
        bar_close_ts = int(bar.get("close_ts", bar["timestamp"]))
        is_forming = (now_ts is not None) and (bar_close_ts > now_ts)
        has_ba = use_bid_ask and (not use_pct_fees) and ("bid_open" in bar) and ("ask_open" in bar)
        held_this_bar = False
        ib_bar_dd_pct = 0.0

        # 1. 持仓管理：先按盘中 Open/High/Low 检查跳空止损、分批止盈、止盈、移动止损
        if position is not None:
            held_this_bar = True
            direction = position["direction"]
            exit_price: Optional[float] = None
            exit_reason = ""

            # 区分真实 Bid/Ask 报价与中间价近似报价
            if has_ba:
                if direction == 1:
                    ex_open, ex_high, ex_low, ex_close = bar["bid_open"], bar["bid_high"], bar["bid_low"], bar["bid_close"]
                    exit_slip = half_extra_slip
                else:
                    ex_open, ex_high, ex_low, ex_close = bar["ask_open"], bar["ask_high"], bar["ask_low"], bar["ask_close"]
                    exit_slip = half_extra_slip
            else:
                ex_open, ex_high, ex_low, ex_close = bar["open"], bar["high"], bar["low"], bar["close"]
                exit_slip = half_cost

            if direction == 1:
                worst_mark_p = ex_low
                best_mark_p = ex_high
            else:
                worst_mark_p = ex_high
                best_mark_p = ex_low

            adv_move = (position["entry_price"] - worst_mark_p) * direction
            fav_move = (best_mark_p - position["entry_price"]) * direction
            position["max_adverse"] = max(position["max_adverse"], max(adv_move, 0.0))
            position["max_favorable"] = max(position["max_favorable"], max(fav_move, 0.0))

            # 保守盘中最大回撤：先将当根有利极值纳入历史峰值，再算当根不利极值回撤
            if is_jicunjin:
                # 银行积存金按日线收盘结算，不受上金所盘中单笔1秒乌龙针影响
                effective_best = ex_close
                effective_worst = ex_close
            elif direction == 1:
                effective_best = min(ex_high, position["take_profit"]) if position["take_profit"] else ex_high
                stop_floor = min(ex_open, position["stop_loss"]) if ex_open <= position["stop_loss"] else position["stop_loss"]
                effective_worst = max(ex_low, stop_floor) if ex_low <= position["stop_loss"] else ex_low
            else:
                effective_best = max(ex_low, position["take_profit"]) if position["take_profit"] else ex_low
                stop_ceil = max(ex_open, position["stop_loss"]) if ex_open >= position["stop_loss"] else position["stop_loss"]
                effective_worst = min(ex_high, stop_ceil) if ex_high >= position["stop_loss"] else ex_high

            intrabar_best_eq = equity + (effective_best - position["entry_price"]) * direction * position["ounces"]
            if intrabar_best_eq > peak_intrabar_equity:
                peak_intrabar_equity = intrabar_best_eq

            intrabar_worst_eq = equity + (effective_worst - position["entry_price"]) * direction * position["ounces"]
            ib_dd_usd = max(0.0, peak_intrabar_equity - intrabar_worst_eq)
            ib_dd_pct = (ib_dd_usd / peak_intrabar_equity * 100.0) if peak_intrabar_equity > 0 else 0.0
            ib_bar_dd_pct = max(ib_bar_dd_pct, ib_dd_pct)
            if ib_dd_pct > max_dd_intrabar_pct:
                max_dd_intrabar_pct = ib_dd_pct
            if ib_dd_usd > max_dd_usd:
                max_dd_usd = ib_dd_usd

            dir_sig = bar.get("dir_signal", bar["raw_signal"])

            # 银行积存金 1D 牛熊模式：绝不因盘中波动/保本/吊灯下车交 0.5% 税，仅在日线死叉+破慢线确认熊市时清仓
            if is_jicunjin:
                if bar.get("ema_slow"):
                    position["stop_loss"] = round(float(bar["ema_slow"]), 2)
                if (not is_forming) and dir_sig == -1:
                    exit_price = ex_close
                    exit_reason = "日线熊市死叉清仓"
            # 标准伦敦金模式：判定是否触及止损 / 目标止盈 / 分批止盈 / 吊灯
            elif direction == 1:
                if ex_open <= position["stop_loss"]:
                    exit_price = ex_open - exit_slip
                    exit_reason = _classify_stop_reason(position, is_gap=True)
                elif ex_low <= position["stop_loss"]:
                    exit_price = position["stop_loss"] - exit_slip
                    exit_reason = _classify_stop_reason(position, is_gap=False)
                else:
                    if (not is_forming) and cfg.partial_tp_r > 0 and not position["partial_done"]:
                        ptp_lvl = position["entry_price"] + cfg.partial_tp_r * position["initial_sl_dist"]
                        if ex_high >= ptp_lvl:
                            fill_p = max(ex_open, ptp_lvl) - exit_slip
                            close_oz = position["ounces"] * cfg.partial_tp_frac
                            part_pnl = (fill_p - position["entry_price"]) * close_oz
                            equity += part_pnl
                            position["realized_partial_pnl"] += part_pnl
                            position["ounces"] -= close_oz
                            position["partial_done"] = True
                            be_pad = (
                                position["entry_price"] * ((cfg.buy_fee_pct + cfg.sell_fee_pct) / 100.0)
                                if use_pct_fees
                                else (0.0 if has_ba else cfg.spread_slippage_usd)
                            )
                            be_lvl = round(position["entry_price"] + be_pad, 2)
                            if be_lvl > position["stop_loss"]:
                                position["stop_loss"] = be_lvl
                                position["be_price"] = be_lvl
                                position["moved_to_be"] = True

                    if position["take_profit"] and ex_high >= position["take_profit"]:
                        fill_p = max(ex_open, position["take_profit"]) - exit_slip
                        exit_price = fill_p
                        exit_reason = "目标止盈"
                    elif (not is_forming) and dir_sig == -1:
                        exit_price = ex_close - exit_slip
                        exit_reason = "反向信号平仓"
                    elif not is_forming:
                        position["highest_since_entry"] = max(position["highest_since_entry"], ex_high)
                        atr_now = bar["atr"] or position["entry_atr"]
                        max_fav = position["highest_since_entry"] - position["entry_price"]

                        if cfg.breakeven_trigger_atr > 0 and not position["moved_to_be"] and max_fav >= cfg.breakeven_trigger_atr * position["entry_atr"]:
                            be_pad = (
                                position["entry_price"] * ((cfg.buy_fee_pct + cfg.sell_fee_pct) / 100.0)
                                if use_pct_fees
                                else (0.0 if has_ba else cfg.spread_slippage_usd)
                            )
                            be_level = round(position["entry_price"] + be_pad + 0.1 * position["entry_atr"], 2)
                            if be_level > position["stop_loss"]:
                                position["stop_loss"] = be_level
                                position["be_price"] = be_level
                                position["moved_to_be"] = True

                        if cfg.trailing_atr_mult > 0 and max_fav >= cfg.trail_start_atr * position["entry_atr"]:
                            trail_stop = round(position["highest_since_entry"] - cfg.trailing_atr_mult * atr_now, 2)
                            if trail_stop > position["stop_loss"]:
                                position["stop_loss"] = trail_stop

            else:  # direction == -1 (做空)
                if ex_open >= position["stop_loss"]:
                    exit_price = ex_open + exit_slip
                    exit_reason = _classify_stop_reason(position, is_gap=True)
                elif ex_high >= position["stop_loss"]:
                    exit_price = position["stop_loss"] + exit_slip
                    exit_reason = _classify_stop_reason(position, is_gap=False)
                else:
                    if (not is_forming) and cfg.partial_tp_r > 0 and not position["partial_done"]:
                        ptp_lvl = position["entry_price"] - cfg.partial_tp_r * position["initial_sl_dist"]
                        if ex_low <= ptp_lvl:
                            fill_p = min(ex_open, ptp_lvl) + exit_slip
                            close_oz = position["ounces"] * cfg.partial_tp_frac
                            part_pnl = (position["entry_price"] - fill_p) * close_oz
                            equity += part_pnl
                            position["realized_partial_pnl"] += part_pnl
                            position["ounces"] -= close_oz
                            position["partial_done"] = True
                            be_pad = (
                                position["entry_price"] * ((cfg.buy_fee_pct + cfg.sell_fee_pct) / 100.0)
                                if use_pct_fees
                                else (0.0 if has_ba else cfg.spread_slippage_usd)
                            )
                            be_lvl = round(position["entry_price"] - be_pad, 2)
                            if be_lvl < position["stop_loss"]:
                                position["stop_loss"] = be_lvl
                                position["be_price"] = be_lvl
                                position["moved_to_be"] = True

                    if position["take_profit"] and ex_low <= position["take_profit"]:
                        fill_p = min(ex_open, position["take_profit"]) + exit_slip
                        exit_price = fill_p
                        exit_reason = "目标止盈"
                    elif (not is_forming) and dir_sig == 1:
                        exit_price = ex_close + exit_slip
                        exit_reason = "反向信号平仓"
                    elif not is_forming:
                        position["lowest_since_entry"] = min(position["lowest_since_entry"], ex_low)
                        atr_now = bar["atr"] or position["entry_atr"]
                        max_fav = position["entry_price"] - position["lowest_since_entry"]

                        if cfg.breakeven_trigger_atr > 0 and not position["moved_to_be"] and max_fav >= cfg.breakeven_trigger_atr * position["entry_atr"]:
                            be_pad = (
                                position["entry_price"] * ((cfg.buy_fee_pct + cfg.sell_fee_pct) / 100.0)
                                if use_pct_fees
                                else (0.0 if has_ba else cfg.spread_slippage_usd)
                            )
                            be_level = round(position["entry_price"] - be_pad - 0.1 * position["entry_atr"], 2)
                            if be_level < position["stop_loss"]:
                                position["stop_loss"] = be_level
                                position["be_price"] = be_level
                                position["moved_to_be"] = True

                        if cfg.trailing_atr_mult > 0 and max_fav >= cfg.trail_start_atr * position["entry_atr"]:
                            trail_stop = round(position["lowest_since_entry"] + cfg.trailing_atr_mult * atr_now, 2)
                            if trail_stop < position["stop_loss"]:
                                position["stop_loss"] = trail_stop

            if exit_price is not None:
                rem_pnl = (exit_price - position["entry_price"]) * direction * position["ounces"]
                hold_days = max(0.0, (bar_close_ts - position["entry_ts"]) / 86400.0)
                swap_cost = _calc_funding_cost(cfg, direction, position["entry_price"], position["initial_ounces"], hold_days)
                sell_fee = (exit_price * position["ounces"] * (cfg.sell_fee_pct / 100.0)) if use_pct_fees else 0.0
                buy_fee_paid = position.get("buy_fee", 0.0)
                spread_est = 0.0 if use_pct_fees else (
                    ((bar["ask_close"] - bar["bid_close"]) if has_ba else cfg.spread_slippage_usd) * position["initial_ounces"]
                )
                trade_fee_total = buy_fee_paid + sell_fee + max(0.0, swap_cost) + max(0.0, spread_est)
                total_fees_usd += sell_fee + max(0.0, swap_cost) + max(0.0, spread_est)

                net_pnl = position["realized_partial_pnl"] + rem_pnl - sell_fee - swap_cost - buy_fee_paid
                equity += rem_pnl - sell_fee - swap_cost
                r_multiple = net_pnl / position["risk_usd"] if position["risk_usd"] > 0 else 0.0

                sl_d = position["initial_sl_dist"]
                mfe_r = position["max_favorable"] / sl_d if sl_d > 0 else 0.0
                mae_r = position["max_adverse"] / sl_d if sl_d > 0 else 0.0
                mfe_atr = position["max_favorable"] / position["entry_atr"] if position["entry_atr"] > 0 else 0.0

                trades.append({
                    "id": len(trades) + 1,
                    "direction": "LONG(做多)" if direction == 1 else "SHORT(做空)",
                    "side": "LONG" if direction == 1 else "SHORT",
                    "signal_tag": position["signal_tag"],
                    "signal_reason": position["signal_reason"],
                    "entry_time": position["entry_time"],
                    "entry_ts": position["entry_ts"],
                    "entry_idx": position["entry_idx"],
                    "entry_price": round(position["entry_price"], 2),
                    "initial_sl": round(position["initial_sl"], 2),
                    "ounces": round(position["initial_ounces"], 3),
                    "exit_time": bar["datetime"],
                    "exit_ts": bar_close_ts,
                    "exit_idx": i,
                    "exit_price": round(exit_price, 2),
                    "exit_reason": exit_reason + ("(含半仓止盈)" if position["partial_done"] else ""),
                    "bars_held": i - position["entry_idx"],
                    "hold_days": round(hold_days, 2),
                    "swap_cost_usd": round(swap_cost, 2),
                    "fee_usd": round(trade_fee_total, 2),
                    "pnl_usd": round(net_pnl, 2),
                    "r_multiple": round(r_multiple, 2),
                    "mfe_r": round(mfe_r, 2),
                    "mae_r": round(mae_r, 2),
                    "mfe_atr": round(mfe_atr, 2),
                    "equity_after": round(equity, 2),
                })
                bar["trade_exit"] = {
                    "price": round(exit_price, 2),
                    "reason": exit_reason,
                    "pnl_usd": round(net_pnl, 2),
                    "side": "LONG" if direction == 1 else "SHORT",
                }
                position = None

        # 2. 空仓检查开仓信号 (严格按已收盘 K 线入场，预热期和未收盘 K 线禁止开仓)
        can_open_here = (not is_forming) and (eval_start_ts is None or bar_open_ts >= eval_start_ts)
        if position is None and can_open_here and bar["raw_signal"] != 0 and bar["atr"] and bar["atr"] > 0:
            direction = bar["raw_signal"]
            atr_val = bar["atr"]
            if is_jicunjin:
                # 积存金模式：无杠杆，按 max_position_alloc_pct 直接定仓，防守线即牛熊分界慢线 EMA_slow
                entry_price = bar["close"]
                alloc_frac = max(0.05, min(1.0, cfg.max_position_alloc_pct / 100.0))
                invest_amt = equity * alloc_frac
                buy_fee = invest_amt * (cfg.buy_fee_pct / 100.0)
                total_fees_usd += buy_fee
                equity -= buy_fee
                ounces = (invest_amt - buy_fee) / entry_price if entry_price > 0 else 0.0
                es_val = float(bar["ema_slow"] or (entry_price - 3.0 * atr_val))
                initial_sl = es_val
                sl_dist = max(atr_val, abs(entry_price - es_val))
                tp_price = None
                risk_usd = max(1.0, equity * 0.05)  # 积存金以 5% 净值作 1R 归一化参考
            else:
                sl_dist = cfg.sl_atr_mult * atr_val
                if has_ba:
                    entry_price = (bar["ask_close"] + half_extra_slip) if direction == 1 else (bar["bid_close"] - half_extra_slip)
                    per_oz_risk = sl_dist + extra_slippage_usd
                else:
                    entry_price = bar["close"] + (half_cost if direction == 1 else -half_cost)
                    per_oz_risk = sl_dist + cfg.spread_slippage_usd

                initial_sl = entry_price - sl_dist if direction == 1 else entry_price + sl_dist
                tp_price = None
                if cfg.tp_atr_mult > 0:
                    tp_price = entry_price + cfg.tp_atr_mult * atr_val if direction == 1 else entry_price - cfg.tp_atr_mult * atr_val

                risk_usd = equity * (cfg.risk_per_trade_pct / 100.0)
                ounces = risk_usd / per_oz_risk if per_oz_risk > 0 else 0.0
                fee_mult = (1.0 + cfg.buy_fee_pct / 100.0) if use_pct_fees else 1.0
                max_ounces = (equity * cfg.max_leverage) / (entry_price * fee_mult) if entry_price > 0 else 0.0
                ounces = min(ounces, max_ounces)
                buy_fee = (ounces * entry_price * (cfg.buy_fee_pct / 100.0)) if use_pct_fees else 0.0
                if buy_fee > 0:
                    total_fees_usd += buy_fee
                    equity -= buy_fee

            if ounces > 0.001:
                held_this_bar = True
                position = {
                    "direction": direction,
                    "signal_tag": bar["signal_tag"],
                    "signal_reason": bar["signal_reason"],
                    "entry_time": bar["datetime"],
                    "entry_ts": bar_close_ts,
                    "entry_open_ts": bar_open_ts,
                    "entry_idx": i,
                    "entry_price": entry_price,
                    "entry_atr": atr_val,
                    "initial_sl": initial_sl,
                    "initial_sl_dist": sl_dist,
                    "stop_loss": round(initial_sl, 2),
                    "be_price": round(entry_price, 2),
                    "take_profit": round(tp_price, 2) if tp_price else None,
                    "ounces": ounces,
                    "initial_ounces": ounces,
                    "risk_usd": risk_usd,
                    "buy_fee": buy_fee,
                    "moved_to_be": False,
                    "partial_done": False,
                    "realized_partial_pnl": 0.0,
                    "highest_since_entry": entry_price,
                    "lowest_since_entry": entry_price,
                    "max_favorable": 0.0,
                    "max_adverse": 0.0,
                }
                bar["trade_entry"] = {
                    "price": round(entry_price, 2),
                    "sl": round(initial_sl, 2),
                    "tp": round(tp_price, 2) if tp_price else None,
                    "tag": bar["signal_tag"],
                    "side": "LONG" if direction == 1 else "SHORT",
                }

        if held_this_bar:
            bars_in_market += 1

        # 3. 若开启 settle_at_end 且到达最后一根 K 线仍有未平仓，按收盘可执行价结算（避免 WF 边界丢单）
        if settle_at_end and i == len(enriched) - 1 and position is not None:
            direction = position["direction"]
            if has_ba:
                settle_p = (bar["bid_close"] - half_extra_slip) if direction == 1 else (bar["ask_close"] + half_extra_slip)
            else:
                settle_p = bar["close"] - (half_cost if direction == 1 else -half_cost)
            rem_pnl = (settle_p - position["entry_price"]) * direction * position["ounces"]
            hold_days = max(0.0, (bar_close_ts - position["entry_ts"]) / 86400.0)
            swap_cost = _calc_funding_cost(cfg, direction, position["entry_price"], position["initial_ounces"], hold_days)
            sell_fee = (settle_p * position["ounces"] * (cfg.sell_fee_pct / 100.0)) if use_pct_fees else 0.0
            buy_fee_paid = position.get("buy_fee", 0.0)
            spread_est = 0.0 if use_pct_fees else (
                ((bar["ask_close"] - bar["bid_close"]) if has_ba else cfg.spread_slippage_usd) * position["initial_ounces"]
            )
            trade_fee_total = buy_fee_paid + sell_fee + max(0.0, swap_cost) + max(0.0, spread_est)
            total_fees_usd += sell_fee + max(0.0, swap_cost) + max(0.0, spread_est)

            net_pnl = position["realized_partial_pnl"] + rem_pnl - sell_fee - swap_cost - buy_fee_paid
            equity += rem_pnl - sell_fee - swap_cost
            r_multiple = net_pnl / position["risk_usd"] if position["risk_usd"] > 0 else 0.0
            sl_d = position["initial_sl_dist"]
            trades.append({
                "id": len(trades) + 1,
                "direction": "LONG(做多)" if direction == 1 else "SHORT(做空)",
                "side": "LONG" if direction == 1 else "SHORT",
                "signal_tag": position["signal_tag"],
                "signal_reason": position["signal_reason"],
                "entry_time": position["entry_time"],
                "entry_ts": position["entry_ts"],
                "entry_idx": position["entry_idx"],
                "entry_price": round(position["entry_price"], 2),
                "initial_sl": round(position["initial_sl"], 2),
                "ounces": round(position["initial_ounces"], 3),
                "exit_time": bar["datetime"],
                "exit_ts": bar_close_ts,
                "exit_idx": i,
                "exit_price": round(settle_p, 2),
                "exit_reason": "窗口期末结算",
                "bars_held": i - position["entry_idx"],
                "hold_days": round(hold_days, 2),
                "swap_cost_usd": round(swap_cost, 2),
                "fee_usd": round(trade_fee_total, 2),
                "pnl_usd": round(net_pnl, 2),
                "r_multiple": round(r_multiple, 2),
                "mfe_r": round(position["max_favorable"] / sl_d, 2) if sl_d > 0 else 0.0,
                "mae_r": round(position["max_adverse"] / sl_d, 2) if sl_d > 0 else 0.0,
                "mfe_atr": round(position["max_favorable"] / position["entry_atr"], 2) if position["entry_atr"] > 0 else 0.0,
                "equity_after": round(equity, 2),
            })
            position = None

        # 收盘浮动净值与回撤
        floating_pnl = 0.0
        if position is not None:
            if has_ba:
                mark_p = bar["bid_close"] if position["direction"] == 1 else bar["ask_close"]
            else:
                mark_p = bar["close"]
            floating_pnl = (mark_p - position["entry_price"]) * position["direction"] * position["ounces"]
        mark_equity = equity + floating_pnl
        if mark_equity > peak_close_equity:
            peak_close_equity = mark_equity
        if mark_equity > peak_intrabar_equity:
            peak_intrabar_equity = mark_equity

        # 最长水下不赚钱天数统计（净值创新高时清零计时，否则累加距前高天数）
        if i <= warmup_idx or mark_equity >= peak_uw_equity:
            peak_uw_equity = max(peak_uw_equity, mark_equity)
            peak_uw_ts = bar_close_ts
        else:
            uw_days = int((bar_close_ts - peak_uw_ts) / 86400)
            if uw_days > max_underwater_days:
                max_underwater_days = uw_days

        dd_usd = max(0.0, peak_close_equity - mark_equity)
        dd_pct = (dd_usd / peak_close_equity * 100.0) if peak_close_equity > 0 else 0.0
        if dd_pct > max_dd_close_pct:
            max_dd_close_pct = dd_pct
        ib_close_dd_usd = max(0.0, peak_intrabar_equity - mark_equity)
        ib_close_dd_pct = (ib_close_dd_usd / peak_intrabar_equity * 100.0) if peak_intrabar_equity > 0 else 0.0
        ib_bar_dd_pct = max(ib_bar_dd_pct, ib_close_dd_pct)
        if ib_close_dd_pct > max_dd_intrabar_pct:
            max_dd_intrabar_pct = ib_close_dd_pct
        if ib_close_dd_usd > max_dd_usd:
            max_dd_usd = ib_close_dd_usd

        bar["active_sl"] = position["stop_loss"] if position is not None else None
        equity_curve.append({
            "timestamp": bar_close_ts,
            "datetime": bar["datetime"],
            "equity": round(mark_equity, 2),
            "drawdown_pct": round(-ib_bar_dd_pct, 2),
            "drawdown_close_pct": round(-dd_pct, 2),
        })

    active_bars_total = max(1, len(enriched) - warmup_idx)
    summary = compute_summary(
        bars=enriched,
        trades=trades,
        initial_capital=cfg.initial_capital,
        equity_curve=equity_curve,
        max_dd_close_pct=max_dd_close_pct,
        max_dd_intrabar_pct=max_dd_intrabar_pct,
        max_dd_usd=max_dd_usd,
        time_in_market_pct=(bars_in_market / active_bars_total * 100.0),
        warmup_idx=warmup_idx,
        total_fees_usd=total_fees_usd,
        max_underwater_days=max_underwater_days,
    )
    diagnosis = build_live_diagnosis(enriched, position, cfg, equity)

    return {
        "config": cfg.to_dict(),
        "summary": summary,
        "live_diagnosis": diagnosis,
        "open_position": serialize_open_position(position, enriched[-1]["close"]) if position and enriched else None,
        "trades": trades,
        "equity_curve": equity_curve,
        "bars": enriched,
    }


def _classify_stop_reason(position: Dict[str, Any], is_gap: bool) -> str:
    prefix = "跳空" if is_gap else ""
    d = position["direction"]
    if position["moved_to_be"]:
        if (d == 1 and position["stop_loss"] > position["be_price"] + 0.5) or (
            d == -1 and position["stop_loss"] < position["be_price"] - 0.5
        ):
            return f"{prefix}移动止盈"
        return f"{prefix}保本止损"
    return f"{prefix}初始止损"


def serialize_open_position(pos: Dict[str, Any], last_close: float) -> Dict[str, Any]:
    unrealized = (last_close - pos["entry_price"]) * pos["direction"] * pos["ounces"] + pos["realized_partial_pnl"]
    return {
        "side": "LONG(做多持仓中)" if pos["direction"] == 1 else "SHORT(做空持仓中)",
        "direction": pos["direction"],
        "signal_tag": pos["signal_tag"],
        "entry_time": pos["entry_time"],
        "entry_open_ts": pos["entry_open_ts"],
        "entry_price": round(pos["entry_price"], 2),
        "current_price": round(last_close, 2),
        "current_stop_loss": round(pos["stop_loss"], 2),
        "take_profit": pos["take_profit"],
        "ounces": round(pos["ounces"], 3),
        "moved_to_breakeven": pos["moved_to_be"],
        "partial_done": pos["partial_done"],
        "unrealized_pnl_usd": round(unrealized, 2),
    }


def compute_summary(
    bars: List[Dict[str, Any]],
    trades: List[Dict[str, Any]],
    initial_capital: float,
    equity_curve: List[Dict[str, Any]],
    max_dd_close_pct: float,
    max_dd_intrabar_pct: float,
    max_dd_usd: float,
    time_in_market_pct: float,
    warmup_idx: int,
    total_fees_usd: float = 0.0,
    max_underwater_days: int = 0,
) -> Dict[str, Any]:
    total = len(trades)
    final_equity = equity_curve[-1]["equity"] if equity_curve else initial_capital
    net_profit = final_equity - initial_capital
    return_pct = (net_profit / initial_capital * 100.0) if initial_capital > 0 else 0.0

    # 买入持有基准对比 (自预热结束后同一时段起算，确保公平)
    bh_start_idx = min(warmup_idx, max(0, len(bars) - 1))
    bh_return_pct = 0.0
    bh_max_dd_pct = 0.0
    years_span = 0.0
    if len(bars) > bh_start_idx + 1:
        start_p = bars[bh_start_idx]["close"]
        end_p = bars[-1]["close"]
        bh_return_pct = ((end_p - start_p) / start_p * 100.0) if start_p > 0 else 0.0
        bh_peak = start_p
        for b in bars[bh_start_idx:]:
            if b["high"] > bh_peak:
                bh_peak = b["high"]
            dd = (bh_peak - b["low"]) / bh_peak * 100.0
            if dd > bh_max_dd_pct:
                bh_max_dd_pct = dd
        span_sec = max(1, int(bars[-1].get("close_ts", bars[-1]["timestamp"])) - int(bars[bh_start_idx].get("open_ts", bars[bh_start_idx]["timestamp"])))
        years_span = span_sec / (365.25 * 86400.0)

    # 年化收益率 (CAGR) & Calmar
    if years_span >= 0.05 and final_equity > 0:
        cagr_pct = ((final_equity / initial_capital) ** (1.0 / years_span) - 1.0) * 100.0
    else:
        cagr_pct = return_pct
    calmar = (cagr_pct / max_dd_intrabar_pct) if max_dd_intrabar_pct > 0.01 else 0.0

    # 按日净值采样计算年化 Sharpe Ratio (按实际年均交易日数自适应年化，不再对 365 天标的硬套 √252)
    daily_eq: Dict[str, float] = {}
    for pt in equity_curve[bh_start_idx:]:
        daily_eq[pt["datetime"][:10]] = pt["equity"]
    eq_days = [daily_eq[k] for k in sorted(daily_eq.keys())]
    daily_rets = []
    for k in range(1, len(eq_days)):
        if eq_days[k - 1] > 0:
            daily_rets.append((eq_days[k] - eq_days[k - 1]) / eq_days[k - 1])
    if len(daily_rets) >= 5:
        mu = statistics.mean(daily_rets)
        sd = statistics.stdev(daily_rets)
        days_per_year = (len(eq_days) / years_span) if years_span >= 0.25 else 252.0
        days_per_year = max(200.0, min(366.0, days_per_year))
        sharpe = (mu / sd * math.sqrt(days_per_year)) if sd > 1e-12 else 0.0
    else:
        sharpe = 0.0

    # 区分真实盈利单 (R >= 0.15) / 保本微波动单 (-0.15 < R < 0.15) / 真实亏损单 (R <= -0.15)
    raw_wins = [t for t in trades if t["pnl_usd"] > 0]
    raw_losses = [t for t in trades if t["pnl_usd"] <= 0]
    true_wins = [t for t in trades if t["r_multiple"] >= 0.15]
    be_trades = [t for t in trades if -0.15 < t["r_multiple"] < 0.15]
    true_losses = [t for t in trades if t["r_multiple"] <= -0.15]

    raw_win_rate = (len(raw_wins) / total * 100.0) if total > 0 else 0.0
    decisive_total = len(true_wins) + len(true_losses)
    true_win_rate = (len(true_wins) / decisive_total * 100.0) if decisive_total > 0 else 0.0

    gross_profit = sum(t["pnl_usd"] for t in raw_wins)
    gross_loss = abs(sum(t["pnl_usd"] for t in raw_losses))
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

    avg_win = (gross_profit / len(raw_wins)) if raw_wins else 0.0
    avg_loss = (gross_loss / len(raw_losses)) if raw_losses else 0.0
    payoff_ratio = (avg_win / avg_loss) if avg_loss > 0 else 0.0

    r_vals = [t["r_multiple"] for t in trades]
    expectancy_r = statistics.mean(r_vals) if r_vals else 0.0
    median_r = statistics.median(r_vals) if r_vals else 0.0
    max_win_r = max(r_vals) if r_vals else 0.0
    max_loss_r = min(r_vals) if r_vals else 0.0

    # R 分布分桶
    r_dist = {
        "<-1R": sum(1 for r in r_vals if r < -1.0),
        "-1R~-0.15R": sum(1 for r in r_vals if -1.0 <= r <= -0.15),
        "保本(-0.15~0.15R)": sum(1 for r in r_vals if -0.15 < r < 0.15),
        "0.15R~1R": sum(1 for r in r_vals if 0.15 <= r < 1.0),
        "1R~2R": sum(1 for r in r_vals if 1.0 <= r < 2.0),
        "2R~4R": sum(1 for r in r_vals if 2.0 <= r < 4.0),
        ">=4R": sum(1 for r in r_vals if r >= 4.0),
    }

    # MFE / MAE 统计
    avg_mfe_r = statistics.mean([t["mfe_r"] for t in trades]) if trades else 0.0
    avg_mae_r = statistics.mean([t["mae_r"] for t in trades]) if trades else 0.0
    avg_mfe_atr = statistics.mean([t["mfe_atr"] for t in trades]) if trades else 0.0

    # 按自然年拆解表现
    by_year: Dict[str, List[Dict[str, Any]]] = {}
    for t in trades:
        yr = t["entry_time"][:4]
        by_year.setdefault(yr, []).append(t)
    yearly_breakdown = []
    for yr in sorted(by_year.keys()):
        yt = by_year[yr]
        y_pnl = sum(x["pnl_usd"] for x in yt)
        y_r = statistics.mean([x["r_multiple"] for x in yt])
        y_tw = sum(1 for x in yt if x["r_multiple"] >= 0.15)
        y_tl = sum(1 for x in yt if x["r_multiple"] <= -0.15)
        y_wr = (y_tw / (y_tw + y_tl) * 100.0) if (y_tw + y_tl) > 0 else 0.0
        yearly_breakdown.append({
            "year": yr,
            "trades": len(yt),
            "pnl_usd": round(y_pnl, 2),
            "avg_r": round(y_r, 3),
            "true_win_rate_pct": round(y_wr, 1),
        })

    long_trades = [t for t in trades if t["side"] == "LONG"]
    short_trades = [t for t in trades if t["side"] == "SHORT"]

    return {
        "initial_capital": round(initial_capital, 2),
        "final_equity": round(final_equity, 2),
        "net_profit_usd": round(net_profit, 2),
        "return_pct": round(return_pct, 2),
        "cagr_pct": round(cagr_pct, 2),
        "years_span": round(years_span, 2),
        "buy_and_hold_return_pct": round(bh_return_pct, 2),
        "buy_and_hold_max_dd_pct": round(bh_max_dd_pct, 2),
        "sharpe_ratio": round(sharpe, 2),
        "calmar_ratio": round(calmar, 2),
        "time_in_market_pct": round(time_in_market_pct, 1),
        "total_fees_usd": round(total_fees_usd, 2),
        "max_underwater_days": int(max_underwater_days),
        "dca_hint_count": sum(1 for b in bars[warmup_idx:] if b.get("dca_hint")),
        "total_trades": total,
        "win_trades": len(raw_wins),
        "loss_trades": len(raw_losses),
        "true_win_trades": len(true_wins),
        "breakeven_trades": len(be_trades),
        "true_loss_trades": len(true_losses),
        "win_rate_pct": round(raw_win_rate, 1),
        "true_win_rate_pct": round(true_win_rate, 1),
        "payoff_ratio": round(payoff_ratio, 2),
        "profit_factor": round(profit_factor, 2),
        "expectancy_r": round(expectancy_r, 3),
        "avg_r_multiple": round(expectancy_r, 3),
        "median_r": round(median_r, 3),
        "max_win_r": round(max_win_r, 2),
        "max_loss_r": round(max_loss_r, 2),
        "r_distribution": r_dist,
        "avg_mfe_r": round(avg_mfe_r, 2),
        "avg_mae_r": round(avg_mae_r, 2),
        "avg_mfe_atr": round(avg_mfe_atr, 2),
        "max_drawdown_pct": round(max_dd_intrabar_pct, 2),
        "max_drawdown_close_pct": round(max_dd_close_pct, 2),
        "max_drawdown_usd": round(max_dd_usd, 2),
        "long_count": len(long_trades),
        "short_count": len(short_trades),
        "long_pnl_usd": round(sum(t["pnl_usd"] for t in long_trades), 2),
        "short_pnl_usd": round(sum(t["pnl_usd"] for t in short_trades), 2),
        "yearly_breakdown": yearly_breakdown,
    }


def run_cost_sensitivity(
    bars: List[Dict[str, Any]],
    cfg: StrategyConfig,
    htf_bars: Optional[List[Dict[str, Any]]] = None,
    costs: Tuple[float, ...] = (0.45, 1.0, 2.0),
) -> List[Dict[str, Any]]:
    """测试策略对不同点差/滑点成本的敏感程度"""
    out = []
    for c in costs:
        test_cfg = replace(cfg, spread_slippage_usd=c)
        s = run_backtest(bars, test_cfg, htf_bars=htf_bars)["summary"]
        out.append({
            "cost_usd": c,
            "return_pct": s["return_pct"],
            "expectancy_r": s["expectancy_r"],
            "profit_factor": s["profit_factor"],
            "max_drawdown_pct": s["max_drawdown_pct"],
            "total_trades": s["total_trades"],
        })
    return out


def run_walk_forward(
    bars: List[Dict[str, Any]],
    cfg: StrategyConfig,
    htf_bars: Optional[List[Dict[str, Any]]] = None,
    train_ratio: float = 0.7,
    use_bid_ask: bool = False,
) -> Dict[str, Any]:
    """将完整历史切分为样本内(训练段)与样本外(验证段)分别评估，检验是否存在过拟合"""
    split_idx = int(len(bars) * train_ratio)
    warmup = max(cfg.ema_slow, cfg.donchian_period, cfg.atr_period) + 5
    in_bars = bars[:split_idx]
    oos_start_ts = int(bars[split_idx].get("open_ts", bars[split_idx]["timestamp"]))
    oos_slice = bars[max(0, split_idx - warmup) :]

    res_in = run_backtest(in_bars, cfg, htf_bars=htf_bars, use_bid_ask=use_bid_ask)
    res_oos_full = run_backtest(oos_slice, cfg, htf_bars=htf_bars, eval_start_ts=oos_start_ts, use_bid_ask=use_bid_ask)
    oos_trades = res_oos_full["trades"]
    oos_r = statistics.mean([t["r_multiple"] for t in oos_trades]) if oos_trades else 0.0
    oos_gp = sum(t["pnl_usd"] for t in oos_trades if t["pnl_usd"] > 0)
    oos_gl = abs(sum(t["pnl_usd"] for t in oos_trades if t["pnl_usd"] <= 0))
    oos_pf = (oos_gp / oos_gl) if oos_gl > 0 else (99.0 if oos_gp > 0 else 0.0)

    return {
        "split_date": bars[split_idx]["datetime"],
        "in_sample": {
            "range": f"{in_bars[0]['datetime'][:10]} ~ {in_bars[-1]['datetime'][:10]}",
            "trades": res_in["summary"]["total_trades"],
            "return_pct": res_in["summary"]["return_pct"],
            "expectancy_r": res_in["summary"]["expectancy_r"],
            "profit_factor": res_in["summary"]["profit_factor"],
            "max_dd_pct": res_in["summary"]["max_drawdown_pct"],
        },
        "out_of_sample": {
            "range": f"{bars[split_idx]['datetime'][:10]} ~ {bars[-1]['datetime'][:10]}",
            "trades": len(oos_trades),
            "net_pnl_usd": round(sum(t["pnl_usd"] for t in oos_trades), 2),
            "expectancy_r": round(oos_r, 3),
            "profit_factor": round(oos_pf, 2),
        },
    }


def _score_train_result(res: Dict[str, Any], objective: str = "calmar", min_trades: int = 10) -> float:
    trs = res["trades"]
    if len(trs) < min_trades:
        return -5.0
    s = res["summary"]
    if objective == "calmar":
        return float(s["calmar_ratio"])
    if objective == "sharpe":
        return float(s["sharpe_ratio"])
    if objective == "t_stat":
        rs = [t["r_multiple"] for t in trs]
        sd = statistics.stdev(rs) if len(rs) > 2 else 1.0
        return (statistics.mean(rs) / (sd / math.sqrt(len(rs)))) if sd > 0 else 0.0
    return float(statistics.mean([t["r_multiple"] for t in trs]))


def run_rolling_walk_forward(
    bars: List[Dict[str, Any]],
    base_cfg: StrategyConfig,
    htf_bars: Optional[List[Dict[str, Any]]] = None,
    train_days: int = 365,
    test_days: int = 180,
    tp_grid: Tuple[float, ...] = (4.0, 5.5, 7.0),
    trail_grid: Tuple[float, ...] = (2.2, 3.0, 4.0),
    sl_grid: Optional[Tuple[float, ...]] = None,
    objective: str = "expectancy_r",
    min_train_trades: int = 10,
    use_bid_ask: bool = False,
    extra_slippage_usd: float = 0.0,
) -> Dict[str, Any]:
    """
    严格多段滚动 Walk-Forward + 周边高原选参（已修复预热期幽灵占仓与边界未平仓丢单）：
    - 当提供 sl_grid 时，每折在样本内评估 (sl_grid × trail_grid) 风险效率网格；否则评估 (tp_grid × trail_grid)；
    - 支持 objective = 'calmar' | 'sharpe' | 't_stat' | 'expectancy_r'，并用四邻域高原均值防过拟合孤点；
    - 样本内与样本外均开启 eval_start_ts 隔离预热段 + settle_at_end=True 结算窗口边界未平仓。
    """
    if len(bars) < 500:
        return {"folds": [], "oos_total_trades": 0}

    warmup = max(base_cfg.ema_slow, base_cfg.donchian_period, base_cfg.atr_period) + 5
    first_ts = int(bars[0]["open_ts"])
    last_ts = int(bars[-1]["close_ts"])
    train_sec = train_days * 86400
    test_sec = test_days * 86400

    axis1 = sl_grid if sl_grid is not None else tp_grid
    optimize_sl = sl_grid is not None

    folds: List[Dict[str, Any]] = []
    all_oos_trades: List[Dict[str, Any]] = []

    cursor_train_start = first_ts
    while cursor_train_start + train_sec + test_sec // 2 <= last_ts:
        train_end = cursor_train_start + train_sec
        test_end = min(last_ts, train_end + test_sec)

        tr_start_i = next((i for i, b in enumerate(bars) if int(b["open_ts"]) >= cursor_train_start), 0)
        tr_end_i = next((i for i, b in enumerate(bars) if int(b["open_ts"]) >= train_end), len(bars))
        te_end_i = next((i for i, b in enumerate(bars) if int(b["open_ts"]) >= test_end), len(bars))

        train_slice = bars[max(0, tr_start_i - warmup) : tr_end_i]
        test_slice = bars[max(0, tr_end_i - warmup) : te_end_i]
        if len(train_slice) < warmup + 50 or len(test_slice) < warmup + 20:
            cursor_train_start += test_sec
            continue

        tr_enriched = enrich_indicators_and_signals(train_slice, base_cfg, htf_bars=htf_bars)
        te_enriched = enrich_indicators_and_signals(test_slice, base_cfg, htf_bars=htf_bars)

        score_mat: Dict[Tuple[int, int], float] = {}
        for i1, v1 in enumerate(axis1):
            for ri, tr in enumerate(trail_grid):
                c = replace(base_cfg, sl_atr_mult=v1, trailing_atr_mult=tr) if optimize_sl else replace(base_cfg, tp_atr_mult=v1, trailing_atr_mult=tr)
                res_tr = run_backtest(
                    train_slice, c, htf_bars=htf_bars,
                    eval_start_ts=cursor_train_start, use_bid_ask=use_bid_ask,
                    extra_slippage_usd=extra_slippage_usd, settle_at_end=True,
                    enriched_override=tr_enriched,
                )
                score_mat[(i1, ri)] = _score_train_result(res_tr, objective=objective, min_trades=min_train_trades)

        best_plateau = -999.0
        best_pair = (axis1[min(1, len(axis1) - 1)], trail_grid[min(1, len(trail_grid) - 1)])
        for i1, v1 in enumerate(axis1):
            for ri, tr in enumerate(trail_grid):
                nbrs = [score_mat[(i1, ri)]]
                for d1, dri in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    n1, nr = i1 + d1, ri + dri
                    if (n1, nr) in score_mat:
                        nbrs.append(score_mat[(n1, nr)])
                p_score = statistics.mean(nbrs)
                if p_score > best_plateau:
                    best_plateau = p_score
                    best_pair = (v1, tr)

        frozen_cfg = (
            replace(base_cfg, sl_atr_mult=best_pair[0], trailing_atr_mult=best_pair[1])
            if optimize_sl
            else replace(base_cfg, tp_atr_mult=best_pair[0], trailing_atr_mult=best_pair[1])
        )
        res_oos = run_backtest(
            test_slice, frozen_cfg, htf_bars=htf_bars,
            eval_start_ts=train_end, use_bid_ask=use_bid_ask,
            extra_slippage_usd=extra_slippage_usd, settle_at_end=True,
            enriched_override=te_enriched,
        )
        oos_trades = [t for t in res_oos["trades"] if t["entry_ts"] <= test_end]
        all_oos_trades.extend(oos_trades)

        oos_r = statistics.mean([t["r_multiple"] for t in oos_trades]) if oos_trades else 0.0
        oos_pnl = sum(t["pnl_usd"] for t in oos_trades)
        fold_rec: Dict[str, Any] = {
            "train_range": f"{datetime.fromtimestamp(cursor_train_start, tz=CST).strftime('%Y-%m-%d')}~{datetime.fromtimestamp(train_end, tz=CST).strftime('%Y-%m-%d')}",
            "test_range": f"{datetime.fromtimestamp(train_end, tz=CST).strftime('%Y-%m-%d')}~{datetime.fromtimestamp(test_end, tz=CST).strftime('%Y-%m-%d')}",
            "chosen_trail": best_pair[1],
            "train_plateau_score": round(best_plateau, 3),
            "oos_trades": len(oos_trades),
            "oos_avg_r": round(oos_r, 3),
            "oos_pnl_usd": round(oos_pnl, 2),
            "oos_max_dd_pct": res_oos["summary"]["max_drawdown_pct"],
        }
        if optimize_sl:
            fold_rec["chosen_sl"] = best_pair[0]
            fold_rec["chosen_tp"] = base_cfg.tp_atr_mult
        else:
            fold_rec["chosen_sl"] = base_cfg.sl_atr_mult
            fold_rec["chosen_tp"] = best_pair[0]
            fold_rec["train_plateau_r"] = round(best_plateau, 3)
        folds.append(fold_rec)
        cursor_train_start += test_sec

    oos_r_all = [t["r_multiple"] for t in all_oos_trades]
    mean_r = statistics.mean(oos_r_all) if oos_r_all else 0.0
    t_stat = (mean_r / (statistics.stdev(oos_r_all) / math.sqrt(len(oos_r_all)))) if len(oos_r_all) > 2 and statistics.stdev(oos_r_all) > 0 else 0.0
    gp = sum(t["pnl_usd"] for t in all_oos_trades if t["pnl_usd"] > 0)
    gl = abs(sum(t["pnl_usd"] for t in all_oos_trades if t["pnl_usd"] <= 0))
    return {
        "folds": folds,
        "oos_trades": all_oos_trades,
        "oos_total_trades": len(all_oos_trades),
        "oos_total_pnl_usd": round(sum(t["pnl_usd"] for t in all_oos_trades), 2),
        "oos_mean_r": round(mean_r, 3),
        "oos_t_stat": round(t_stat, 2),
        "oos_pf": round((gp / gl) if gl > 0 else 0.0, 2),
    }


def run_nested_walk_forward(
    candidates: List[Dict[str, Any]],
    htf_bars: Optional[List[Dict[str, Any]]] = None,
    train_days: int = 1095,
    test_days: int = 365,
    tp_grid: Tuple[float, ...] = (0.0, 5.5, 8.0),
    trail_grid: Tuple[float, ...] = (2.5, 3.0, 3.5),
    sl_grid: Optional[Tuple[float, ...]] = None,
    objective: str = "t_stat",
    min_train_trades: int = 15,
    use_bid_ask: bool = False,
    extra_slippage_usd: float = 0.0,
) -> Dict[str, Any]:
    """
    嵌套滚动样本外检验 (Nested Walk-Forward)：
    把「策略结构选择（周期 / 多空方向 / 1D过滤）」与「止损/吊灯参数选择」全部放进训练段，
    每折仅根据历史训练段评分自动选出最优【结构 + 参数】，冻结后在未来 test_days 严格样本外检验。
    """
    if not candidates:
        return {"folds": [], "oos_total_trades": 0}

    first_ts = max(int(c["bars"][0]["open_ts"]) for c in candidates if c["bars"])
    last_ts = min(int(c["bars"][-1]["close_ts"]) for c in candidates if c["bars"])
    train_sec = train_days * 86400
    test_sec = test_days * 86400

    axis1 = sl_grid if sl_grid is not None else tp_grid
    optimize_sl = sl_grid is not None

    folds: List[Dict[str, Any]] = []
    all_oos_trades: List[Dict[str, Any]] = []
    choice_counts: Dict[str, int] = {}

    cursor_train_start = first_ts
    while cursor_train_start + train_sec + test_sec // 2 <= last_ts:
        train_end = cursor_train_start + train_sec
        test_end = min(last_ts, train_end + test_sec)

        best_score = -999.0
        best_cand: Optional[Dict[str, Any]] = None
        best_pair = (axis1[0], trail_grid[0])

        for cand in candidates:
            bars = cand["bars"]
            base_cfg = cand["cfg"]
            htf = htf_bars if cand.get("use_htf", False) else None
            warmup = max(base_cfg.ema_slow, base_cfg.donchian_period, base_cfg.atr_period) + 5

            tr_start_i = next((i for i, b in enumerate(bars) if int(b["open_ts"]) >= cursor_train_start), 0)
            tr_end_i = next((i for i, b in enumerate(bars) if int(b["open_ts"]) >= train_end), len(bars))
            train_slice = bars[max(0, tr_start_i - warmup) : tr_end_i]
            if len(train_slice) < warmup + 50:
                continue

            tr_enriched = enrich_indicators_and_signals(train_slice, base_cfg, htf_bars=htf)
            score_mat: Dict[Tuple[int, int], float] = {}
            for i1, v1 in enumerate(axis1):
                for ri, tr in enumerate(trail_grid):
                    c_try = replace(base_cfg, sl_atr_mult=v1, trailing_atr_mult=tr) if optimize_sl else replace(base_cfg, tp_atr_mult=v1, trailing_atr_mult=tr)
                    res_tr = run_backtest(
                        train_slice, c_try, htf_bars=htf,
                        eval_start_ts=cursor_train_start, use_bid_ask=use_bid_ask,
                        extra_slippage_usd=extra_slippage_usd, settle_at_end=True,
                        enriched_override=tr_enriched,
                    )
                    score_mat[(i1, ri)] = _score_train_result(res_tr, objective=objective, min_trades=min_train_trades)

            for i1, v1 in enumerate(axis1):
                for ri, tr in enumerate(trail_grid):
                    nbrs = [score_mat[(i1, ri)]]
                    for d1, dri in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                        n1, nr = i1 + d1, ri + dri
                        if (n1, nr) in score_mat:
                            nbrs.append(score_mat[(n1, nr)])
                    p_score = statistics.mean(nbrs)
                    if p_score > best_score:
                        best_score = p_score
                        best_cand = cand
                        best_pair = (v1, tr)

        if best_cand is None:
            cursor_train_start += test_sec
            continue

        choice_counts[best_cand["name"]] = choice_counts.get(best_cand["name"], 0) + 1
        bars = best_cand["bars"]
        base_cfg = best_cand["cfg"]
        htf = htf_bars if best_cand.get("use_htf", False) else None
        warmup = max(base_cfg.ema_slow, base_cfg.donchian_period, base_cfg.atr_period) + 5
        tr_end_i = next((i for i, b in enumerate(bars) if int(b["open_ts"]) >= train_end), len(bars))
        te_end_i = next((i for i, b in enumerate(bars) if int(b["open_ts"]) >= test_end), len(bars))
        test_slice = bars[max(0, tr_end_i - warmup) : te_end_i]

        frozen_cfg = (
            replace(base_cfg, sl_atr_mult=best_pair[0], trailing_atr_mult=best_pair[1])
            if optimize_sl
            else replace(base_cfg, tp_atr_mult=best_pair[0], trailing_atr_mult=best_pair[1])
        )
        res_oos = run_backtest(
            test_slice, frozen_cfg, htf_bars=htf,
            eval_start_ts=train_end, use_bid_ask=use_bid_ask,
            extra_slippage_usd=extra_slippage_usd, settle_at_end=True,
        )
        oos_trades = [t for t in res_oos["trades"] if t["entry_ts"] <= test_end]
        all_oos_trades.extend(oos_trades)

        oos_r = statistics.mean([t["r_multiple"] for t in oos_trades]) if oos_trades else 0.0
        oos_pnl = sum(t["pnl_usd"] for t in oos_trades)
        folds.append({
            "train_range": f"{datetime.fromtimestamp(cursor_train_start, tz=CST).strftime('%Y-%m-%d')}~{datetime.fromtimestamp(train_end, tz=CST).strftime('%Y-%m-%d')}",
            "test_range": f"{datetime.fromtimestamp(train_end, tz=CST).strftime('%Y-%m-%d')}~{datetime.fromtimestamp(test_end, tz=CST).strftime('%Y-%m-%d')}",
            "chosen_structure": best_cand["name"],
            "chosen_sl": best_pair[0] if optimize_sl else base_cfg.sl_atr_mult,
            "chosen_tp": base_cfg.tp_atr_mult if optimize_sl else best_pair[0],
            "chosen_trail": best_pair[1],
            "train_t_plateau": round(best_score, 2),
            "oos_trades": len(oos_trades),
            "oos_avg_r": round(oos_r, 3),
            "oos_pnl_usd": round(oos_pnl, 2),
        })
        cursor_train_start += test_sec

    oos_r_all = [t["r_multiple"] for t in all_oos_trades]
    mean_r = statistics.mean(oos_r_all) if oos_r_all else 0.0
    t_stat = (mean_r / (statistics.stdev(oos_r_all) / math.sqrt(len(oos_r_all)))) if len(oos_r_all) > 2 and statistics.stdev(oos_r_all) > 0 else 0.0
    gp = sum(t["pnl_usd"] for t in all_oos_trades if t["pnl_usd"] > 0)
    gl = abs(sum(t["pnl_usd"] for t in all_oos_trades if t["pnl_usd"] <= 0))
    return {
        "folds": folds,
        "choice_counts": choice_counts,
        "oos_trades": all_oos_trades,
        "oos_total_trades": len(all_oos_trades),
        "oos_total_pnl_usd": round(sum(t["pnl_usd"] for t in all_oos_trades), 2),
        "oos_mean_r": round(mean_r, 3),
        "oos_t_stat": round(t_stat, 2),
        "oos_pf": round((gp / gl) if gl > 0 else 0.0, 2),
    }


def run_random_entry_benchmark(
    bars: List[Dict[str, Any]],
    cfg: StrategyConfig,
    htf_bars: Optional[List[Dict[str, Any]]] = None,
    n_trials: int = 30,
    seed: int = 42,
    use_bid_ask: bool = False,
    extra_slippage_usd: float = 0.0,
) -> Dict[str, Any]:
    """
    随机入场蒙特卡洛基准（剥离黄金长牛 Beta 与出场规则红利，量化真实入场信号 Alpha）：
    使用完全相同的风控/止损/吊灯/资金管理/融资成本，随机等概率生成与实盘相近笔数的开仓信号。
    """
    actual_enriched = enrich_indicators_and_signals(bars, cfg, htf_bars=htf_bars)
    actual_res = run_backtest(
        bars, cfg, htf_bars=htf_bars, use_bid_ask=use_bid_ask,
        extra_slippage_usd=extra_slippage_usd, enriched_override=actual_enriched,
    )
    actual_s = actual_res["summary"]
    target_n = max(1, actual_s["total_trades"])

    warmup = max(cfg.ema_slow, cfg.donchian_period, cfg.atr_period) + 2
    eligible: List[int] = []
    for i in range(warmup, len(actual_enriched) - 1):
        b = actual_enriched[i]
        if not (b.get("atr") and b["atr"] > 0):
            continue
        if cfg.session_filter and not is_in_active_session(int(b.get("open_ts", b["timestamp"])), cfg):
            continue
        if cfg.mtf_filter and b.get("htf_regime") == "bear" and not cfg.allow_short:
            continue
        eligible.append(i)

    sample_k = min(len(eligible), int(target_n * 1.35))
    rng = random.Random(seed)
    rand_rets: List[float] = []
    rand_rs: List[float] = []
    rand_pfs: List[float] = []
    rand_calmars: List[float] = []
    rand_dds: List[float] = []

    base_clean = []
    for b in actual_enriched:
        nb = dict(b)
        nb["raw_signal"] = 0
        nb["dir_signal"] = 0
        nb["signal_tag"] = ""
        nb["signal_reason"] = ""
        base_clean.append(nb)

    long_prob = 1.0 if not cfg.allow_short else (0.0 if not cfg.allow_long else 0.5)
    for _ in range(n_trials):
        trial_en = [dict(b) for b in base_clean]
        chosen = rng.sample(eligible, sample_k) if sample_k > 0 else []
        for idx in chosen:
            d = 1 if rng.random() < long_prob else -1
            trial_en[idx]["raw_signal"] = d
            trial_en[idx]["dir_signal"] = d
            trial_en[idx]["signal_tag"] = "随机入场"
        res_t = run_backtest(
            bars, cfg, htf_bars=htf_bars, use_bid_ask=use_bid_ask,
            extra_slippage_usd=extra_slippage_usd, enriched_override=trial_en,
        )
        st = res_t["summary"]
        rand_rets.append(st["return_pct"])
        rand_rs.append(st["expectancy_r"])
        rand_pfs.append(st["profit_factor"])
        rand_calmars.append(st["calmar_ratio"])
        rand_dds.append(st["max_drawdown_pct"])

    beats_ret = sum(1 for x in rand_rets if x >= actual_s["return_pct"])
    beats_r = sum(1 for x in rand_rs if x >= actual_s["expectancy_r"])
    beats_cal = sum(1 for x in rand_calmars if x >= actual_s["calmar_ratio"])
    return {
        "n_trials": n_trials,
        "actual_return_pct": actual_s["return_pct"],
        "actual_expectancy_r": actual_s["expectancy_r"],
        "actual_pf": actual_s["profit_factor"],
        "actual_calmar": actual_s["calmar_ratio"],
        "actual_max_dd_pct": actual_s["max_drawdown_pct"],
        "random_median_return_pct": round(statistics.median(rand_rets), 2) if rand_rets else 0.0,
        "random_median_r": round(statistics.median(rand_rs), 3) if rand_rs else 0.0,
        "random_median_pf": round(statistics.median(rand_pfs), 2) if rand_pfs else 0.0,
        "random_median_calmar": round(statistics.median(rand_calmars), 2) if rand_calmars else 0.0,
        "random_median_dd_pct": round(statistics.median(rand_dds), 2) if rand_dds else 0.0,
        "p_value_return": round((beats_ret + 1) / (n_trials + 1), 4),
        "p_value_expectancy_r": round((beats_r + 1) / (n_trials + 1), 4),
        "p_value_calmar": round((beats_cal + 1) / (n_trials + 1), 4),
        "entry_alpha_r": round(actual_s["expectancy_r"] - (statistics.median(rand_rs) if rand_rs else 0.0), 3),
    }


def run_block_bootstrap(
    trades: List[Dict[str, Any]],
    risk_pct: float = 1.0,
    n_resamples: int = 1000,
    block_size: int = 5,
    seed: int = 42,
) -> Dict[str, Any]:
    """
    环形块自助法 (Circular Block Bootstrap)：
    保留行情聚集性（不假设交易 iid），输出平均 R 期望、复利总收益、最大回撤、最大连亏笔数的 5%/50%/95% 置信区间。
    """
    n = len(trades)
    if n < 5:
        return {"n_trades": n}
    rs = [float(t["r_multiple"]) for t in trades]
    rng = random.Random(seed)

    boot_mean_r: List[float] = []
    boot_ret: List[float] = []
    boot_dd: List[float] = []
    boot_max_loss_streak: List[int] = []

    n_blocks = math.ceil(n / block_size)
    for _ in range(n_resamples):
        seq: List[float] = []
        for _ in range(n_blocks):
            st = rng.randrange(n)
            for k in range(block_size):
                seq.append(rs[(st + k) % n])
        seq = seq[:n]
        boot_mean_r.append(statistics.mean(seq))

        eq = 10000.0
        peak = eq
        max_dd = 0.0
        streak = 0
        max_streak = 0
        for r in seq:
            eq *= (1.0 + (risk_pct / 100.0) * r)
            if eq > peak:
                peak = eq
            dd = (peak - eq) / peak * 100.0 if peak > 0 else 0.0
            if dd > max_dd:
                max_dd = dd
            if r < -0.15:
                streak += 1
                if streak > max_streak:
                    max_streak = streak
            elif r > 0.15:
                streak = 0
        boot_ret.append((eq / 10000.0 - 1.0) * 100.0)
        boot_dd.append(max_dd)
        boot_max_loss_streak.append(max_streak)

    def _pct(arr: List[float], p: float) -> float:
        s = sorted(arr)
        return s[min(len(s) - 1, max(0, int(len(s) * p)))]

    act_streak, act_max_streak = 0, 0
    for r in rs:
        if r < -0.15:
            act_streak += 1
            act_max_streak = max(act_max_streak, act_streak)
        elif r > 0.15:
            act_streak = 0

    return {
        "n_trades": n,
        "n_resamples": n_resamples,
        "block_size": block_size,
        "expectancy_r_ci90": (round(_pct(boot_mean_r, 0.05), 3), round(_pct(boot_mean_r, 0.50), 3), round(_pct(boot_mean_r, 0.95), 3)),
        "prob_positive_r": round(sum(1 for x in boot_mean_r if x > 0) / n_resamples, 4),
        "return_pct_ci90": (round(_pct(boot_ret, 0.05), 1), round(_pct(boot_ret, 0.50), 1), round(_pct(boot_ret, 0.95), 1)),
        "max_dd_pct_ci90": (round(_pct(boot_dd, 0.05), 1), round(_pct(boot_dd, 0.50), 1), round(_pct(boot_dd, 0.95), 1)),
        "actual_max_loss_streak": act_max_streak,
        "max_loss_streak_p95": int(_pct(boot_max_loss_streak, 0.95)),
    }


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam 有理近似正态分位数函数（零第三方依赖，精度 < 1e-9）"""
    p = min(max(p, 1e-12), 1.0 - 1e-12)
    a = (-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02, 1.383577518672690e02, -3.066479806614716e01, 2.506628277459239e00)
    b = (-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02, 6.680131188771972e01, -1.328068155288572e01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00, -2.549732539343734e00, 4.374664141464968e00, 2.938163982698783e00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00, 3.754408661907416e00)
    plow, phigh = 0.02425, 1.0 - 0.02425
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (((((a[0]*r+a[1])*r+a[2])*r+a[3])*r+a[4])*r+a[5])*q / (((((b[0]*r+b[1])*r+b[2])*r+b[3])*r+b[4])*r+1.0)
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)


def compute_deflated_sharpe_ratio(
    equity_curve: List[Dict[str, Any]],
    n_trials: int = 50,
    sr_trials_std: float = 0.35,
) -> Dict[str, Any]:
    """
    Bailey & López de Prado (2014) Deflated Sharpe Ratio (DSR)：
    基于净值曲线日度收益率，同时校正多重检验选择偏差 (n_trials) 与非正态偏度/峰度。
    """
    daily_eq: Dict[str, float] = {}
    for pt in equity_curve:
        daily_eq[pt["datetime"][:10]] = pt["equity"]
    eq_vals = list(daily_eq.values())
    if len(eq_vals) < 30:
        return {"n_days": len(eq_vals), "ann_sharpe": 0.0, "dsr_prob": 0.0}

    rets = [(eq_vals[k] - eq_vals[k - 1]) / eq_vals[k - 1] for k in range(1, len(eq_vals)) if eq_vals[k - 1] > 0]
    t_len = len(rets)
    if t_len < 30:
        return {"n_days": t_len, "ann_sharpe": 0.0, "dsr_prob": 0.0}

    mu = statistics.mean(rets)
    sd = statistics.stdev(rets)
    if sd <= 0:
        return {"n_days": t_len, "ann_sharpe": 0.0, "dsr_prob": 0.0}

    span_days = max(1.0, (equity_curve[-1]["timestamp"] - equity_curve[0]["timestamp"]) / 86400.0)
    days_per_year = min(365.0, max(200.0, t_len / (span_days / 365.25)))
    sr_daily = mu / sd
    ann_sr = sr_daily * math.sqrt(days_per_year)

    z = [(r - mu) / sd for r in rets]
    skew = sum(x ** 3 for x in z) / t_len
    kurt = sum(x ** 4 for x in z) / t_len

    gamma_em = 0.5772156649
    m = max(2, n_trials)
    exp_max_z = (1.0 - gamma_em) * _norm_ppf(1.0 - 1.0 / m) + gamma_em * _norm_ppf(1.0 - 1.0 / (m * math.e))
    sr0_ann = sr_trials_std * exp_max_z
    sr0_daily = sr0_ann / math.sqrt(days_per_year)

    denom_sq = max(1e-9, 1.0 - skew * sr_daily + ((kurt - 1.0) / 4.0) * (sr_daily ** 2))
    z_dsr = (sr_daily - sr0_daily) * math.sqrt(t_len - 1.0) / math.sqrt(denom_sq)
    dsr_prob = _norm_cdf(z_dsr)

    return {
        "n_days": t_len,
        "n_trials": n_trials,
        "ann_sharpe": round(ann_sr, 3),
        "expected_max_null_sharpe": round(sr0_ann, 3),
        "skew": round(skew, 2),
        "kurtosis": round(kurt, 2),
        "dsr_z": round(z_dsr, 2),
        "dsr_prob": round(dsr_prob, 4),
    }


def build_live_diagnosis(
    enriched: List[Dict[str, Any]],
    open_pos: Optional[Dict[str, Any]],
    cfg: StrategyConfig,
    current_equity: float,
) -> Dict[str, Any]:
    """
    严格基于【已收盘定型的最新一根 K 线】输出实时买卖点诊断，同时附上当前未收盘最新价参考，
    避免把未收盘闪烁 K 线当成确认信号。
    """
    if not enriched:
        return {}
    now_ts = int(time.time())
    closed_list = [b for b in enriched if int(b.get("close_ts", b["timestamp"])) <= now_ts]
    ref = closed_list[-1] if closed_list else enriched[-1]
    latest_bar = enriched[-1]
    is_forming = int(latest_bar.get("close_ts", latest_bar["timestamp"])) > now_ts

    price = latest_bar["close"]
    is_cny = (latest_bar.get("source") == "sge_au9999")
    cur = "¥" if is_cny else "$"
    unit = "克" if is_cny else "盎司"
    atr = ref["atr"] or 15.0
    ef, es, du, dl, rsi, er, regime = (
        ref["ema_fast"], ref["ema_slow"], ref["dc_upper"], ref["dc_lower"], ref["rsi"], ref["er"], ref["regime"]
    )
    regime_cn = {
        "bull": f"多头趋势区 (已收盘价高于慢线{cur}{es}, 快线{cur}{ef}在慢线上方)",
        "bear": f"空头趋势区 (已收盘价低于慢线{cur}{es}, 快线{cur}{ef}在慢线下方)",
        "neutral": f"均线交织/震荡过渡区 (快线{cur}{ef} vs 慢线{cur}{es}，方向未共振)",
    }[regime]

    in_session = is_in_active_session(int(ref.get("open_ts", ref["timestamp"])), cfg)
    risk_usd = current_equity * (cfg.risk_per_trade_pct / 100.0)
    sl_dist = round(cfg.sl_atr_mult * atr, 2)
    suggested_oz = round(min(risk_usd / (sl_dist + cfg.spread_slippage_usd), (current_equity * cfg.max_leverage) / price), 3)

    if cfg.mode == "jicunjin_1d":
        es_val = float(es or 0.0)
        cushion = round(price - es_val, 2) if es_val > 0 else 0.0
        if open_pos is not None:
            action = f"🏦 牛市持金中 (防守线 EMA{cfg.ema_slow} {cur}{es_val:.2f}/{unit})"
            detail = f"建仓均价 {cur}{open_pos['entry_price']:.2f}/{unit}，当前安全垫 {cushion:+.2f} 元/{unit}；仅收盘跌破防守线-{cfg.jicunjin_buffer_pct:.1f}%且死叉才清仓。"
        else:
            action = f"🏦 空仓观望避险 (等收盘站上 {cur}{es_val * (1.0 + cfg.jicunjin_buffer_pct / 100.0):.2f}/{unit})"
            detail = f"最新价 {cur}{price:.2f}/{unit}，距防守线 EMA{cfg.ema_slow} ({cur}{es_val:.2f}) 差 {cushion:+.2f} 元/{unit}，0费定投已暂停。"
    elif ref["raw_signal"] == 1:
        action = f"已收盘确认买点：{ref['signal_tag']} ({ref['datetime']})"
        detail = ref["signal_reason"]
    elif ref["raw_signal"] == -1:
        action = f"已收盘确认卖点：{ref['signal_tag']} ({ref['datetime']})"
        detail = ref["signal_reason"]
    elif open_pos is not None:
        side_txt = "多单" if open_pos["direction"] == 1 else "空单"
        action = f"继续持有{side_txt} (动态防守线 {cur}{open_pos['stop_loss']:.2f})"
        detail = f"入场价 {cur}{open_pos['entry_price']:.2f}，未触及止损或反向信号前继续持有。"
    else:
        action = "空仓观察等待关键位"
        notes = []
        if regime == "bull" and du:
            notes.append(f"向上收盘突破前高 {cur}{du:.2f} 且 ER>={cfg.er_min} 时触发【顺势突破做多】")
        elif regime == "bear" and dl:
            notes.append(f"向下收盘跌破前低 {cur}{dl:.2f} 且 ER>={cfg.er_min} 时触发【顺势破位做空】")
        else:
            notes.append("当前均线方向未形成多空共振，空仓等待。")
        if cfg.session_filter and not in_session:
            notes.append("当前处于亚盘低波动时段，活跃盘过滤器开启中。")
        detail = "；".join(notes)

    return {
        "latest_time": latest_bar["datetime"],
        "closed_bar_time": ref["datetime"],
        "is_latest_forming": is_forming,
        "latest_price": price,
        "regime": regime,
        "regime_cn": regime_cn,
        "htf_regime": ref.get("htf_regime"),
        "in_active_session": in_session,
        "atr": atr,
        "rsi": rsi,
        "er": er,
        "ema_fast": ef,
        "ema_slow": es,
        "donchian_upper": du,
        "donchian_lower": dl,
        "action": action,
        "detail": detail,
        "plan_if_long": {
            "entry": price,
            "stop_loss": round(price - sl_dist, 2),
            "breakeven_trigger": round(price + cfg.breakeven_trigger_atr * atr, 2) if cfg.breakeven_trigger_atr > 0 else None,
            "take_profit_ref": round(price + cfg.tp_atr_mult * atr, 2) if cfg.tp_atr_mult > 0 else None,
            "suggested_ounces": suggested_oz,
            "max_risk_usd": round(risk_usd, 2),
        },
        "plan_if_short": {
            "entry": price,
            "stop_loss": round(price + sl_dist, 2),
            "breakeven_trigger": round(price - cfg.breakeven_trigger_atr * atr, 2) if cfg.breakeven_trigger_atr > 0 else None,
            "take_profit_ref": round(price - cfg.tp_atr_mult * atr, 2) if cfg.tp_atr_mult > 0 else None,
            "suggested_ounces": suggested_oz,
            "max_risk_usd": round(risk_usd, 2),
        },
    }
