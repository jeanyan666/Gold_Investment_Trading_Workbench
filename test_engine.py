#!/usr/bin/env python3
"""
全面自动化回归测试 (test_engine.py)
覆盖所有核心风控、撮合、聚合与实盘状态机不变式：
1. 实盘状态机 (step_live_state_machine) 在真实 dukascopy_xau 4H (tp=0 不封顶主力配置) 逐根重放，
   与回测引擎 (run_backtest) 100% 逐笔完全一致（0 笔提前追溯出场）。
2. 休眠唤醒过期信号拦截：超过 STALE_ENTRY_MAX_SEC 的旧开仓信号被正确跳过，不追单。
3. 未收盘实时 K 线双重验证：
   - 盘中极端冲高绝不提前推进止损线；
   - 盘中跌穿既有止损线必须立即平仓并触发 EXIT 提醒事件；
   - 回测引擎传入 now_ts 时，未收盘 K 线绝不触发新开仓信号（与看板 API 严格对齐）。
4. Walk-Forward 预热期隔离 (eval_start_ts)：预热段内绝不开仓、绝不占住正式评估期仓位。
5. 保守盘中最大回撤：能准确捕获单根 K 线先冲高再回撤的峰值到谷值回撤，不漏算。
6. 高周期聚合 (aggregate_bars)：纽约 17:00 日切消灭周日残柱、过滤残缺 4H 桶、保留 Bid/Ask。
7. 真实 Bid/Ask 变动点差撮合：多头按 Ask 买入、按 Bid 触发止损（即使中间价未破止损）。
"""

from __future__ import annotations

from datetime import datetime, timezone

from storage import query_bars, aggregate_bars
from strategy import StrategyConfig, enrich_indicators_and_signals
from backtest import (
    run_backtest,
    run_rolling_walk_forward,
    run_random_entry_benchmark,
    run_block_bootstrap,
    compute_deflated_sharpe_ratio,
)
from live_server import step_live_state_machine
from macro_feed import classify_event_tier, evaluate_news_risk


def test_state_machine_matches_backtest_dukascopy_4h() -> None:
    """在真实纯净 dukascopy_xau 4H (2020~2026) 上，用当前主力 tp=0 配置逐根重放并逐笔核对"""
    bars_4h = query_bars("dukascopy_xau", "4h")[-3500:]
    bars_1d = query_bars("dukascopy_xau", "1d")
    assert len(bars_4h) >= 1000, "dukascopy_xau 4h 样本不足"

    for label, use_mtf in (("4H-3(含1D过滤)", True), ("4H无1D过滤", False)):
        cfg = StrategyConfig(
            mode="trend_breakout",
            session_filter=False,
            mtf_filter=use_mtf,
            mtf_strict=False,
            allow_long=True,
            allow_short=False,
            breakeven_trigger_atr=1.6,
            trailing_atr_mult=3.0,
            tp_atr_mult=0.0,
        )
        htf = bars_1d if use_mtf else None
        bt = run_backtest(bars_4h, cfg, htf_bars=htf)
        bt_trades = bt["trades"]
        assert len(bt_trades) >= 15, f"{label} 测试样本交易数太少: {len(bt_trades)}"

        state = {
            "version": 2.1,
            "last_processed_closed_ts": int(bars_4h[140]["close_ts"]),
            "active_position": None,
            "seen_events": [],
            "paper_equity": cfg.initial_capital,
            "closed_live_trades": [],
        }
        window = 500
        for i in range(141, len(bars_4h)):
            sub_bars = bars_4h[max(0, i - window) : i + 1]
            now_ts = int(bars_4h[i]["close_ts"]) + 60
            step_live_state_machine(state, sub_bars, htf, cfg, now_ts=now_ts, stale_entry_max_sec=1800)

        sm_trades = state["closed_live_trades"]
        assert len(sm_trades) == len(bt_trades), f"[{label}] 笔数不一致: 状态机={len(sm_trades)} vs 回测={len(bt_trades)}"

        mismatches = 0
        for k, (st_t, bt_t) in enumerate(zip(sm_trades, bt_trades), 1):
            same_entry = st_t["entry_time"] == bt_t["entry_time"] and abs(st_t["entry_price"] - bt_t["entry_price"]) <= 0.05
            same_exit = st_t["exit_time"] == bt_t["exit_time"] and abs(st_t["exit_price"] - bt_t["exit_price"]) <= 0.10
            if not (same_entry and same_exit):
                mismatches += 1
                print(f"  [{label} 差异 #{k}] 状态机: {st_t['entry_time']}@{st_t['entry_price']} -> {st_t['exit_time']}@{st_t['exit_price']} ({st_t['exit_reason']})")
                print(f"                  回测:   {bt_t['entry_time']}@{bt_t['entry_price']} -> {bt_t['exit_time']}@{bt_t['exit_price']} ({bt_t['exit_reason']})")
        assert mismatches == 0, f"[{label}] 存在 {mismatches} 笔状态机与回测不一致！"
        print(f"[PASS] 测试1({label})通过：dukascopy_xau 4H 连续 3500 根逐根重放共 {len(sm_trades)} 笔交易，100% 逐笔一致！")


def test_stale_sleep_entry_protection() -> None:
    """模拟休眠 4 小时唤醒：旧的 4H 开仓信号距今已超过 30 分钟，不应追单开仓"""
    bars_4h = query_bars("dukascopy_xau", "4h")[-1500:]
    cfg = StrategyConfig(mode="trend_breakout", session_filter=False, mtf_filter=False, allow_long=True, allow_short=False, tp_atr_mult=0.0)
    bt = run_backtest(bars_4h, cfg)
    assert bt["trades"], "测试样本需至少包含 1 笔交易"
    first_entry_idx = bt["trades"][0]["entry_idx"]

    state = {
        "last_processed_closed_ts": int(bars_4h[first_entry_idx - 2]["close_ts"]),
        "active_position": None,
        "seen_events": [],
        "paper_equity": 10000.0,
        "closed_live_trades": [],
    }
    now_ts = int(bars_4h[first_entry_idx]["close_ts"]) + 4 * 3600
    step_live_state_machine(state, bars_4h[: first_entry_idx + 1], None, cfg, now_ts=now_ts, stale_entry_max_sec=1800)
    assert state["active_position"] is None, "过期 4 小时的旧信号不应触发开仓！"
    assert state["last_processed_closed_ts"] == int(bars_4h[first_entry_idx]["close_ts"])
    print("[PASS] 测试2通过：休眠 4 小时唤醒后的过期 4H 开仓信号已被正确拦截！")


def test_forming_bar_stop_advance_and_immediate_exit() -> None:
    """双重验证未收盘 K 线：1) 盘中冲高绝不提前推止损；2) 盘中触及止损立即平仓发通知；3) 回测引擎不因未收盘 K 线开新仓"""
    bars_4h = query_bars("dukascopy_xau", "4h")[-1500:]
    cfg = StrategyConfig(mode="trend_breakout", session_filter=False, mtf_filter=False, tp_atr_mult=0.0)
    ref_last = bars_4h[-2]
    base_sl = round(ref_last["close"] - 40.0, 2)

    def _make_state():
        return {
            "last_processed_closed_ts": int(ref_last["close_ts"]),
            "active_position": {
                "side": "LONG", "direction": 1, "signal_tag": "测试", "signal_reason": "",
                "entry_time": ref_last["datetime"], "entry_open_ts": int(ref_last["open_ts"]),
                "entry_close_ts": int(ref_last["close_ts"]), "last_checked_closed_ts": int(ref_last["close_ts"]),
                "entry_price": ref_last["close"], "entry_atr": 20.0,
                "initial_sl": base_sl, "stop_loss": base_sl,
                "be_price": ref_last["close"], "take_profit": None, "ounces": 2.0,
                "risk_usd": 100.0, "moved_to_be": False,
                "highest_since_entry": ref_last["close"], "lowest_since_entry": ref_last["close"],
            },
            "seen_events": [], "paper_equity": 10000.0, "closed_live_trades": [],
        }

    # Part A: 未收盘 K 线极端冲高，不推进止损
    forming_up = dict(bars_4h[-1])
    forming_up["open"] = ref_last["close"]
    forming_up["high"] = ref_last["close"] + 250.0
    forming_up["low"] = ref_last["close"] - 5.0
    forming_up["close"] = ref_last["close"] + 150.0
    now_ts = int(forming_up["open_ts"]) + 1800  # 未收盘
    st_a = _make_state()
    ev_a = step_live_state_machine(st_a, bars_4h[:-1] + [forming_up], None, cfg, now_ts=now_ts)
    assert st_a["active_position"] is not None
    assert st_a["active_position"]["stop_loss"] == base_sl, "未收盘 K 线不应提前推进止损线！"
    assert len(ev_a) == 0

    # Part B: 未收盘 K 线盘中跌破止损线，必须立即平仓并产出 EXIT 通知
    forming_hit = dict(bars_4h[-1])
    forming_hit["open"] = ref_last["close"]
    forming_hit["high"] = ref_last["close"] + 10.0
    forming_hit["low"] = base_sl - 12.0  # 明确跌穿止损价！
    forming_hit["close"] = base_sl - 8.0
    st_b = _make_state()
    ev_b = step_live_state_machine(st_b, bars_4h[:-1] + [forming_hit], None, cfg, now_ts=now_ts)
    assert st_b["active_position"] is None, "未收盘 K 线盘中跌穿止损必须立即平仓！"
    assert len(st_b["closed_live_trades"]) == 1, "应记录 1 笔平仓交易！"
    assert len(ev_b) == 1 and str(ev_b[0].get("event_key", "")).startswith("EXIT|"), f"应发出 1 条 EXIT 提醒，实际: {ev_b}"

    # Part C: 回测引擎 (看板 API) 传入 now_ts 时，未收盘 K 线不得触发新开仓信号
    bt_all = run_backtest(bars_4h, cfg)
    assert bt_all["trades"], "需存在至少一笔测试交易"
    entry_idx = bt_all["trades"][0]["entry_idx"]
    entry_bar = bars_4h[entry_idx]
    forming_now = int(entry_bar["open_ts"]) + 600  # 让该根开仓 K 线处于未收盘状态
    bt_forming = run_backtest(bars_4h[: entry_idx + 1], cfg, now_ts=forming_now)
    assert bt_forming["open_position"] is None, "未收盘末根 K 线绝不应在看板/回测里触发新开仓！"
    bt_closed = run_backtest(bars_4h[: entry_idx + 1], cfg, now_ts=int(entry_bar["close_ts"]) + 1)
    assert bt_closed["open_position"] is not None, "K 线收盘后应正常确认开仓！"
    print("[PASS] 测试3通过：未收盘 K 线不提前推止损、盘中触损立即平仓发通知、且不在看板触发未确认开仓！")


def test_eval_start_ts_prevents_warmup_ghost_position() -> None:
    """验证 eval_start_ts 彻底杜绝预热段持仓延续进正式评估期占仓"""
    bars_4h = query_bars("dukascopy_xau", "4h")[-1500:]
    cfg = StrategyConfig(mode="trend_breakout", session_filter=False, mtf_filter=False, tp_atr_mult=0.0)
    full = run_backtest(bars_4h, cfg)
    t0 = full["trades"][0]
    # 把评估起点放在第 1 笔交易的持仓中段（entry_idx + 1）
    eval_ts = int(bars_4h[t0["entry_idx"] + 1]["open_ts"])
    iso = run_backtest(bars_4h, cfg, eval_start_ts=eval_ts)
    for t in iso["trades"]:
        assert int(bars_4h[t["entry_idx"]]["open_ts"]) >= eval_ts, "eval_start_ts 之前不应发生任何开仓！"
    assert not any(t["entry_idx"] == t0["entry_idx"] for t in iso["trades"])
    print("[PASS] 测试4通过：eval_start_ts 严格隔离预热段，无预热持仓穿透占仓！")


def test_conservative_intrabar_drawdown_catches_spike_drop() -> None:
    """验证单根 K 线先大涨再大跌时，保守盘中最大回撤会纳入当根有利峰值，不漏算回撤"""
    bars_4h = query_bars("dukascopy_xau", "4h")[-1500:]
    cfg = StrategyConfig(mode="trend_breakout", session_filter=False, mtf_filter=False, tp_atr_mult=0.0)
    bt0 = run_backtest(bars_4h, cfg)
    assert bt0["trades"]
    t0 = bt0["trades"][0]
    # 在第 1 笔持仓的下一根 K 线人为制造“先暴涨 +$300 再回落到不触发止损的入场价附近”
    mod = [dict(b) for b in bars_4h[: t0["entry_idx"] + 2]]
    spike_bar = mod[-1]
    spike_bar["high"] = t0["entry_price"] + 300.0
    spike_bar["low"] = t0["entry_price"]
    spike_bar["close"] = t0["entry_price"] + 5.0
    bt_spike = run_backtest(mod, cfg)
    assert bt_spike["summary"]["max_drawdown_pct"] > bt_spike["summary"]["max_drawdown_close_pct"] + 2.0, (
        f"应捕获单根冲高回落回撤！intrabar={bt_spike['summary']['max_drawdown_pct']}%, close={bt_spike['summary']['max_drawdown_close_pct']}%"
    )
    print(
        f"[PASS] 测试5通过：单根冲高回落盘中回撤已被准确捕获 "
        f"(保守盘中 {bt_spike['summary']['max_drawdown_pct']:.2f}% vs 收盘 {bt_spike['summary']['max_drawdown_close_pct']:.2f}%)！"
    )


def test_aggregate_bars_ny_close_and_completeness() -> None:
    """验证 NY 17:00 日切消灭周日残柱、过滤残缺 4H 桶，并正确聚合 Bid/Ask"""
    # 构造：周日 22:00/23:00 UTC (2根) + 周一 00:00~20:00 UTC (21根) -> 纽约 17:00 日切应合成 1 根完整周一 1d 柱 (23根)，0 根周日柱！
    sun_22 = int(datetime(2025, 6, 1, 22, 0, tzinfo=timezone.utc).timestamp())  # 周日夏令时 NY 18:00
    synth_1h = []
    for k in range(23):
        ts = sun_22 + k * 3600
        p = 3000.0 + k
        synth_1h.append({
            "open_ts": ts, "close_ts": ts + 3600,
            "open": p, "high": p + 2.0, "low": p - 1.0, "close": p + 1.0, "volume": 10.0,
            "bid_open": p - 0.2, "bid_high": p + 1.8, "bid_low": p - 1.2, "bid_close": p + 0.8,
            "ask_open": p + 0.2, "ask_high": p + 2.2, "ask_low": p - 0.8, "ask_close": p + 1.2,
            "source": "dukascopy_xau",
        })
    d_bars, d_stats = aggregate_bars(synth_1h, "1d", min_bars=12, ny_close_daily=True, return_stats=True)
    assert len(d_bars) == 1, f"周日+周一应合并为 1 根纽约收盘日线，实际 {len(d_bars)} 根"
    assert d_bars[0]["bar_count"] == 23
    assert abs(d_bars[0]["bid_low"] - (3000.0 - 1.2)) < 1e-6
    assert abs(d_bars[0]["ask_high"] - (3022.0 + 2.2)) < 1e-6

    h4_bars, h4_stats = aggregate_bars(synth_1h, "4h", min_bars=3, return_stats=True)
    # 周日 22:00/23:00 桶只有 2 根 (< 3)，应被剔除；周一 20:00 桶只有 1 根，也应被剔除；00/04/08/12/16 共 5 根满 4h 桶保留
    assert h4_stats["dropped_incomplete"] == 2, f"应剔除 2 个残缺 4H 桶，实际: {h4_stats}"
    assert len(h4_bars) == 5 and all(b["bar_count"] == 4 for b in h4_bars)
    print("[PASS] 测试6通过：NY 17:00 日切零周日残柱、残缺 4H 桶已过滤、Bid/Ask 聚合准确！")


def test_real_bid_ask_execution() -> None:
    """验证 use_bid_ask=True 按真实 Ask 入场、按 Bid 触发止损（宽点差即使中间价未破止损也会真实打损）"""
    bars_4h = query_bars("dukascopy_xau", "4h")[-1500:]
    assert "bid_open" in bars_4h[0] and "ask_open" in bars_4h[0], "dukascopy_xau 需包含真实 Bid/Ask 字段"
    cfg = StrategyConfig(mode="trend_breakout", session_filter=False, mtf_filter=False, tp_atr_mult=0.0)
    bt_mid = run_backtest(bars_4h, cfg, use_bid_ask=False)
    bt_ba = run_backtest(bars_4h, cfg, use_bid_ask=True)
    assert bt_ba["trades"], "Bid/Ask 撮合应正常产生交易"

    # 校验首笔入场价严格等于入场 K 线的 ask_close
    t0 = bt_ba["trades"][0]
    e_bar = bars_4h[t0["entry_idx"]]
    assert abs(t0["entry_price"] - round(e_bar["ask_close"], 2)) <= 0.02, (
        f"多头应按真实 Ask 收盘价入场: actual={t0['entry_price']}, ask_close={e_bar['ask_close']}"
    )

    # 构造宽点差测试：下根 K 线中间价 low > sl，但 bid_low <= sl -> Bid/Ask 模式必须触发止损！
    mod = [dict(b) for b in bars_4h[: t0["entry_idx"] + 2]]
    sl = t0["initial_sl"]
    nxt = mod[-1]
    nxt["open"] = t0["entry_price"]
    nxt["bid_open"] = t0["entry_price"] - 0.5
    nxt["ask_open"] = t0["entry_price"] + 0.5
    nxt["low"] = sl + 1.5         # 中间价没碰到止损
    nxt["bid_low"] = sl - 1.0     # 但真实 Bid 因点差扩大打穿了止损！
    nxt["ask_low"] = sl + 4.0
    nxt["high"] = t0["entry_price"] + 5.0
    nxt["bid_high"] = t0["entry_price"] + 4.5
    nxt["ask_high"] = t0["entry_price"] + 5.5
    nxt["close"] = t0["entry_price"]
    nxt["bid_close"] = t0["entry_price"] - 0.5
    nxt["ask_close"] = t0["entry_price"] + 0.5

    r_ba = run_backtest(mod, cfg, use_bid_ask=True)
    assert len(r_ba["trades"]) == 1 and r_ba["open_position"] is None, "真实 Bid 打穿止损时必须出场！"
    r_mid = run_backtest(mod, cfg, use_bid_ask=False)
    assert r_mid["open_position"] is not None, "中间价未破止损时 mid 模式不会出场，正好体现 Bid/Ask 撮合的严格性！"
    print(f"[PASS] 测试7通过：真实 Bid/Ask 撮合生效（1500根测试: Mid={bt_mid['summary']['return_pct']:+.2f}% vs Bid/Ask={bt_ba['summary']['return_pct']:+.2f}%）！")


def test_trail_start_and_dir_signal_decoupling() -> None:
    """验证 trail_start_atr 与 breakeven_trigger_atr 彻底解耦，且 allow_short=False 时 dir_signal=-1 不再是死代码"""
    bars_4h = query_bars("dukascopy_xau", "4h")[-3000:]
    cfg_lo = StrategyConfig(allow_long=True, allow_short=False, breakeven_trigger_atr=0.0, trail_start_atr=1.5, trailing_atr_mult=2.5)
    en = enrich_indicators_and_signals(bars_4h, cfg_lo)
    assert any(b["dir_signal"] == -1 for b in en), "仅做多模式下 dir_signal=-1 仍应产出，供反向平仓判断！"
    assert all(b["raw_signal"] != -1 for b in en), "仅做多模式下 raw_signal 不应触发做空开仓！"

    # breakeven=0 关闭保本，但 trail_start_atr=1.0 与 3.5 应产生不同的吊灯移动止盈结果
    r_early = run_backtest(bars_4h, StrategyConfig(breakeven_trigger_atr=0.0, trail_start_atr=1.0, trailing_atr_mult=2.5, tp_atr_mult=0.0))
    r_late = run_backtest(bars_4h, StrategyConfig(breakeven_trigger_atr=0.0, trail_start_atr=3.5, trailing_atr_mult=2.5, tp_atr_mult=0.0))
    assert r_early["summary"]["return_pct"] != r_late["summary"]["return_pct"], "trail_start_atr 应独立控制吊灯启动！"
    print("[PASS] 测试8通过：trail_start_atr 与保本解耦、dir_signal 反向信号不再是死代码！")


def test_dual_direction_percentage_funding() -> None:
    """验证多空分设年化百分比融资费率：多头扣正费率、空头收负费率利息"""
    bars_4h = query_bars("dukascopy_xau", "4h")[-3000:]
    cfg0 = StrategyConfig(allow_long=True, allow_short=True, funding_rate_long_pct=0.0, funding_rate_short_pct=0.0)
    cfg_fund = StrategyConfig(allow_long=True, allow_short=True, funding_rate_long_pct=5.0, funding_rate_short_pct=-2.0)
    r0 = run_backtest(bars_4h, cfg0, use_bid_ask=True)
    rf = run_backtest(bars_4h, cfg_fund, use_bid_ask=True)
    long_swaps = [t["swap_cost_usd"] for t in rf["trades"] if t["side"] == "LONG" and t["hold_days"] > 0]
    short_swaps = [t["swap_cost_usd"] for t in rf["trades"] if t["side"] == "SHORT" and t["hold_days"] > 0]
    assert long_swaps and all(s > 0 for s in long_swaps), "多头 5% 年化融资成本必须为正扣费！"
    assert short_swaps and all(s < 0 for s in short_swaps), "空头 -2% 年化费率必须为负（利息收入）！"
    assert rf["summary"]["long_pnl_usd"] < r0["summary"]["long_pnl_usd"]
    assert rf["summary"]["short_pnl_usd"] > r0["summary"]["short_pnl_usd"]
    print("[PASS] 测试9通过：多空分设年化百分比融资费率准确生效（多头扣息、空头收息）！")


def test_rolling_wf_boundary_settlement_and_sl_grid() -> None:
    """验证 settle_at_end 正确结算边界未平仓，且 run_rolling_walk_forward 支持 sl_grid + calmar"""
    bars_4h = query_bars("dukascopy_xau", "4h")[-5000:]
    cfg = StrategyConfig(allow_long=True, allow_short=False, tp_atr_mult=0.0)
    # 截断在某笔持仓中段，验证 settle_at_end=True 结算该笔而不丢单
    full = run_backtest(bars_4h, cfg)
    t0 = full["trades"][0]
    mid_cut = t0["entry_idx"] + 2
    assert mid_cut < t0["exit_idx"] or len(bars_4h) > mid_cut
    r_drop = run_backtest(bars_4h[: mid_cut + 1], cfg, settle_at_end=False)
    r_settle = run_backtest(bars_4h[: mid_cut + 1], cfg, settle_at_end=True)
    if r_drop["open_position"] is not None:
        assert r_settle["open_position"] is None
        assert len(r_settle["trades"]) == len(r_drop["trades"]) + 1
        assert r_settle["trades"][-1]["exit_reason"] == "窗口期末结算"

    rwf = run_rolling_walk_forward(
        bars_4h, cfg, train_days=365, test_days=180,
        sl_grid=(2.0, 3.0), trail_grid=(2.0, 3.0),
        objective="calmar", min_train_trades=5, use_bid_ask=True,
    )
    assert len(rwf["folds"]) >= 2 and rwf["oos_total_trades"] > 0
    assert all("chosen_sl" in f and "oos_max_dd_pct" in f for f in rwf["folds"])
    print(f"[PASS] 测试10通过：边界未平仓自动结算 + sl_grid Calmar 滚动 WF 正常产出 ({len(rwf['folds'])}折, {rwf['oos_total_trades']}笔)！")


def test_statistical_benchmarks_random_bootstrap_dsr() -> None:
    """验证随机入场基准、环形 Block Bootstrap 和 Deflated Sharpe Ratio 正常输出"""
    bars_4h = query_bars("dukascopy_xau", "4h")[-4000:]
    cfg = StrategyConfig(allow_long=True, allow_short=False, sl_atr_mult=3.0, trailing_atr_mult=2.0, tp_atr_mult=0.0)
    res = run_backtest(bars_4h, cfg, use_bid_ask=True)
    rb = run_random_entry_benchmark(bars_4h, cfg, n_trials=6, seed=7, use_bid_ask=True)
    assert 0.0 < rb["p_value_expectancy_r"] <= 1.0
    bb = run_block_bootstrap(res["trades"], n_resamples=200, block_size=4, seed=7)
    assert 0.0 <= bb["prob_positive_r"] <= 1.0 and bb["max_loss_streak_p95"] >= 1
    dsr = compute_deflated_sharpe_ratio(res["equity_curve"], n_trials=50)
    assert 0.0 <= dsr["dsr_prob"] <= 1.0 and dsr["n_days"] >= 30
    print(f"[PASS] 测试11通过：随机入场基准(p={rb['p_value_expectancy_r']}) + Block Bootstrap(P>0={bb['prob_positive_r']}) + DSR({dsr['dsr_prob']}) 全部通过！")


def test_plan_a_news_gate_and_tier_classification() -> None:
    """验证方案A新闻风控：1) Tier-1精准识别；2) 前2h~后1h拦截新开仓；3) 持仓前1h发预警但绝不收紧止损"""
    assert classify_event_tier("Non-Farm Employment Change", "High", "USD") == 1
    assert classify_event_tier("美国11月季调后非农就业人口(万人)", "High", "美国") == 1
    assert classify_event_tier("美国11月未季调CPI年率", "High", "美国") == 1
    assert classify_event_tier("美联储FOMC公布利率决议", "High", "美国") == 1
    assert classify_event_tier("密歇根大学1年通胀预期初值", "High", "美国") == 2
    assert classify_event_tier("黄仁勋出席参议院听证会", "High", "美国") == 3

    bars_4h = query_bars("dukascopy_xau", "4h")[-1500:]
    cfg = StrategyConfig(mode="trend_breakout", session_filter=False, mtf_filter=False, allow_long=True, allow_short=False, tp_atr_mult=0.0)
    bt = run_backtest(bars_4h, cfg)
    entry_idx = bt["trades"][0]["entry_idx"]
    entry_close_ts = int(bars_4h[entry_idx]["close_ts"])

    # 在开仓 K 线收盘后 45 分钟放一个核弹级 CPI 事件 -> 处于前2h保护窗 + 前1h预警窗
    cpi_ev = [{"event_id": "test_cpi", "event_ts": entry_close_ts + 45 * 60, "datetime": "2026-12-10 21:30", "title": "美国CPI年率", "tier": 1}]
    now_ts = entry_close_ts + 60
    risk = evaluate_news_risk(cpi_ev, now_ts)
    assert risk["block_new_entry"] is True and risk["warn_event"] is not None

    # 1) 空仓状态机在保护窗内必须拦截本次开仓，但推进游标并产出 BLOCKED_ENTRY 通知
    st_flat = {
        "last_processed_closed_ts": int(bars_4h[entry_idx - 1]["close_ts"]),
        "active_position": None, "seen_events": [], "paper_equity": 10000.0, "closed_live_trades": [],
    }
    evs_flat = step_live_state_machine(st_flat, bars_4h[: entry_idx + 1], None, cfg, now_ts=now_ts, news_risk=risk)
    assert st_flat["active_position"] is None, "方案A保护窗内绝不允许新开仓！"
    assert any(e["event_key"].startswith("BLOCKED_ENTRY|") for e in evs_flat), f"应发出拦截提醒: {evs_flat}"
    assert any(e["event_key"].startswith("NEWS_WARN|") for e in evs_flat), f"应发出前1h预警: {evs_flat}"

    # 2) 持仓状态机在数据前 45 分钟只发浮盈复核预警，绝不自动收紧止损线
    ref = bars_4h[entry_idx]
    orig_sl = round(ref["close"] - 90.0, 2)
    st_hold = {
        "last_processed_closed_ts": int(ref["close_ts"]),
        "active_position": {
            "side": "LONG", "direction": 1, "signal_tag": "测试", "signal_reason": "",
            "entry_time": ref["datetime"], "entry_open_ts": int(ref["open_ts"]),
            "entry_close_ts": int(ref["close_ts"]), "last_checked_closed_ts": int(ref["close_ts"]),
            "entry_price": ref["close"], "entry_atr": 30.0,
            "initial_sl": orig_sl, "stop_loss": orig_sl, "be_price": ref["close"],
            "take_profit": None, "ounces": 1.0, "risk_usd": 100.0, "moved_to_be": False,
            "highest_since_entry": ref["close"], "lowest_since_entry": ref["close"],
        },
        "seen_events": [], "paper_equity": 10000.0, "closed_live_trades": [],
    }
    evs_hold = step_live_state_machine(st_hold, bars_4h[: entry_idx + 1], None, cfg, now_ts=now_ts, news_risk=risk)
    assert st_hold["active_position"] is not None
    assert st_hold["active_position"]["stop_loss"] == orig_sl, "方案A持仓期绝不可自动收紧止损！"
    assert any(e["event_key"].startswith("NEWS_WARN|") and "复核" in e["subtitle"] for e in evs_hold)
    print("[PASS] 测试12通过：方案A核弹数据识别、前2h禁开仓拦截、持仓前1h预警且不收紧止损全部验证通过！")


def test_jicunjin_1d_asymmetric_fees_and_dca() -> None:
    """验证银行积存金1D模式：上海金清洗质量、EMA(50,150)+1%防抖零隔日打脸、买0%/卖0.5%费率、期末结算扣税与1x满仓防负现金"""
    from datetime import timedelta

    sge_bars = query_bars("sge_au9999", "1d")
    assert len(sge_bars) >= 5000, f"上海金 Au9999 日线数据不足: {len(sge_bars)}"
    cst = timezone(timedelta(hours=8))
    sample_close_dt = datetime.fromtimestamp(sge_bars[-1]["close_ts"], tz=cst)
    assert sample_close_dt.hour == 15 and sample_close_dt.minute == 30, f"上海金日线收盘应为15:30 CST, 实际: {sample_close_dt}"

    # 校验 12 根正常日乌龙错价影线均已清洗，且 2026-03-19 真实剧烈波动日未被误伤
    for b in sge_bars:
        blo, bhi = min(b["open"], b["close"]), max(b["open"], b["close"])
        body_chg = abs(b["close"] - b["open"]) / max(b["open"], 1e-6) * 100.0
        if body_chg < 4.0:
            assert (blo - b["low"]) / blo <= 0.0801, f"存在未清洗异常下影线: {b['datetime']} {b}"
            assert (b["high"] - bhi) / bhi <= 0.0801, f"存在未清洗异常上影线: {b['datetime']} {b}"
    bar_0319 = [b for b in sge_bars if b["datetime"].startswith("2026-03-19")]
    assert bar_0319 and bar_0319[0]["high"] > 1150.0, "2026-03-19 真实剧烈波动日不应被误清洗！"

    cfg100 = StrategyConfig(
        mode="jicunjin_1d", ema_fast=50, ema_slow=150, dca_ema_period=20, jicunjin_buffer_pct=1.0,
        max_leverage=1.0, max_position_alloc_pct=100.0,
        buy_fee_pct=0.0, sell_fee_pct=0.5,
        spread_slippage_usd=0.0, allow_long=True, allow_short=False,
    )
    cfg65 = StrategyConfig(
        mode="jicunjin_1d", ema_fast=50, ema_slow=150, dca_ema_period=20, jicunjin_buffer_pct=1.0,
        max_leverage=1.0, max_position_alloc_pct=65.0,
        buy_fee_pct=0.0, sell_fee_pct=0.5,
        spread_slippage_usd=0.0, allow_long=True, allow_short=False,
    )
    r100 = run_backtest(sge_bars, cfg100)
    r65 = run_backtest(sge_bars, cfg65)
    s100, s65 = r100["summary"], r65["summary"]

    assert 10 <= s100["total_trades"] <= 25, f"EMA(50,150)+1%防抖应为极低频, 实际: {s100['total_trades']}"
    assert min(t["hold_days"] for t in r100["trades"]) >= 15.0, "防抖缓冲带应彻底消灭1天隔日打脸单！"
    assert s100["buy_and_hold_max_dd_pct"] < 50.0, f"清洗乌龙针后买持最大回撤应恢复至~46.7%, 实际: {s100['buy_and_hold_max_dd_pct']}"
    assert s100["total_fees_usd"] > 0 and s100["max_underwater_days"] > 0
    assert s65["max_drawdown_pct"] < s100["max_drawdown_pct"], "65%平衡档回撤必须显著小于100%满仓档！"
    assert "¥" in r100["live_diagnosis"]["action"] and "克" in r100["live_diagnosis"]["action"], "后端诊断应适配人民币元/克！"

    # 检验 0 费回踩定投提示至少间隔 5 个交易日
    dca_idxs = [i for i, b in enumerate(r100["bars"]) if b.get("dca_hint")]
    assert len(dca_idxs) >= 50, f"23年牛市应产出足够多 0 费回踩定投提示, 实际: {len(dca_idxs)}"
    for a, b in zip(dca_idxs, dca_idxs[1:]):
        assert b - a >= 5, f"定投提示间隔不足5根K线: {a} -> {b}"

    # 校验单笔交易手续费严格等于 0% 买 + 0.5% 卖总额，且 settle_at_end=True 期末结算也严格扣卖税
    t0 = r100["trades"][0]
    expected_sell_fee = round(t0["exit_price"] * t0["ounces"] * 0.005, 2)
    assert abs(t0["fee_usd"] - expected_sell_fee) <= 0.02, f"卖出税核验偏差: {t0['fee_usd']} vs {expected_sell_fee}"

    mid_cut = t0["entry_idx"] + 5
    r_settle = run_backtest(sge_bars[: mid_cut + 1], cfg100, settle_at_end=True)
    ts_last = r_settle["trades"][-1]
    assert ts_last["exit_reason"] == "窗口期末结算" and ts_last["fee_usd"] > 0, "settle_at_end 期末结算必须扣减卖出税！"

    # 校验非 jicunjin_1d 模式下 1x 满仓 + buy_fee_pct > 0 不会扣出负现金
    cfg_tb_fee = StrategyConfig(
        mode="trend_breakout", max_leverage=1.0, buy_fee_pct=0.5, sell_fee_pct=0.5,
        risk_per_trade_pct=50.0, spread_slippage_usd=0.0,
    )
    r_tb = run_backtest(sge_bars[-600:], cfg_tb_fee)
    assert r_tb["summary"]["final_equity"] > 0

    print(
        f"[PASS] 测试13通过：上海金清洗(买持DD-{s100['buy_and_hold_max_dd_pct']}%) + EMA(50,150)+1%防抖(满仓+{s100['return_pct']}%/DD-{s100['max_drawdown_pct']}%/最短{min(t['hold_days'] for t in r100['trades']):.0f}天) + 期末扣税与防负现金全部验证通过！"
    )


def test_eastmoney_1d_ny_close_and_3bar_breakout_latch() -> None:
    """验证1) eastmoney_xau 1D收盘已对齐纽约17:00(05:00/06:00 CST)消灭午夜提前收盘；2) 3根突破窗口避免首根ER不达标后永久踏空"""
    from datetime import timedelta

    em_1d = query_bars("eastmoney_xau", "1d")
    assert len(em_1d) >= 100
    cst = timezone(timedelta(hours=8))
    for b in em_1d[-30:]:
        cdt = datetime.fromtimestamp(b["close_ts"], tz=cst)
        assert cdt.hour in (5, 6) and cdt.minute == 0, f"eastmoney 1D收盘应为美东17:00(北京05/06点), 实际: {cdt}"

    # 构造合成行情：160根稳步上涨形成多头，接着25根横盘震荡压低ER，第1根小幅突破dc_upper(ER仍偏低)，第2根加速上涨ER达标 -> 3根窗口必须捕获！
    syn = []
    t0 = 1700000000
    price = 2000.0
    for i in range(180):
        if i < 140:
            price += 1.2
            o, h, l, c = price - 0.5, price + 1.0, price - 1.0, price
        elif i < 168:
            # 锯齿横盘震荡：制造高噪声以压低 ER，同时固定唐奇安上轨约 2171
            osc = 3.5 if i % 2 == 0 else -3.5
            c = 2167.0 + osc
            o = c - 0.5
            h = 2171.0
            l = 2163.0
        elif i == 168:
            # 第1根突破 2171.0，但只收 2171.5（净位移很小 -> ER < 0.22 被拦）
            o, h, l, c = 2169.0, 2172.0, 2168.5, 2171.5
        elif i == 169:
            # 第2根大阳线加速拉升，ER >= 0.22 达标！若用旧逻辑 prev_close <= prev_dc_upper 会永久踏空，3根窗口必须捕获！
            o, h, l, c = 2171.5, 2215.0, 2171.0, 2212.0
        else:
            price = 2212.0 + (i - 169) * 2.0
            o, h, l, c = price - 1.0, price + 2.0, price - 1.5, price
        syn.append({
            "timestamp": t0 + i * 14400, "open_ts": t0 + i * 14400, "close_ts": t0 + (i + 1) * 14400,
            "datetime": f"2024-01-{(i//6)+1:02d} {(i%6)*4:02d}:00", "open_dt": f"2024-01-{(i//6)+1:02d} {(i%6)*4:02d}:00",
            "open": round(o, 2), "high": round(h, 2), "low": round(l, 2), "close": round(c, 2), "volume": 100.0,
        })

    cfg = StrategyConfig(mode="trend_breakout", donchian_period=20, er_min=0.25, allow_long=True, allow_short=False)
    en = enrich_indicators_and_signals(syn, cfg)
    assert en[168]["raw_signal"] == 0, f"第1根突破ER={en[168]['er']}应未达标被拦"
    assert en[169]["raw_signal"] == 1, f"第2根加速突破(ER={en[169]['er']})必须由3根窗口成功捕获，杜绝永久踏空！"
    print(f"[PASS] 测试14通过：eastmoney 1D美东17:00日切对齐 + 3根突破窗口(首根ER={en[168]['er']}拦截 -> 次根ER={en[169]['er']}成功上车)！")


def test_cross_platform_ssl_corrupt_state_backup_and_backfill_errors() -> None:
    """验证3项P0可靠性修复：1) 非Mac环境无/etc/ssl/cert.pem不崩溃；2) 损坏state自动备份+原子写；3) 回填失败月份不再静默吞掉"""
    import tempfile
    from pathlib import Path
    from unittest.mock import patch
    import macro_feed
    import live_server
    import data_feed

    # 1. 模拟 Windows/Linux（无 /etc/ssl/cert.pem）下构建 SSL 上下文不崩溃
    with patch("macro_feed.os.path.exists", return_value=False):
        ctx = macro_feed._build_ssl_context()
        assert ctx is not None

    # 2. 模拟 monitor_state.json 写入中断损坏 -> _load_state 自动备份并告警；_save_state 原子写入无残留 .tmp
    with tempfile.TemporaryDirectory() as tmp:
        fake_state = Path(tmp) / "monitor_state.json"
        fake_state.write_text("{broken json...", encoding="utf-8")
        eng = object.__new__(live_server.GoldLiveEngine)
        with patch.object(live_server, "STATE_FILE", fake_state):
            st = eng._load_state()
            assert st["active_position"] is None
            corrupt_files = list(Path(tmp).glob("monitor_state.corrupt-*.json"))
            assert len(corrupt_files) == 1, "损坏的 monitor_state.json 必须被自动备份！"
            assert corrupt_files[0].read_text(encoding="utf-8") == "{broken json..."

            eng.state = st
            eng._save_state()
            assert fake_state.exists()
            assert not list(Path(tmp).glob("*.tmp")), "原子写入后不应残留 .tmp 文件！"
            assert isinstance(live_server.json.loads(fake_state.read_text(encoding="utf-8")), dict)

    # 3. 模拟 Dukascopy 单月拉取异常 -> 返回 failed_months 清单而不再静默吞异常
    with patch("data_feed.fetch_dukascopy_xau_1h_month", side_effect=RuntimeError("mock timeout")):
        res = data_feed.backfill_dukascopy_history(start_year=2025, end_year=2025)
        assert res["1h"] == 0 and len(res["failed_months"]) == 12
        assert res["failed_months"][0]["month"] == "2025-01" and "mock timeout" in res["failed_months"][0]["error"]

    print("[PASS] 测试15通过：跨平台SSL回退 + 状态文件原子写/损坏备份 + 回填失败月份清单 全部验证通过！")


if __name__ == "__main__":
    test_aggregate_bars_ny_close_and_completeness()
    test_state_machine_matches_backtest_dukascopy_4h()
    test_stale_sleep_entry_protection()
    test_forming_bar_stop_advance_and_immediate_exit()
    test_eval_start_ts_prevents_warmup_ghost_position()
    test_conservative_intrabar_drawdown_catches_spike_drop()
    test_real_bid_ask_execution()
    test_trail_start_and_dir_signal_decoupling()
    test_dual_direction_percentage_funding()
    test_rolling_wf_boundary_settlement_and_sl_grid()
    test_statistical_benchmarks_random_bootstrap_dsr()
    test_plan_a_news_gate_and_tier_classification()
    test_jicunjin_1d_asymmetric_fees_and_dca()
    test_eastmoney_1d_ny_close_and_3bar_breakout_latch()
    test_cross_platform_ssl_corrupt_state_backup_and_backfill_errors()
    print("\nALL 15 REGRESSION TESTS PASSED!")
