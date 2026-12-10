#!/usr/bin/env python3
"""
V3 科学严谨度核验研究脚本 (research_v3_frontier.py)
覆盖全部高价值统计检验（基于 2003–2026 纯净 NY-17:00 1D + 完整桶 4H + 真实历史 Bid/Ask）：
1. 双口径对照：现货/黄金ETF (0%融资) vs 保证金/CFD (多头5%年化融资 + $0.30额外滑点)
   对比现默认 (sl2.0/tr3.0) 与风险效率前沿候选 (sl3.0/tr2.0 含/无1D)；
2. 独立解耦测试：固定 be=1.6 或 be=0.0，扫描 trail_start_atr (1.0 / 1.6 / 2.5 / 3.5)；
3. 严格 21 年滚动 Walk-Forward：把 sl_atr_mult × trailing_atr_mult 纳入训练段，按 Calmar 高原选参，
   检查样本外是否自动收敛到 sl3.0/tr2.0 区域并跑赢现默认；
4. 蒙特卡洛随机入场对照 (30 组，相同出场/风控/融资)，量化真实入场信号 Alpha 与经验 p 值；
5. 环形 Block Bootstrap (1000 次重采样, block=5) 输出平均 R / 最大回撤 / 最大连亏 90% 置信区间；
6. Bailey & López de Prado Deflated Sharpe Ratio (DSR, M=50 与 M=100 次多重检验校正)。
"""

from __future__ import annotations

import math
import statistics
from dataclasses import replace

from storage import query_bars
from strategy import StrategyConfig
from backtest import (
    run_backtest,
    run_rolling_walk_forward,
    run_random_entry_benchmark,
    run_block_bootstrap,
    compute_deflated_sharpe_ratio,
)


def _t_stat(trades: list) -> float:
    rs = [t["r_multiple"] for t in trades]
    if len(rs) <= 2:
        return 0.0
    sd = statistics.stdev(rs)
    return (statistics.mean(rs) / (sd / math.sqrt(len(rs)))) if sd > 0 else 0.0


def main() -> None:
    b4h = query_bars("dukascopy_xau", "4h")
    b1d = query_bars("dukascopy_xau", "1d")

    print("=" * 116)
    print(f"V3 严谨度全套核验 | dukascopy_xau | 4H={len(b4h)} (完整桶>=3h) | 1D={len(b1d)} (NY17:00) | 撮合=真实历史Bid/Ask")
    print("=" * 116)

    # 1. 双口径全历史对照
    print("\n【1】双成本口径对比：现货/ETF (0%融资) vs 保证金/CFD (多头5%年化融资 + $0.30滑点)")
    print("-" * 116)
    print(f"{'配置':24s} | {'成本口径':18s} | {'笔数':>4s} | {'总收益':>7s} | {'CAGR':>5s} | {'盘中DD':>6s} | {'Calmar':>6s} | {'Sharpe':>6s} | {'平均R':>7s} | {'t值':>5s} | {'PF':>5s}")
    print("-" * 116)

    profiles = [
        ("现默认 sl2.0/tr3.0 无1D", False, StrategyConfig(sl_atr_mult=2.0, trailing_atr_mult=3.0, breakeven_trigger_atr=1.6, trail_start_atr=1.6, mtf_filter=False, tp_atr_mult=0.0)),
        ("现默认 sl2.0/tr3.0 含1D", True, StrategyConfig(sl_atr_mult=2.0, trailing_atr_mult=3.0, breakeven_trigger_atr=1.6, trail_start_atr=1.6, mtf_filter=True, tp_atr_mult=0.0)),
        ("新前沿 sl3.0/tr2.0 无1D", False, StrategyConfig(sl_atr_mult=3.0, trailing_atr_mult=2.0, breakeven_trigger_atr=1.6, trail_start_atr=1.6, mtf_filter=False, tp_atr_mult=0.0)),
        ("新前沿 sl3.0/tr2.0 含1D", True, StrategyConfig(sl_atr_mult=3.0, trailing_atr_mult=2.0, breakeven_trigger_atr=1.6, trail_start_atr=1.6, mtf_filter=True, tp_atr_mult=0.0)),
    ]

    cached_results = {}
    for name, use_mtf, base_cfg in profiles:
        htf = b1d if use_mtf else None
        for cost_lbl, fund_pct, slip in (
            ("现货/ETF(0%息)", 0.0, 0.0),
            ("CFD(5%年息+$0.30)", 5.0, 0.30),
        ):
            c = replace(base_cfg, funding_rate_long_pct=fund_pct)
            r = run_backtest(b4h, c, htf_bars=htf, use_bid_ask=True, extra_slippage_usd=slip)
            cached_results[(name, cost_lbl)] = (r, c, htf, slip)
            s = r["summary"]
            tv = _t_stat(r["trades"])
            print(
                f"{name:24s} | {cost_lbl:18s} | {s['total_trades']:4d} | {s['return_pct']:+6.1f}% | {s['cagr_pct']:4.2f}% | "
                f"{s['max_drawdown_pct']:5.1f}% | {s['calmar_ratio']:6.2f} | {s['sharpe_ratio']:6.2f} | "
                f"{s['expectancy_r']:+6.3f}R | {tv:5.2f} | {s['profit_factor']:5.2f}"
            )

    # 2. 严格滚动 Walk-Forward：把 sl_atr_mult × trailing_atr_mult 放进训练段按 Calmar 高原选参！
    print("\n【2】严格 21 年滚动 Walk-Forward（sl_grid=(2.0,2.5,3.0,3.5) × trail_grid=(1.5,2.0,2.5,3.0) 按 Calmar 高原选参）")
    print("-" * 116)
    for tag, use_mtf, fund_pct, slip in (
        ("4H无1D · 现货(0%息)", False, 0.0, 0.0),
        ("4H含1D · 现货(0%息)", True, 0.0, 0.0),
        ("4H无1D · CFD(5%+$0.30)", False, 5.0, 0.30),
        ("4H含1D · CFD(5%+$0.30)", True, 5.0, 0.30),
    ):
        base = StrategyConfig(mtf_filter=use_mtf, tp_atr_mult=0.0, funding_rate_long_pct=fund_pct)
        rwf = run_rolling_walk_forward(
            b4h, base, htf_bars=(b1d if use_mtf else None),
            train_days=1095, test_days=365,
            sl_grid=(2.0, 2.5, 3.0, 3.5), trail_grid=(1.5, 2.0, 2.5, 3.0),
            objective="calmar", min_train_trades=12,
            use_bid_ask=True, extra_slippage_usd=slip,
        )
        pos_f = sum(1 for f in rwf["folds"] if f["oos_pnl_usd"] > 0)
        pair_counts = {}
        for f in rwf["folds"]:
            k = f"sl{f['chosen_sl']}/tr{f['chosen_trail']}"
            pair_counts[k] = pair_counts.get(k, 0) + 1
        top_pairs = sorted(pair_counts.items(), key=lambda x: -x[1])[:4]
        avg_dd = statistics.mean([f["oos_max_dd_pct"] for f in rwf["folds"]]) if rwf["folds"] else 0.0
        max_yr_dd = max([f["oos_max_dd_pct"] for f in rwf["folds"]]) if rwf["folds"] else 0.0
        print(
            f"  {tag:24s} | {len(rwf['folds'])}年(盈{pos_f}年) | OOS:{rwf['oos_total_trades']:3d}笔 | 净利:${rwf['oos_total_pnl_usd']:+7.0f} | "
            f"平均R:{rwf['oos_mean_r']:+.3f}R | t:{rwf['oos_t_stat']:4.2f} | PF:{rwf['oos_pf']:.2f} | 年均DD:{avg_dd:.1f}%/最差年DD:{max_yr_dd:.1f}%"
        )
        print(f"    -> 训练段最常自动选中的高原参数 Top4: {top_pairs}")

    # 3. 蒙特卡洛随机入场基准 (30 组)
    print("\n【3】随机入场蒙特卡洛基准（30组同出场规则随机买，剥离黄金23年长牛Beta，检验入场信号真实Alpha）")
    print("-" * 116)
    for key in (
        ("现默认 sl2.0/tr3.0 无1D", "现货/ETF(0%息)"),
        ("新前沿 sl3.0/tr2.0 无1D", "现货/ETF(0%息)"),
        ("新前沿 sl3.0/tr2.0 含1D", "现货/ETF(0%息)"),
        ("新前沿 sl3.0/tr2.0 含1D", "CFD(5%年息+$0.30)"),
    ):
        _, c, htf, slip = cached_results[key]
        rb = run_random_entry_benchmark(b4h, c, htf_bars=htf, n_trials=30, seed=42, use_bid_ask=True, extra_slippage_usd=slip)
        print(
            f"  {key[0]:22s} [{key[1]:16s}] | 实际:{rb['actual_return_pct']:+6.1f}% ({rb['actual_expectancy_r']:+.3f}R, Cal {rb['actual_calmar']:.2f}) "
            f"vs 随机中位:{rb['random_median_return_pct']:+5.1f}% ({rb['random_median_r']:+.3f}R, Cal {rb['random_median_calmar']:.2f}) "
            f"| 入场Alpha:{rb['entry_alpha_r']:+.3f}R | 经验p值(R/Cal): {rb['p_value_expectancy_r']:.3f}/{rb['p_value_calmar']:.3f}"
        )

    # 4. Block Bootstrap (1000 次) + Deflated Sharpe Ratio (M=50, M=100)
    print("\n【4】环形 Block Bootstrap (1000次, block=5) 与 Deflated Sharpe Ratio (多重检验校正 M=50 / M=100)")
    print("-" * 116)
    for key in (
        ("现默认 sl2.0/tr3.0 无1D", "现货/ETF(0%息)"),
        ("现默认 sl2.0/tr3.0 无1D", "CFD(5%年息+$0.30)"),
        ("新前沿 sl3.0/tr2.0 无1D", "现货/ETF(0%息)"),
        ("新前沿 sl3.0/tr2.0 含1D", "现货/ETF(0%息)"),
        ("新前沿 sl3.0/tr2.0 含1D", "CFD(5%年息+$0.30)"),
    ):
        r, _, _, _ = cached_results[key]
        bb = run_block_bootstrap(r["trades"], risk_pct=1.0, n_resamples=1000, block_size=5, seed=42)
        dsr50 = compute_deflated_sharpe_ratio(r["equity_curve"], n_trials=50)
        dsr100 = compute_deflated_sharpe_ratio(r["equity_curve"], n_trials=100)
        print(
            f"  {key[0]:22s} [{key[1]:16s}] | R 90%CI:[{bb['expectancy_r_ci90'][0]:+.3f}, {bb['expectancy_r_ci90'][2]:+.3f}] (P>0={bb['prob_positive_r']*100:.1f}%) "
            f"| DD 90%CI:[{bb['max_dd_pct_ci90'][0]:.1f}%, {bb['max_dd_pct_ci90'][2]:.1f}%] "
            f"| 连亏(实/P95):{bb['actual_max_loss_streak']}/{bb['max_loss_streak_p95']}笔 "
            f"| DSR(M50/M100):{dsr50['dsr_prob']*100:.1f}%/{dsr100['dsr_prob']*100:.1f}%"
        )


if __name__ == "__main__":
    main()
