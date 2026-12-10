#!/usr/bin/env python3
"""
国际黄金 (XAU/USD) 二合一本地实时看板与独立状态机静音盯盘服务 (V2.1)

V2.1 关键修复：
1. 彻底修复实盘状态机「追溯旧 K 线误判止损」Bug：
   - 持仓状态持久化 last_checked_closed_ts 游标，每次只增量处理【新收盘】的 K 线；
   - 逐根按「先用旧止损判出场 -> 未出场再推进最高价/保本/吊灯(供下一根生效)」执行，与 backtest.py 100% 逐根对齐；
   - 当前未收盘实时 K 线只检查是否触及当前止损/止盈，绝不提前推进止损线、绝不回头重扫历史 K 线。
2. 修复「电脑休眠醒来积压多根 K 线错用旧信号开仓」：
   - 开仓仅检查最新一根已收盘 K 线，且其收盘时间距今必须 <= 20 分钟 (STALE_ENTRY_MAX_SEC)，过期信号直接跳过。
3. 新增 POST /api/backtest 接口：
   - 网页看板直接调用 Python 后端 strategy.py + backtest.py 计算买卖点、指标与统计，
     彻底消除前端 JS、Python 回测、后台实盘三端逻辑不一致的问题！
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import threading
import time
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Any, List, Optional

from storage import DATA_DIR, query_bars, list_datasets
from data_feed import get_gold_klines, DEFAULT_LIVE_SOURCE
from strategy import StrategyConfig, enrich_indicators_and_signals
from backtest import run_backtest
from build_dashboard import HTML_TEMPLATE, OUT_HTML
from macro_feed import refresh_macro_data, build_macro_snapshot

CST = timezone(timedelta(hours=8))
STATE_FILE = DATA_DIR / "monitor_state.json"
ALERTS_LOG = DATA_DIR / "alerts.log"

# 若电脑休眠唤醒，超过 30 分钟以前的旧 4H 收盘信号不再追单开仓
STALE_ENTRY_MAX_SEC = 30 * 60

# 后台静音盯盘配置（V3 风险效率前沿 · 关1D过滤：23.6年真实 Bid/Ask +157.2% / DD -5.8% / Calmar 0.71 / t=4.78 / PF 1.95）
MONITOR_INTERVAL = "4h"
MONITOR_SOURCE = "sina_xau"
MONITOR_CFG = StrategyConfig(
    mode="trend_breakout",
    session_filter=False,
    mtf_filter=False,
    mtf_strict=False,
    allow_long=True,
    allow_short=False,
    sl_atr_mult=3.0,
    breakeven_trigger_atr=1.6,
    trail_start_atr=1.6,
    trailing_atr_mult=2.0,
    tp_atr_mult=0.0,
)


def _escape_applescript(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def send_mac_notification(title: str, subtitle: str, message: str) -> bool:
    """发送 Mac 原生桌面通知（完全静音，不附加提示音）"""
    script = (
        f'display notification "{_escape_applescript(message)}" '
        f'with title "{_escape_applescript(title)}" '
        f'subtitle "{_escape_applescript(subtitle)}"'
    )
    try:
        subprocess.run(["osascript", "-e", script], check=True, timeout=5)
        return True
    except Exception as e:
        print(f"[通知失败] osascript 调用异常: {e}")
        return False


def append_alert_log(record: Dict[str, Any]) -> None:
    ALERTS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with ALERTS_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_recent_alerts(limit: int = 20) -> List[Dict[str, Any]]:
    if not ALERTS_LOG.exists():
        return []
    lines = ALERTS_LOG.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return list(reversed(out))


def classify_stop_label(pos: Dict[str, Any], is_gap: bool) -> str:
    prefix = "跳空" if is_gap else ""
    d = pos["direction"]
    if pos["moved_to_be"]:
        if (d == 1 and pos["stop_loss"] > pos["be_price"] + 0.5) or (
            d == -1 and pos["stop_loss"] < pos["be_price"] - 0.5
        ):
            return f"{prefix}移动止盈"
        return f"{prefix}保本止损"
    return f"{prefix}初始止损"


def step_live_state_machine(
    state: Dict[str, Any],
    bars_1h: List[Dict[str, Any]],
    bars_1d: Optional[List[Dict[str, Any]]],
    cfg: StrategyConfig,
    now_ts: int,
    interval_label: str = MONITOR_INTERVAL,
    stale_entry_max_sec: int = STALE_ENTRY_MAX_SEC,
    news_risk: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    纯函数风格的状态机推进器（方便单元测试直接用 6 年历史逐根重放并与 backtest.py 逐笔核对！）。
    直接就地更新 state，返回本次巡检新产生的通知事件列表（已去重）。
    """
    events: List[Dict[str, Any]] = []
    closed_bars = [b for b in bars_1h if int(b["close_ts"]) <= now_ts]
    forming_bars = [b for b in bars_1h if int(b["close_ts"]) > now_ts]
    if len(closed_bars) < max(cfg.ema_slow, cfg.donchian_period, cfg.atr_period) + 5:
        return events

    def _queue_event(ev_key: str, title: str, subtitle: str, body: str) -> None:
        seen = state.setdefault("seen_events", [])
        if ev_key in seen:
            return
        seen.append(ev_key)
        events.append({"event_key": ev_key, "title": title, "subtitle": subtitle, "body": body})

    # 首次冷启动锚定基线，不重放历史弹窗
    if not state.get("last_processed_closed_ts"):
        state["last_processed_closed_ts"] = int(closed_bars[-1]["close_ts"])
        return events

    # 仅使用已收盘的 1D K 线做大周期过滤，确保零未来函数
    closed_1d = [b for b in (bars_1d or []) if int(b["close_ts"]) <= now_ts] if cfg.mtf_filter else None
    enriched_closed = enrich_indicators_and_signals(closed_bars, cfg, htf_bars=closed_1d)
    half_cost = cfg.spread_slippage_usd / 2.0

    # ---- 阶段 A：增量处理已持仓状态 ----
    pos = state.get("active_position")
    if pos is not None:
        direction = pos["direction"]
        last_chk = int(pos.get("last_checked_closed_ts", pos["entry_close_ts"]))

        # A1. 只遍历【尚未处理过的新收盘 K 线】，绝不回头重扫旧 K 线！
        unprocessed_closed = [b for b in enriched_closed if int(b["close_ts"]) > last_chk]
        exited = False
        for b in unprocessed_closed:
            exit_price: Optional[float] = None
            exit_reason = ""

            if direction == 1:
                if b["open"] <= pos["stop_loss"]:
                    exit_price = b["open"] - half_cost
                    exit_reason = classify_stop_label(pos, is_gap=True)
                elif b["low"] <= pos["stop_loss"]:
                    exit_price = pos["stop_loss"] - half_cost
                    exit_reason = classify_stop_label(pos, is_gap=False)
                elif pos.get("take_profit") and b["high"] >= pos["take_profit"]:
                    exit_price = max(b["open"], pos["take_profit"]) - half_cost
                    exit_reason = "目标止盈"
                elif b.get("dir_signal", b["raw_signal"]) == -1:
                    exit_price = b["close"] - half_cost
                    exit_reason = "反向信号平仓"
            else:
                if b["open"] >= pos["stop_loss"]:
                    exit_price = b["open"] + half_cost
                    exit_reason = classify_stop_label(pos, is_gap=True)
                elif b["high"] >= pos["stop_loss"]:
                    exit_price = pos["stop_loss"] + half_cost
                    exit_reason = classify_stop_label(pos, is_gap=False)
                elif pos.get("take_profit") and b["low"] <= pos["take_profit"]:
                    exit_price = min(b["open"], pos["take_profit"]) + half_cost
                    exit_reason = "目标止盈"
                elif b.get("dir_signal", b["raw_signal"]) == 1:
                    exit_price = b["close"] + half_cost
                    exit_reason = "反向信号平仓"

            if exit_price is not None:
                pnl = round((exit_price - pos["entry_price"]) * direction * pos["ounces"], 2)
                state["paper_equity"] = round(float(state.get("paper_equity", cfg.initial_capital)) + pnl, 2)
                closed_rec = dict(pos)
                closed_rec.update({
                    "exit_time": b["datetime"],
                    "exit_ts": int(b["close_ts"]),
                    "exit_price": round(exit_price, 2),
                    "exit_reason": exit_reason,
                    "pnl_usd": pnl,
                })
                state.setdefault("closed_live_trades", []).append(closed_rec)
                state["active_position"] = None
                side_cn = "多单" if direction == 1 else "空单"
                pnl_sign = "+" if pnl >= 0 else ""
                _queue_event(
                    ev_key=f"EXIT|{interval_label}|{pos['entry_open_ts']}",
                    title=f"国际黄金 {interval_label.upper()} {side_cn}平仓提醒",
                    subtitle=f"{exit_reason} @ ${exit_price:.2f}",
                    body=f"入场 ${pos['entry_price']:.2f} -> 平仓 ${exit_price:.2f} | 模拟盈亏: {pnl_sign}${pnl:.2f}",
                )
                exited = True
                break

            # 本根已收盘 K 线未触发出场 -> 推进最高/最低价、保本位与吊灯止盈（严格供下一根 K 线生效！）
            atr_now = b["atr"] or pos["entry_atr"]
            if direction == 1:
                pos["highest_since_entry"] = max(pos["highest_since_entry"], b["high"])
                max_fav = pos["highest_since_entry"] - pos["entry_price"]
                if cfg.breakeven_trigger_atr > 0 and not pos["moved_to_be"] and max_fav >= cfg.breakeven_trigger_atr * pos["entry_atr"]:
                    be_lvl = round(pos["entry_price"] + cfg.spread_slippage_usd + 0.1 * pos["entry_atr"], 2)
                    if be_lvl > pos["stop_loss"]:
                        pos["stop_loss"] = be_lvl
                        pos["be_price"] = be_lvl
                        pos["moved_to_be"] = True
                        _queue_event(
                            ev_key=f"BE|{interval_label}|{pos['entry_open_ts']}",
                            title=f"国际黄金 {interval_label.upper()} 止损已上移至保本位",
                            subtitle=f"多单保本锁定 | 新防守线 ${be_lvl:.2f}",
                            body=f"入场价 ${pos['entry_price']:.2f}，阶段最高 ${pos['highest_since_entry']:.2f}。",
                        )
                if cfg.trailing_atr_mult > 0 and max_fav >= cfg.trail_start_atr * pos["entry_atr"]:
                    tr_lvl = round(pos["highest_since_entry"] - cfg.trailing_atr_mult * atr_now, 2)
                    if tr_lvl > pos["stop_loss"]:
                        pos["stop_loss"] = tr_lvl
            else:
                pos["lowest_since_entry"] = min(pos["lowest_since_entry"], b["low"])
                max_fav = pos["entry_price"] - pos["lowest_since_entry"]
                if cfg.breakeven_trigger_atr > 0 and not pos["moved_to_be"] and max_fav >= cfg.breakeven_trigger_atr * pos["entry_atr"]:
                    be_lvl = round(pos["entry_price"] - cfg.spread_slippage_usd - 0.1 * pos["entry_atr"], 2)
                    if be_lvl < pos["stop_loss"]:
                        pos["stop_loss"] = be_lvl
                        pos["be_price"] = be_lvl
                        pos["moved_to_be"] = True
                        _queue_event(
                            ev_key=f"BE|{interval_label}|{pos['entry_open_ts']}",
                            title=f"国际黄金 {interval_label.upper()} 空单已推至保本位",
                            subtitle=f"空单保本锁定 | 新防守线 ${be_lvl:.2f}",
                            body=f"入场价 ${pos['entry_price']:.2f}，阶段最低 ${pos['lowest_since_entry']:.2f}。",
                        )
                if cfg.trailing_atr_mult > 0 and max_fav >= cfg.trail_start_atr * pos["entry_atr"]:
                    tr_lvl = round(pos["lowest_since_entry"] + cfg.trailing_atr_mult * atr_now, 2)
                    if tr_lvl < pos["stop_loss"]:
                        pos["stop_loss"] = tr_lvl

            pos["last_checked_closed_ts"] = int(b["close_ts"])

        # A2. 若仍持仓且存在当前正在走的未收盘 K 线：仅检查实时触及止损/止盈，绝不提前推止损！
        if not exited and forming_bars:
            fb = forming_bars[-1]
            exit_price = None
            exit_reason = ""
            if direction == 1:
                if fb["open"] <= pos["stop_loss"]:
                    exit_price = fb["open"] - half_cost
                    exit_reason = classify_stop_label(pos, is_gap=True)
                elif fb["low"] <= pos["stop_loss"]:
                    exit_price = pos["stop_loss"] - half_cost
                    exit_reason = classify_stop_label(pos, is_gap=False)
                elif pos.get("take_profit") and fb["high"] >= pos["take_profit"]:
                    exit_price = max(fb["open"], pos["take_profit"]) - half_cost
                    exit_reason = "目标止盈"
            else:
                if fb["open"] >= pos["stop_loss"]:
                    exit_price = fb["open"] + half_cost
                    exit_reason = classify_stop_label(pos, is_gap=True)
                elif fb["high"] >= pos["stop_loss"]:
                    exit_price = pos["stop_loss"] + half_cost
                    exit_reason = classify_stop_label(pos, is_gap=False)
                elif pos.get("take_profit") and fb["low"] <= pos["take_profit"]:
                    exit_price = min(fb["open"], pos["take_profit"]) + half_cost
                    exit_reason = "目标止盈"

            if exit_price is not None:
                pnl = round((exit_price - pos["entry_price"]) * direction * pos["ounces"], 2)
                state["paper_equity"] = round(float(state.get("paper_equity", cfg.initial_capital)) + pnl, 2)
                closed_rec = dict(pos)
                closed_rec.update({
                    "exit_time": fb["datetime"],
                    "exit_ts": int(now_ts),
                    "exit_price": round(exit_price, 2),
                    "exit_reason": exit_reason,
                    "pnl_usd": pnl,
                })
                state.setdefault("closed_live_trades", []).append(closed_rec)
                state["active_position"] = None
                side_cn = "多单" if direction == 1 else "空单"
                pnl_sign = "+" if pnl >= 0 else ""
                _queue_event(
                    ev_key=f"EXIT|{interval_label}|{pos['entry_open_ts']}",
                    title=f"国际黄金 {interval_label.upper()} {side_cn}平仓提醒",
                    subtitle=f"{exit_reason} @ ${exit_price:.2f}",
                    body=f"入场 ${pos['entry_price']:.2f} -> 平仓 ${exit_price:.2f} | 模拟盈亏: {pnl_sign}${pnl:.2f}",
                )

    # ---- 阶段 A.5（方案A）：核弹数据前 1 小时静音预警（绝不自动收紧止损防插针） ----
    if news_risk and news_risk.get("warn_event"):
        we = news_risk["warn_event"]
        mins = max(1, int(we.get("delta_sec", 0)) // 60)
        cur_pos = state.get("active_position")
        cur_px = float((forming_bars[-1] if forming_bars else enriched_closed[-1])["close"])
        if cur_pos is not None:
            upnl = round((cur_px - cur_pos["entry_price"]) * cur_pos["direction"] * cur_pos["ounces"], 2)
            sign = "+" if upnl >= 0 else ""
            _queue_event(
                ev_key=f"NEWS_WARN|{we['event_id']}",
                title=f"⚠️ 核弹数据预警（约 {mins} 分钟后）",
                subtitle=f"{we['title']} · 请人工复核当前持仓",
                body=f"当前多单入场 ${cur_pos['entry_price']:.2f}，现价 ${cur_px:.2f} (浮盈 {sign}${upnl:.2f})，防守线 ${cur_pos['stop_loss']:.2f}。方案A保持原宽止损不自动收紧，请自行决定是否减仓。",
            )
        else:
            _queue_event(
                ev_key=f"NEWS_WARN|{we['event_id']}",
                title=f"⚠️ 核弹数据临近（约 {mins} 分钟后）",
                subtitle=f"{we['title']} · 新开仓保护窗生效中",
                body="方案A已在数据前2h~后1h自动暂停新开仓，防止非农/CPI/FOMC双向插针扫损。",
            )

    # ---- 阶段 B：空仓时仅检查【最新一根刚收盘且未过期】的 K 线是否触发新开仓 ----
    latest_closed = enriched_closed[-1]
    latest_close_ts = int(latest_closed["close_ts"])
    last_proc = int(state.get("last_processed_closed_ts", 0))

    if latest_close_ts > last_proc:
        age_sec = now_ts - latest_close_ts
        is_fresh = (stale_entry_max_sec <= 0) or (age_sec <= stale_entry_max_sec)
        if state.get("active_position") is None and is_fresh and latest_closed["raw_signal"] != 0 and latest_closed["atr"] and latest_closed["atr"] > 0:
            if news_risk and news_risk.get("block_new_entry"):
                blk = news_risk.get("blocking_event") or {}
                blk_title = blk.get("title", "重大宏观数据")
                _queue_event(
                    ev_key=f"BLOCKED_ENTRY|{interval_label}|{int(latest_closed['open_ts'])}",
                    title=f"🛡️ {interval_label.upper()} 买点已被核弹数据保护窗拦截",
                    subtitle=f"临近【{blk_title}】· 按方案A跳过新开仓",
                    body=f"收盘价 ${latest_closed['close']:.2f} 触发【{latest_closed['signal_tag']}】，但处于数据前2h~后1h高波动窗口，已自动放弃本次追单。",
                )
            else:
                direction = latest_closed["raw_signal"]
                atr_val = float(latest_closed["atr"])
                entry_price = round(latest_closed["close"] + (half_cost if direction == 1 else -half_cost), 2)
                sl_dist = cfg.sl_atr_mult * atr_val
                init_sl = round(entry_price - sl_dist if direction == 1 else entry_price + sl_dist, 2)
                tp_price = None
                if cfg.tp_atr_mult > 0:
                    tp_price = round(entry_price + cfg.tp_atr_mult * atr_val if direction == 1 else entry_price - cfg.tp_atr_mult * atr_val, 2)

                eq = float(state.get("paper_equity", cfg.initial_capital))
                risk_usd = eq * (cfg.risk_per_trade_pct / 100.0)
                oz = round(min(risk_usd / (sl_dist + cfg.spread_slippage_usd), (eq * cfg.max_leverage) / entry_price), 3)

                if oz > 0.001:
                    new_pos = {
                        "side": "LONG" if direction == 1 else "SHORT",
                        "direction": direction,
                        "signal_tag": latest_closed["signal_tag"],
                        "signal_reason": latest_closed["signal_reason"],
                        "entry_time": latest_closed["datetime"],
                        "entry_open_ts": int(latest_closed["open_ts"]),
                        "entry_close_ts": latest_close_ts,
                        "last_checked_closed_ts": latest_close_ts,
                        "entry_price": entry_price,
                        "entry_atr": atr_val,
                        "initial_sl": init_sl,
                        "stop_loss": init_sl,
                        "be_price": entry_price,
                        "take_profit": tp_price,
                        "ounces": oz,
                        "risk_usd": round(risk_usd, 2),
                        "moved_to_be": False,
                        "highest_since_entry": entry_price,
                        "lowest_since_entry": entry_price,
                    }
                    state["active_position"] = new_pos
                    side_cn = "做多买点" if direction == 1 else "做空卖点"
                    tp_txt = f"${tp_price:.2f}" if tp_price else "移动止盈不封顶"
                    _queue_event(
                        ev_key=f"ENTRY|{interval_label}|{new_pos['entry_open_ts']}|{new_pos['side']}",
                        title=f"国际黄金 {interval_label.upper()} {side_cn}触发",
                        subtitle=f"{latest_closed['signal_tag']} @ ${entry_price:.2f} ({latest_closed['datetime']}收盘确认)",
                        body=f"初始止损: ${init_sl:.2f} | 止盈: {tp_txt} | 建议仓位: {oz}盎司",
                    )

        # 无论是否开仓（含休眠积压的过期K线或被新闻拦截的K线），均推进游标至最新已收盘 K 线
        state["last_processed_closed_ts"] = latest_close_ts

    return events


class GoldLiveEngine:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.datasets: Dict[str, List[Dict[str, Any]]] = {}
        self.updated_at: str = "初始化中"
        self.last_alert_summary: str = ""
        self.state: Dict[str, Any] = self._load_state()
        self.macro_snapshot: Dict[str, Any] = {}
        self.last_macro_refresh_ts: int = 0
        self._load_from_db()
        self.macro_snapshot = self._compute_macro_locked(int(time.time()))

    def _compute_macro_locked(self, now_ts: int) -> Dict[str, Any]:
        snap = build_macro_snapshot(self.datasets.get("1d", []), now_ts=now_ts)
        snap["news_gate_enabled"] = bool(self.state.get("news_gate_enabled", True))
        return snap

    def refresh_macro(self, force_remote: bool = True) -> Dict[str, Any]:
        if force_remote:
            try:
                st = refresh_macro_data()
                if st.get("errors"):
                    print(f"[宏观日历警告] 部分源异常: {st['errors']}")
                self.last_macro_refresh_ts = int(time.time())
            except Exception as e:
                print(f"[宏观日历警告] 刷新失败: {e}")
        with self.lock:
            self.macro_snapshot = self._compute_macro_locked(int(time.time()))
            return dict(self.macro_snapshot)

    def set_news_gate(self, enabled: bool) -> Dict[str, Any]:
        with self.lock:
            self.state["news_gate_enabled"] = bool(enabled)
            self._save_state()
            self.macro_snapshot = self._compute_macro_locked(int(time.time()))
            return dict(self.macro_snapshot)

    def _load_state(self) -> Dict[str, Any]:
        if STATE_FILE.exists():
            try:
                st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if not isinstance(st, dict):
                    raise ValueError("状态文件内容不是合法 JSON 对象")
                st.setdefault("version", 2.1)
                st.setdefault("last_processed_closed_ts", 0)
                st.setdefault("active_position", None)
                st.setdefault("seen_events", [])
                st.setdefault("paper_equity", MONITOR_CFG.initial_capital)
                st.setdefault("closed_live_trades", [])
                return st
            except Exception as e:
                ts_tag = datetime.now(CST).strftime("%Y%m%d-%H%M%S")
                corrupt_bak = STATE_FILE.with_name(f"monitor_state.corrupt-{ts_tag}.json")
                try:
                    corrupt_bak.write_bytes(STATE_FILE.read_bytes())
                    bak_msg = f"已备份损坏文件至 {corrupt_bak}"
                except Exception as be:
                    bak_msg = f"备份损坏文件失败: {be}"
                print(
                    f"[状态机严重告警] 读取 {STATE_FILE} 失败 ({e})！{bak_msg}。"
                    f"已重置为空仓基线，若此前有真实持仓请立即人工核对，防止重复开仓！"
                )
        return {
            "version": 2.1,
            "last_processed_closed_ts": 0,
            "active_position": None,
            "seen_events": [],
            "paper_equity": MONITOR_CFG.initial_capital,
            "closed_live_trades": [],
        }

    def _save_state(self) -> None:
        self.state["seen_events"] = self.state.get("seen_events", [])[-300:]
        self.state["closed_live_trades"] = self.state.get("closed_live_trades", [])[-100:]
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.state, ensure_ascii=False, indent=2)
        tmp_path = STATE_FILE.with_suffix(".json.tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        tmp_path.replace(STATE_FILE)

    def _load_from_db(self) -> None:
        for iv in ("15m", "1h", "4h", "1d"):
            src = DEFAULT_LIVE_SOURCE[iv]
            bars = query_bars(src, iv, limit_latest=1500)
            if bars:
                self.datasets[iv] = bars
        sge_bars = query_bars("sge_au9999", "1d")
        if sge_bars:
            self.datasets["sge_1d"] = sge_bars
        if self.datasets:
            self.updated_at = datetime.now(CST).strftime("%H:%M:%S (SQLite)")

    def refresh_all(
        self,
        force_remote: bool = True,
        intervals: tuple[str, ...] = ("15m", "1h", "4h", "1d"),
    ) -> Dict[str, Any]:
        for iv in intervals:
            try:
                bars = get_gold_klines(iv, force_refresh=force_remote, limit_latest=1500)
                if bars:
                    with self.lock:
                        self.datasets[iv] = bars
            except Exception as e:
                print(f"[行情警告] 拉取 {iv} 失败: {e}")

        if "1d" in intervals:
            try:
                sge_bars = get_gold_klines("1d", force_refresh=force_remote, source="sge_au9999")
                if sge_bars:
                    with self.lock:
                        self.datasets["sge_1d"] = sge_bars
            except Exception as e:
                print(f"[行情警告] 拉取国内上海金 Au99.99 失败: {e}")

        now_ts = int(time.time())
        now_str = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
        with self.lock:
            self.updated_at = now_str[11:]
            try:
                html = HTML_TEMPLATE.replace("__DATASETS_JSON__", json.dumps(self.datasets, ensure_ascii=False))
                OUT_HTML.write_text(html, encoding="utf-8")
            except Exception:
                pass

            bars_mon = self.datasets.get(MONITOR_INTERVAL, [])
            bars_1d = self.datasets.get("1d", [])
            self.macro_snapshot = self._compute_macro_locked(now_ts)
            news_gate_on = bool(self.state.get("news_gate_enabled", True))
            active_news_risk = self.macro_snapshot.get("risk") if news_gate_on else None
            if bars_mon:
                was_init = not self.state.get("last_processed_closed_ts")
                events = step_live_state_machine(
                    state=self.state,
                    bars_1h=bars_mon,
                    bars_1d=bars_1d,
                    cfg=MONITOR_CFG,
                    now_ts=now_ts,
                    interval_label=MONITOR_INTERVAL,
                    stale_entry_max_sec=STALE_ENTRY_MAX_SEC,
                    news_risk=active_news_risk,
                )
                self._save_state()
                if was_init and self.state.get("last_processed_closed_ts"):
                    closed_dt = datetime.fromtimestamp(self.state["last_processed_closed_ts"], tz=CST).strftime("%Y-%m-%d %H:%M")
                    print(f"[状态机初始化] 基线已锚定至最新已收盘 {MONITOR_INTERVAL.upper()} K线 {closed_dt}，当前持仓: 空仓")
                for ev in events:
                    send_mac_notification(ev["title"], ev["subtitle"], ev["body"])
                    self.last_alert_summary = f"{now_str[11:16]} {ev['subtitle']}"
                    append_alert_log({"time": now_str, **ev})
                    print(f"[Mac静音提醒已发送] {now_str} | {ev['title']} | {ev['subtitle']} | {ev['body']}")

            return {
                "updated_at": self.updated_at,
                "last_alert": self.last_alert_summary,
                "active_position": self.state.get("active_position"),
                "datasets": self.datasets,
            }

    def run_api_backtest(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """直接调用统一 Python 策略与回测引擎，供前端看板实时渲染，同时支持国际伦敦金($/oz)与国内银行积存金(¥/克)！"""
        market = str(req.get("market", "xau_usd"))
        is_cny = (market == "sge_cny")
        tf = "1d" if is_cny else req.get("tf", "4h")
        if tf not in ("15m", "1h", "4h", "1d"):
            tf = "4h"

        with self.lock:
            bars = list(self.datasets.get("sge_1d" if is_cny else tf, []))
            bars_1d = list(self.datasets.get("1d", []))
            updated_at = self.updated_at
            last_alert = self.last_alert_summary
            live_pos = self.state.get("active_position")

        mode_val = str(req.get("mode", "jicunjin_1d" if is_cny else "trend_breakout"))
        cfg = StrategyConfig(
            mode=mode_val,
            ema_fast=int(req.get("ema_fast", 50 if is_cny else 34)),
            ema_slow=int(req.get("ema_slow", 150 if is_cny else 120)),
            dca_ema_period=int(req.get("dca_ema_period", 20)),
            jicunjin_buffer_pct=float(req.get("jicunjin_buffer_pct", 1.0)),
            donchian_period=int(req.get("donchian_period", 20)),
            er_min=float(req.get("er_min", 0.22)),
            sl_atr_mult=float(req.get("sl_atr_mult", MONITOR_CFG.sl_atr_mult)),
            breakeven_trigger_atr=float(req.get("breakeven_trigger_atr", MONITOR_CFG.breakeven_trigger_atr)),
            trail_start_atr=float(req.get("trail_start_atr", req.get("breakeven_trigger_atr", MONITOR_CFG.trail_start_atr))),
            trailing_atr_mult=float(req.get("trailing_atr_mult", MONITOR_CFG.trailing_atr_mult)),
            tp_atr_mult=float(req.get("tp_atr_mult", 0.0)),
            risk_per_trade_pct=float(req.get("risk_per_trade_pct", 1.0)),
            max_leverage=1.0 if is_cny else float(req.get("max_leverage", 5.0)),
            max_position_alloc_pct=float(req.get("max_position_alloc_pct", 100.0)),
            buy_fee_pct=float(req.get("buy_fee_pct", 0.0)),
            sell_fee_pct=float(req.get("sell_fee_pct", 0.5 if is_cny else 0.0)),
            session_filter=False if is_cny else (bool(req.get("session_filter", tf in ("15m", "1h"))) and (tf in ("15m", "1h"))),
            mtf_filter=False if is_cny else (bool(req.get("mtf_filter", MONITOR_CFG.mtf_filter)) and (tf != "1d")),
            allow_long=bool(req.get("allow_long", MONITOR_CFG.allow_long)),
            allow_short=False if is_cny else bool(req.get("allow_short", MONITOR_CFG.allow_short)),
        )
        htf = bars_1d if cfg.mtf_filter and tf != "1d" and (not is_cny) else None
        # 严格传入 now_ts：未收盘末根 K 线禁止触发新开仓信号，与后台实盘状态机 100% 口径一致
        res = run_backtest(bars, cfg, htf_bars=htf, now_ts=int(time.time()))

        def _cfg_matches_live(cur_tf: str, c: StrategyConfig) -> bool:
            if is_cny or cur_tf != MONITOR_INTERVAL:
                return False
            m = MONITOR_CFG
            return (
                c.mode == m.mode
                and c.ema_fast == m.ema_fast
                and c.ema_slow == m.ema_slow
                and c.donchian_period == m.donchian_period
                and abs(c.er_min - m.er_min) < 1e-6
                and abs(c.sl_atr_mult - m.sl_atr_mult) < 1e-6
                and abs(c.breakeven_trigger_atr - m.breakeven_trigger_atr) < 1e-6
                and abs(c.trailing_atr_mult - m.trailing_atr_mult) < 1e-6
                and abs(c.tp_atr_mult - m.tp_atr_mult) < 1e-6
                and abs(c.risk_per_trade_pct - m.risk_per_trade_pct) < 1e-6
                and c.session_filter == m.session_filter
                and c.mtf_filter == m.mtf_filter
                and c.allow_long == m.allow_long
                and c.allow_short == m.allow_short
            )

        matches_live = _cfg_matches_live(tf, cfg)

        # 精简序列化给前端 Canvas 绘制
        slim_bars = []
        eq_curve = res["equity_curve"]
        for i, b in enumerate(res["bars"]):
            item: Dict[str, Any] = {
                "datetime": b["datetime"],
                "open_dt": b.get("open_dt", b["datetime"]),
                "close_ts": int(b.get("close_ts", b["timestamp"])),
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "source": b.get("source", ""),
                "ema_fast": b["ema_fast"],
                "ema_slow": b["ema_slow"],
                "ema_dca": b.get("ema_dca"),
                "atr": b["atr"],
                "rsi": b["rsi"],
                "er": b["er"],
                "dc_upper": b["dc_upper"],
                "dc_lower": b["dc_lower"],
                "regime": b["regime"],
                "htf_regime": b.get("htf_regime"),
                "dcaHint": bool(b.get("dca_hint", False)),
                "activeSl": b.get("active_sl"),
                "equity": eq_curve[i]["equity"] if i < len(eq_curve) else cfg.initial_capital,
            }
            if b.get("trade_entry"):
                te = b["trade_entry"]
                item["entryMarker"] = {
                    "dir": 1 if te["side"] == "LONG" else -1,
                    "price": te["price"],
                    "sl": te["sl"],
                    "tag": te["tag"],
                    "reason": b.get("signal_reason", ""),
                }
            if b.get("trade_exit"):
                tx = b["trade_exit"]
                item["exitMarker"] = {
                    "price": tx["price"],
                    "reason": tx["reason"],
                    "pnl": tx["pnl_usd"],
                    "side": tx["side"],
                }
            slim_bars.append(item)

        trades_js = [
            {
                "id": t["id"],
                "side": t["side"],
                "tag": t["signal_tag"],
                "reason": t["signal_reason"],
                "entryTime": t["entry_time"],
                "entryIdx": t["entry_idx"],
                "entryPrice": t["entry_price"],
                "exitTime": t["exit_time"],
                "exitIdx": t["exit_idx"],
                "exitPrice": t["exit_price"],
                "exitReason": t["exit_reason"],
                "fee": t.get("fee_usd", 0.0),
                "pnl": t["pnl_usd"],
                "rMult": t["r_multiple"],
            }
            for t in res["trades"]
        ]

        op = res["open_position"]
        open_pos_js = None
        if op:
            entry_idx = len(slim_bars) - 1
            for idx in range(len(slim_bars) - 1, -1, -1):
                if slim_bars[idx]["datetime"] == op["entry_time"]:
                    entry_idx = idx
                    break
            open_pos_js = {
                "dir": op["direction"],
                "tag": op["signal_tag"],
                "reason": res["bars"][entry_idx].get("signal_reason", ""),
                "entryTime": op["entry_time"],
                "entryIdx": entry_idx,
                "entry": op["entry_price"],
                "sl": op["current_stop_loss"],
                "tp": op["take_profit"],
                "oz": op["ounces"],
                "riskUsd": round(res["summary"]["final_equity"] * cfg.risk_per_trade_pct / 100.0, 2),
            }

        s = res["summary"]
        return {
            "engine": "python_unified",
            "market": market,
            "currency": "¥" if is_cny else "$",
            "unit": "克" if is_cny else "盎司",
            "updated_at": updated_at,
            "last_alert": last_alert,
            "live_state_position": live_pos,
            "matches_live_monitor": matches_live,
            "monitor_config": {
                "tf": MONITOR_INTERVAL,
                **MONITOR_CFG.to_dict(),
            },
            "bars": slim_bars,
            "trades": trades_js,
            "openPos": open_pos_js,
            "diagnosis": res["live_diagnosis"],
            "summary": {
                "finalEq": s["final_equity"],
                "netProfit": s["net_profit_usd"],
                "retPct": s["return_pct"],
                "cagrPct": s["cagr_pct"],
                "calmar": s["calmar_ratio"],
                "bhPct": s["buy_and_hold_return_pct"],
                "total": s["total_trades"],
                "winRate": s["true_win_rate_pct"],
                "avgR": s["expectancy_r"],
                "payoff": s["payoff_ratio"],
                "pf": s["profit_factor"],
                "maxDdPct": s["max_drawdown_pct"],
                "maxDdClosePct": s["max_drawdown_close_pct"],
                "totalFees": s["total_fees_usd"],
                "maxUwDays": s["max_underwater_days"],
                "dcaHints": s["dca_hint_count"],
            },
        }

    def get_snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "updated_at": self.updated_at,
                "last_alert": self.last_alert_summary,
                "active_position": self.state.get("active_position"),
                "datasets": self.datasets,
            }

    def render_html(self) -> bytes:
        with self.lock:
            html = HTML_TEMPLATE.replace("__DATASETS_JSON__", json.dumps(self.datasets, ensure_ascii=False))
        return html.encode("utf-8")


ENGINE: Optional[GoldLiveEngine] = None


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, obj: Dict[str, Any], status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        assert ENGINE is not None
        path = self.path.split("?")[0]
        if path in ("/", "/index.html", "/dashboard.html"):
            body = ENGINE.render_html()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/data":
            self._send_json(ENGINE.get_snapshot())
        elif path == "/api/refresh":
            self._send_json(ENGINE.refresh_all(force_remote=True))
        elif path == "/api/alerts":
            self._send_json({"alerts": read_recent_alerts(30), "active_position": ENGINE.state.get("active_position")})
        elif path == "/api/config":
            self._send_json({"tf": MONITOR_INTERVAL, "source": MONITOR_SOURCE, "config": MONITOR_CFG.to_dict()})
        elif path == "/api/macro":
            self._send_json(ENGINE.refresh_macro(force_remote=False))
        elif path == "/api/macro/refresh":
            self._send_json(ENGINE.refresh_macro(force_remote=True))
        elif path == "/api/db-info":
            self._send_json({"datasets": list_datasets()})
        else:
            self._send_json({"error": "Not Found"}, status=404)

    def do_POST(self) -> None:
        assert ENGINE is not None
        path = self.path.split("?")[0]
        if path == "/api/backtest":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                req = json.loads(raw.decode("utf-8"))
                out = ENGINE.run_api_backtest(req)
                self._send_json(out)
            except Exception as e:
                self._send_json({"error": str(e)}, status=400)
        elif path == "/api/macro/toggle":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                req = json.loads(raw.decode("utf-8"))
                out = ENGINE.set_news_gate(bool(req.get("enabled", True)))
                self._send_json(out)
            except Exception as e:
                self._send_json({"error": str(e)}, status=400)
        else:
            self._send_json({"error": "Not Found"}, status=404)


def monitor_loop(engine: GoldLiveEngine) -> None:
    last_slot_key = ""
    while True:
        now = datetime.now(CST)
        slot_key = now.strftime("%Y-%m-%d %H:%M")
        if now.minute % 3 == 1 and slot_key != last_slot_key:
            last_slot_key = slot_key
            full_refresh = now.minute in (1, 16, 31, 46)
            ivs = ("15m", "1h", "4h", "1d") if full_refresh else ("15m", "1h", "4h")
            print(f"[定时巡检] {now.strftime('%H:%M:%S')} 正在单源增量拉取 {'/'.join(ivs)} 并推进 {MONITOR_INTERVAL.upper()} 状态机...")
            try:
                if full_refresh:
                    engine.refresh_macro(force_remote=True)
                snap = engine.refresh_all(force_remote=True, intervals=ivs)
                p = snap["datasets"].get(MONITOR_INTERVAL, [{}])[-1].get("close", 0)
                pos = snap.get("active_position")
                pos_txt = f"持仓中({pos['side']} @ ${pos['entry_price']}, 止损${pos['stop_loss']})" if pos else "空仓"
                print(f"[定时巡检完成] 最新伦敦金: ${p} | {MONITOR_INTERVAL.upper()}状态机: {pos_txt}")
            except Exception as e:
                print(f"[定时巡检异常] {e}")
        time.sleep(15)


def main() -> None:
    global ENGINE
    parser = argparse.ArgumentParser(description="国际黄金 V2.1 统一后端看板 + 独立状态机静音盯盘服务")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--test-notify", action="store_true")
    parser.add_argument("--check-once", action="store_true")
    args = parser.parse_args()

    if args.test_notify:
        ok = send_mac_notification(
            title="国际黄金 V2.1 盯盘服务测试（静音）",
            subtitle="增量游标状态机 · 三端Python统一引擎",
            message="已修复追溯止损与休眠过期信号问题，通知完全静音。",
        )
        print("测试通知发送成功！" if ok else "测试通知发送失败。")
        return

    ENGINE = GoldLiveEngine()
    print("=" * 76)
    print("  国际黄金 (XAU/USD) V2.1 统一后端看板 & 增量游标持仓状态机盯盘服务")
    print(f"  看板访问地址 : http://127.0.0.1:{args.port}  (直连 Python /api/backtest)")
    print("  存储底座     : SQLite (data/market.db, WAL并发安全, 单源隔离零混拼)")
    print("  后台监控策略 : V3 风险前沿 (4H顺势突破 + 关1D过滤 + 仅做多 + 宽止损3.0 + 紧吊灯2.0 + 不封顶)")
    print("  防误报机制   : 增量 last_checked_closed_ts 游标 + 休眠30分钟过期拦截 (每3分钟盯紧4H止损)")
    print("=" * 76)

    ENGINE.refresh_macro(force_remote=True)
    ENGINE.refresh_all(force_remote=True)
    if args.check_once:
        snap = ENGINE.get_snapshot()
        print(f"单次检查完成 | 更新: {snap['updated_at']} | 状态机持仓: {snap['active_position']}")
        return

    t = threading.Thread(target=monitor_loop, args=(ENGINE,), daemon=True)
    t.start()

    server = ThreadingHTTPServer(("127.0.0.1", args.port), DashboardHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止 V2.1 黄金实时看板与盯盘服务。")
        server.server_close()


if __name__ == "__main__":
    main()
