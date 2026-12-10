#!/usr/bin/env python3
"""
全面审计与严谨核验脚本 (research_audit_v2.py)
逐项验证代码审阅提出的全部关键质疑：
1. 修复聚合(NY 17:00 1D + min_bars=3 4H) + 保守盘中最大回撤 + 真实 Bid/Ask 变动点差撮合后的 23.6 年成绩；
2. 真实 Bid/Ask 叠加额外滑点与隔夜利息的压力测试；
3. 严格嵌套滚动 Walk-Forward（把 1H/4H、仅做多/双向、开1D/关1D 的策略结构选择也全部放进训练段，
   且使用 eval_start_ts 彻底消除预热期幽灵占仓，真实 Bid/Ask 撮合检验 20 年纯样本外）；
4. 新浪 4H vs Dukascopy 4H 在 2026-04 ~ 2026-12 重叠区间的 K 线对齐度、价差与信号一致性审计。
"""

from __future__ import annotations

import math
import statistics
from dataclasses import replace

from storage import query_bars, aggregate_bars
from strategy import StrategyConfig
from backtest import run_backtest, run_rolling_walk_forward, run_nested_walk_forward


def _calc_t(trades: list) -> float:
    rs = [t["r_multiple"] for t in trades]
    if len(rs) <= 2:
        return 0.0
    sd = statistics.stdev(rs)
    return (statistics.mean(rs) / (sd / math.sqrt(len(rs)))) if sd > 0 else 0.0


def main() -> None:
    b1h = query_bars("dukascopy_xau", "1h")
    b4h = query_bars("dukascopy_xau", "4h")
    b1d = query_bars("dukascopy_xau", "1d")
    sina_4h = query_bars("sina_xau", "4h")
    em_1d = query_bars("eastmoney_xau", "1d")

    print("=" * 96)
    print(f"纯净数据核验: dukascopy_xau | 1H={len(b1h)} | 4H(完整桶>=3h)={len(b4h)} | 1D(NY17:00)={len(b1d)}")
    print("=" * 96)

    # 1. 中间价固定点差 vs 真实 Bid/Ask 变动点差全历史对比（含保守盘中回撤 vs 收盘回撤）
    print("\n【检验 1】23.6年全历史对比：固定中间价($0.45) vs 真实历史 Bid/Ask 变动点差（含保守盘中回撤）")
    print("-" * 110)
    print(f"{'策略配置':24s} | {'撮合口径':10s} | {'笔数':>4s} | {'总收益':>7s} | {'保守盘中DD':>9s} | {'收盘DD':>7s} | {'Sharpe':>6s} | {'平均R':>7s} | {'t值':>5s} | {'PF':>5s}")
    print("-" * 110)

    configs = [
        ("4H-3(仅做多+1D+tp0)", b4h, b1d, StrategyConfig(session_filter=False, mtf_filter=True, allow_long=True, allow_short=False, tp_atr_mult=0.0, trailing_atr_mult=3.0)),
        ("4H(仅做多+无1D+tp0)", b4h, None, StrategyConfig(session_filter=False, mtf_filter=False, allow_long=True, allow_short=False, tp_atr_mult=0.0, trailing_atr_mult=3.0)),
        ("4H(多空双向+1D+tp0)", b4h, b1d, StrategyConfig(session_filter=False, mtf_filter=True, allow_long=True, allow_short=True, tp_atr_mult=0.0, trailing_atr_mult=3.0)),
        ("4H(多空双向+无1D+tp0)", b4h, None, StrategyConfig(session_filter=False, mtf_filter=False, allow_long=True, allow_short=True, tp_atr_mult=0.0, trailing_atr_mult=3.0)),
        ("1H(仅做多+1D+tp0)", b1h, b1d, StrategyConfig(session_filter=True, mtf_filter=True, allow_long=True, allow_short=False, tp_atr_mult=0.0, trailing_atr_mult=3.0)),
        ("1H(仅做多+1D+tp5.5)", b1h, b1d, StrategyConfig(session_filter=True, mtf_filter=True, allow_long=True, allow_short=False, tp_atr_mult=5.5, trailing_atr_mult=3.0)),
    ]

    for name, bars, htf, cfg in configs:
        for mode_lbl, use_ba in (("Mid+$0.45", False), ("真实Bid/Ask", True)):
            r = run_backtest(bars, cfg, htf_bars=htf, use_bid_ask=use_ba)
            s = r["summary"]
            tv = _calc_t(r["trades"])
            print(
                f"{name:24s} | {mode_lbl:10s} | {s['total_trades']:4d} | {s['return_pct']:+6.1f}% | "
                f"{s['max_drawdown_pct']:8.1f}% | {s['max_drawdown_close_pct']:6.1f}% | "
                f"{s['sharpe_ratio']:6.2f} | {s['expectancy_r']:+6.3f}R | {tv:5.2f} | {s['profit_factor']:5.2f}"
            )

    # 2. 真实 Bid/Ask 叠加额外滑点与隔夜利息压力测试
    print("\n【检验 2】真实 Bid/Ask 变动点差 + 额外滑点 / 隔夜利息压力测试（4H 仅做多：含1D vs 无1D）")
    print("-" * 96)
    for tag, use_mtf in (("4H-3(含1D)", True), ("4H(无1D)", False)):
        base = StrategyConfig(session_filter=False, mtf_filter=use_mtf, allow_long=True, allow_short=False, tp_atr_mult=0.0, trailing_atr_mult=3.0)
        htf = b1d if use_mtf else None
        for scen, slip, swap in (
            ("真实Bid/Ask (零额外滑点)", 0.0, 0.0),
            ("真实Bid/Ask + $0.30滑点", 0.30, 0.0),
            ("真实Bid/Ask + $0.60滑点", 0.60, 0.0),
            ("真实Bid/Ask + $0.25/oz/日利息", 0.0, 0.25),
            ("真实Bid/Ask + $0.30滑点 + $0.25利息", 0.30, 0.25),
        ):
            c = replace(base, swap_usd_per_oz_day=swap)
            rr = run_backtest(b4h, c, htf_bars=htf, use_bid_ask=True, extra_slippage_usd=slip)
            s = rr["summary"]
            tv = _calc_t(rr["trades"])
            print(
                f"  {tag:10s} | {scen:34s} | 收益:{s['return_pct']:+6.1f}% | 保守盘中DD:{s['max_drawdown_pct']:5.1f}% | "
                f"平均R:{s['expectancy_r']:+.3f}R | t:{tv:4.2f} | PF:{s['profit_factor']:.2f}"
            )

    # 3. 修复预热占仓后的单策略滚动 WF (真实 Bid/Ask)
    print("\n【检验 3】修复预热占仓 + 真实 Bid/Ask 下的 21 年滚动 Walk-Forward（2年训练 -> 1年样本外）")
    print("-" * 96)
    for tag, use_mtf in (("4H-3(含1D)", True), ("4H(无1D)", False)):
        base = StrategyConfig(session_filter=False, mtf_filter=use_mtf, allow_long=True, allow_short=False, tp_atr_mult=0.0, trailing_atr_mult=3.0)
        rwf = run_rolling_walk_forward(
            b4h, base, htf_bars=(b1d if use_mtf else None),
            train_days=730, test_days=365,
            tp_grid=(0.0, 5.5, 8.0), trail_grid=(2.5, 3.0, 3.5),
            use_bid_ask=True,
        )
        pos_yrs = sum(1 for f in rwf["folds"] if f["oos_pnl_usd"] > 0)
        print(
            f"  {tag:10s} | {len(rwf['folds'])}折 | 盈利年:{pos_yrs}/{len(rwf['folds'])} | "
            f"OOS总笔数:{rwf['oos_total_trades']} | OOS净利:${rwf['oos_total_pnl_usd']:+.0f} | "
            f"平均R:{rwf['oos_mean_r']:+.3f}R | t值:{rwf['oos_t_stat']:.2f} | PF:{rwf['oos_pf']:.2f}"
        )

    # 4. 严格嵌套滚动 Walk-Forward：把「周期/多空/1D过滤」全部纳入样本内自动选择！
    print("\n【检验 4】严格嵌套滚动 Walk-Forward（把 1H/4H、仅做多/双向、开1D/关1D 全部放进训练段自动选 · 真实 Bid/Ask）")
    print("-" * 105)
    candidates = [
        {"name": "4H_Long_1D", "bars": b4h, "use_htf": True, "cfg": StrategyConfig(session_filter=False, mtf_filter=True, allow_long=True, allow_short=False)},
        {"name": "4H_Long_No1D", "bars": b4h, "use_htf": False, "cfg": StrategyConfig(session_filter=False, mtf_filter=False, allow_long=True, allow_short=False)},
        {"name": "4H_Both_1D", "bars": b4h, "use_htf": True, "cfg": StrategyConfig(session_filter=False, mtf_filter=True, allow_long=True, allow_short=True)},
        {"name": "4H_Both_No1D", "bars": b4h, "use_htf": False, "cfg": StrategyConfig(session_filter=False, mtf_filter=False, allow_long=True, allow_short=True)},
        {"name": "1H_Long_1D", "bars": b1h, "use_htf": True, "cfg": StrategyConfig(session_filter=True, mtf_filter=True, allow_long=True, allow_short=False)},
        {"name": "1H_Both_1D", "bars": b1h, "use_htf": True, "cfg": StrategyConfig(session_filter=True, mtf_filter=True, allow_long=True, allow_short=True)},
    ]
    nwf = run_nested_walk_forward(
        candidates, htf_bars=b1d,
        train_days=1095, test_days=365,
        tp_grid=(0.0, 5.5, 8.0), trail_grid=(2.5, 3.0, 3.5),
        min_train_trades=15, use_bid_ask=True,
    )
    for idx, f in enumerate(nwf["folds"], 1):
        print(
            f"  Fold {idx:2d} | 训练({f['train_range']}) -> 自动选中 [{f['chosen_structure']:12s} tp={f['chosen_tp']:<3.1f} tr={f['chosen_trail']:.1f}] "
            f"| OOS({f['test_range']}): {f['oos_trades']:2d}笔 | {f['oos_avg_r']:+.3f}R | ${f['oos_pnl_usd']:+7.0f}"
        )
    pos_f = sum(1 for f in nwf["folds"] if f["oos_pnl_usd"] > 0)
    print("-" * 105)
    print(f"  >>> 嵌套滚动纯样本外汇总 ({len(nwf['folds'])}年, 盈利{pos_f}年): {nwf['oos_total_trades']}笔 | 净利 ${nwf['oos_total_pnl_usd']:+.0f} | 平均R {nwf['oos_mean_r']:+.3f}R | t值 {nwf['oos_t_stat']:.2f} | PF {nwf['oos_pf']:.2f}")
    print(f"  >>> 历史训练段各策略结构被自动选中的次数: {nwf['choice_counts']}")

    # 5. 新浪 4H vs Dukascopy 4H 2026 重叠期一致性体检
    print("\n【检验 5】新浪 4H vs Dukascopy 4H 重叠期 (2026-04 ~ 2026-12) 对齐度与信号一致性审计")
    print("-" * 96)
    duka_raw_4h = aggregate_bars(b1h, "4h", min_bars=1)  # 对比含周日/周五短桶的原始分桶
    duka_clean_map = {int(b["open_ts"]): b for b in b4h}
    duka_raw_map = {int(b["open_ts"]): b for b in duka_raw_4h}

    sina_in_range = [b for b in sina_4h if int(b["open_ts"]) <= int(b4h[-1]["open_ts"])]
    matched_clean = [b for b in sina_in_range if int(b["open_ts"]) in duka_clean_map]
    matched_raw = [b for b in sina_in_range if int(b["open_ts"]) in duka_raw_map]
    diffs = [abs(b["close"] - duka_clean_map[int(b["open_ts"])]["close"]) for b in matched_clean]
    diffs_sorted = sorted(diffs)
    p95_diff = diffs_sorted[int(len(diffs_sorted) * 0.95)] if diffs_sorted else 0.0
    print(
        f"  重叠区间新浪 4H 共 {len(sina_in_range)} 根 | 对齐 Dukascopy 完整4H: {len(matched_clean)} 根 ({len(matched_clean)/max(1,len(sina_in_range))*100:.1f}%) "
        f"| 对齐含短桶4H: {len(matched_raw)} 根 ({len(matched_raw)/max(1,len(sina_in_range))*100:.1f}%)"
    )
    print(
        f"  收盘价差 |Sina - Duka|: 均值 ${statistics.mean(diffs):.2f} | 中位数 ${statistics.median(diffs):.2f} | P95 ${p95_diff:.2f} | 最大 ${max(diffs):.2f}"
    )

    # 对比同一时间段两套数据源的交易信号
    start_ts = int(sina_in_range[0]["open_ts"])
    end_ts = int(sina_in_range[-1]["close_ts"])
    duka_sub = [b for b in b4h if int(b["open_ts"]) >= start_ts - 200 * 14400 and int(b["close_ts"]) <= end_ts]
    for label, use_mtf in (("4H-3(含1D)", True), ("4H(无1D)", False)):
        cfg = StrategyConfig(session_filter=False, mtf_filter=use_mtf, allow_long=True, allow_short=False, tp_atr_mult=0.0, trailing_atr_mult=3.0)
        r_s = run_backtest(sina_in_range, cfg, htf_bars=(em_1d if use_mtf else None))
        r_d = run_backtest(duka_sub, cfg, htf_bars=(b1d if use_mtf else None), eval_start_ts=start_ts + 120 * 14400)
        print(f"\n  [{label}] 信号对比:")
        print(f"    新浪 4H ({len(r_s['trades'])}笔, 收益{r_s['summary']['return_pct']:+.2f}%):")
        for t in r_s["trades"]:
            print(f"      - 入:{t['entry_time']} @ ${t['entry_price']} -> 出:{t['exit_time']} @ ${t['exit_price']} ({t['exit_reason']}, {t['r_multiple']:+.2f}R)")
        print(f"    Duka 4H ({len(r_d['trades'])}笔, 收益{r_d['summary']['return_pct']:+.2f}%):")
        for t in r_d["trades"]:
            print(f"      - 入:{t['entry_time']} @ ${t['entry_price']} -> 出:{t['exit_time']} @ ${t['exit_price']} ({t['exit_reason']}, {t['r_multiple']:+.2f}R)")


if __name__ == "__main__":
    main()
