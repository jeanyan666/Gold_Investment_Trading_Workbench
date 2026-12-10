#!/usr/bin/env python3
"""
2003-2026 (23.6年) 纯净伦敦现货黄金 XAU/USD 终极量化回测研究脚本 (research_23y.py)
基于 SQLite 中 142,537 根 Dukascopy 1H 及同源 4H / 1D 数据：
1. 1H / 4H / 1D 十大核心方案全周期对比 (含 t 统计量、买入持有对比、Calmar、PF)
2. 四大历史时代分 regime 拆解 (2003-2011大牛 / 2012-2015大熊 / 2016-2019震荡 / 2020-2026大周期)
3. 滑点点差 ($0.45/$1/$2) 与隔夜利息 ($0.25/oz/天) 压力测试
4. 21 年严格滚动 Walk-Forward (每 2 年样本内高原选参 -> 下 1 年纯样本外验证)
"""

from __future__ import annotations

import math
import statistics
from dataclasses import replace

from storage import query_bars
from strategy import StrategyConfig
from backtest import run_backtest, run_cost_sensitivity, run_rolling_walk_forward


def calc_t_stat(trades: list) -> float:
    rs = [t["r_multiple"] for t in trades]
    if len(rs) < 3:
        return 0.0
    sd = statistics.stdev(rs)
    return (statistics.mean(rs) / (sd / math.sqrt(len(rs)))) if sd > 1e-12 else 0.0


def print_era_breakdown(name: str, trades: list) -> None:
    eras = [
        ("2003-2011 大牛市($340→$1920)", 2003, 2011),
        ("2012-2015 大熊市($1920→$1046)", 2012, 2015),
        ("2016-2019 大震荡($1150~$1370)", 2016, 2019),
        ("2020-2026 超级周期($1500→$5598)", 2020, 2026),
    ]
    print(f"\n  [{name}] 四大历史时代拆解:")
    for label, y1, y2 in eras:
        sub = [t for t in trades if y1 <= int(t["entry_time"][:4]) <= y2]
        if not sub:
            print(f"    {label:<32s} |   0笔")
            continue
        avg_r = statistics.mean([x["r_multiple"] for x in sub])
        gp = sum(x["pnl_usd"] for x in sub if x["pnl_usd"] > 0)
        gl = abs(sum(x["pnl_usd"] for x in sub if x["pnl_usd"] <= 0))
        pf = (gp / gl) if gl > 0 else 99.0
        pnl = sum(x["pnl_usd"] for x in sub)
        tw = sum(1 for x in sub if x["r_multiple"] >= 0.15)
        tl = sum(1 for x in sub if x["r_multiple"] <= -0.15)
        wr = (tw / (tw + tl) * 100.0) if (tw + tl) > 0 else 0.0
        print(
            f"    {label:<32s} | {len(sub):>4d}笔 | 真胜:{wr:4.1f}% | 均值:{avg_r:+.3f}R | "
            f"PF:{pf:4.2f} | 净利:${pnl:+9.0f}"
        )


def main() -> None:
    b1h = query_bars("dukascopy_xau", "1h")
    b4h = query_bars("dukascopy_xau", "4h")
    b1d = query_bars("dukascopy_xau", "1d")

    print("=" * 106)
    print(f" 23.6年纯净伦敦金全历史研究 | 1H: {len(b1h)}根 | 4H: {len(b4h)}根 | 1D: {len(b1d)}根 ({b1h[0]['open_dt'][:10]} ~ {b1h[-1]['close_dt'][:10]})")
    print("=" * 106)

    cases = [
        ("1H-1 双向+1D过滤+tp0不封顶+Tr3.0", b1h, StrategyConfig(mode="trend_breakout", session_filter=True, allow_short=True, mtf_filter=True, tp_atr_mult=0.0, trailing_atr_mult=3.0), b1d),
        ("1H-2 双向+1D过滤+tp5.5封顶+Tr3.0", b1h, StrategyConfig(mode="trend_breakout", session_filter=True, allow_short=True, mtf_filter=True, tp_atr_mult=5.5, trailing_atr_mult=3.0), b1d),
        ("1H-3 双向+无MTF+tp0不封顶+Tr3.0", b1h, StrategyConfig(mode="trend_breakout", session_filter=True, allow_short=True, mtf_filter=False, tp_atr_mult=0.0, trailing_atr_mult=3.0), None),
        ("1H-4 仅做多+1D过滤+tp0不封顶+Tr3.0", b1h, StrategyConfig(mode="trend_breakout", session_filter=True, allow_short=False, mtf_filter=True, tp_atr_mult=0.0, trailing_atr_mult=3.0), b1d),
        ("1H-5 仅做多+无MTF+tp5.5(当前默认)", b1h, StrategyConfig(mode="trend_breakout", session_filter=True, allow_short=False, mtf_filter=False, tp_atr_mult=5.5, trailing_atr_mult=3.0), None),
        ("4H-1 双向+1D过滤+tp0不封顶+Tr3.0", b4h, StrategyConfig(mode="trend_breakout", session_filter=False, allow_short=True, mtf_filter=True, tp_atr_mult=0.0, trailing_atr_mult=3.0), b1d),
        ("4H-2 双向+无MTF+tp0不封顶+Tr3.0", b4h, StrategyConfig(mode="trend_breakout", session_filter=False, allow_short=True, mtf_filter=False, tp_atr_mult=0.0, trailing_atr_mult=3.0), None),
        ("4H-3 仅做多+1D过滤+tp0不封顶+Tr3.0", b4h, StrategyConfig(mode="trend_breakout", session_filter=False, allow_short=False, mtf_filter=True, tp_atr_mult=0.0, trailing_atr_mult=3.0), b1d),
        ("1D-1 双向+tp0不封顶+Tr3.0", b1d, StrategyConfig(mode="trend_breakout", session_filter=False, allow_short=True, mtf_filter=False, tp_atr_mult=0.0, trailing_atr_mult=3.0), None),
        ("1D-2 仅做多+tp0不封顶+Tr3.0", b1d, StrategyConfig(mode="trend_breakout", session_filter=False, allow_short=False, mtf_filter=False, tp_atr_mult=0.0, trailing_atr_mult=3.0), None),
    ]

    results = {}
    print(f"{'方案':<34s} | {'笔数':>4s} | {'总收益':>8s} | {'CAGR':>6s} | {'盘中回撤':>7s} | {'Calmar':>6s} | {'Sharpe':>6s} | {'真胜率':>6s} | {'平均R':>7s} | {'t值':>5s} | {'PF':>4s}")
    print("-" * 116)
    for name, bars, cfg, htf in cases:
        res = run_backtest(bars, cfg, htf_bars=htf)
        results[name] = (res, bars, cfg, htf)
        s = res["summary"]
        t_val = calc_t_stat(res["trades"])
        print(
            f"{name:<34s} | {s['total_trades']:>4d} | {s['return_pct']:+7.1f}% | {s['cagr_pct']:+5.2f}% | "
            f"-{s['max_drawdown_pct']:5.1f}% | {s['calmar_ratio']:6.2f} | {s['sharpe_ratio']:6.2f} | "
            f"{s['true_win_rate_pct']:5.1f}% | {s['expectancy_r']:+6.3f}R | {t_val:5.2f} | {s['profit_factor']:4.2f}"
        )

    bh = results["1H-1 双向+1D过滤+tp0不封顶+Tr3.0"][0]["summary"]
    print(f"\n[同期满仓买入持有基准 (2003-05 ~ 2026-12)]: 总收益 +{bh['buy_and_hold_return_pct']:.1f}% | 最大回撤 -{bh['buy_and_hold_max_dd_pct']:.1f}%")

    # 四大时代拆解 (挑 1H、4H、1D 代表方案)
    for key in ("1H-1 双向+1D过滤+tp0不封顶+Tr3.0", "4H-1 双向+1D过滤+tp0不封顶+Tr3.0", "4H-3 仅做多+1D过滤+tp0不封顶+Tr3.0", "1D-1 双向+tp0不封顶+Tr3.0"):
        print_era_breakdown(key, results[key][0]["trades"])

    # 成本与隔夜利息压力测试
    print("\n" + "=" * 106)
    print(" 成本敏感性与隔夜利息压力测试 (23.6年全周期)")
    print("=" * 106)
    for key in ("1H-1 双向+1D过滤+tp0不封顶+Tr3.0", "4H-1 双向+1D过滤+tp0不封顶+Tr3.0", "4H-3 仅做多+1D过滤+tp0不封顶+Tr3.0", "1D-1 双向+tp0不封顶+Tr3.0"):
        _, bars, cfg, htf = results[key]
        sens = run_cost_sensitivity(bars, cfg, htf_bars=htf, costs=(0.45, 1.0, 2.0))
        swap_s = run_backtest(bars, replace(cfg, swap_usd_per_oz_day=0.25), htf_bars=htf)["summary"]
        parts = " | ".join(f"${r['cost_usd']:.2f}: {r['return_pct']:+.1f}% ({r['expectancy_r']:+.3f}R, PF {r['profit_factor']:.2f})" for r in sens)
        print(f"  {key:<34s} -> {parts} | 含隔夜息$0.25/天: {swap_s['return_pct']:+.1f}% (PF {swap_s['profit_factor']:.2f})")

    # 21 年严格滚动 Walk-Forward (以 4H 双向/仅做多 和 1D 为重点，1H 同步跑)
    print("\n" + "=" * 106)
    print(" 21年严格多段滚动 Walk-Forward (每2年样本内高原选参 -> 下1年纯样本外验证，2005~2026)")
    print("=" * 106)
    for key in ("1H-1 双向+1D过滤+tp0不封顶+Tr3.0", "4H-1 双向+1D过滤+tp0不封顶+Tr3.0", "4H-3 仅做多+1D过滤+tp0不封顶+Tr3.0"):
        _, bars, cfg, htf = results[key]
        rwf = run_rolling_walk_forward(
            bars, cfg, htf_bars=htf,
            train_days=730, test_days=365,
            tp_grid=(0.0, 5.5, 8.0), trail_grid=(2.2, 3.0, 4.0),
        )
        pos_folds = sum(1 for f in rwf["folds"] if f["oos_pnl_usd"] > 0)
        print(
            f"  [{key:<34s}] 共{len(rwf['folds'])}个纯样本外年度 (正收益 {pos_folds}/{len(rwf['folds'])}) | "
            f"样本外总笔数: {rwf['oos_total_trades']} | 总净利: ${rwf['oos_total_pnl_usd']:+.0f} | "
            f"平均R: {rwf['oos_mean_r']:+.3f}R | t值: {rwf['oos_t_stat']:.2f} | PF: {rwf['oos_pf']:.2f}"
        )


if __name__ == "__main__":
    main()
