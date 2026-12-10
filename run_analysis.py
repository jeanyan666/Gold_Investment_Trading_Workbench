#!/usr/bin/env python3
"""
国际黄金量化策略专业回测分析与研究实验 CLI (V2.0)

支持：
- 读取 SQLite (data/market.db) 任意纯净单源 (sina_xau / eastmoney_xau / dukascopy_xau)
- 输出专业评估指标：买入持有对比、CAGR、Sharpe、Calmar、真实胜率(去保本)、平均R期望值、
  R分布、MFE/MAE、按自然年拆解、成本敏感性($0.45/$1/$2)、Walk-Forward 样本内外验证
- 一键跑多年历史策略消融实验 (对比 封顶5.5ATR vs 不封顶 vs 2R分批止盈 vs 多周期过滤 vs 双向)

用法：
  python3 run_analysis.py                           # 基于 SQLite 现有实时源分析四周期
  python3 run_analysis.py --source dukascopy_xau    # 基于多年 Dukascopy 现货大数据做完整研究实验
  python3 run_analysis.py --experiments             # 在多年 1H 数据上运行全套策略改进消融对比
"""

from __future__ import annotations

import argparse
from dataclasses import replace

from storage import query_bars, list_datasets
from data_feed import get_gold_klines, DEFAULT_LIVE_SOURCE
from strategy import StrategyConfig
from backtest import run_backtest, run_cost_sensitivity, run_walk_forward, run_rolling_walk_forward


def print_summary_block(title: str, res: dict) -> None:
    s = res["summary"]
    print(f"\n--- {title} ---")
    print(
        f"  净收益: {s['return_pct']:+6.2f}% (年化CAGR: {s['cagr_pct']:+6.2f}%, 跨度 {s['years_span']}年) | "
        f"同期买入持有: {s['buy_and_hold_return_pct']:+6.2f}% (最大回撤 -{s['buy_and_hold_max_dd_pct']:.1f}%)"
    )
    print(
        f"  盘中最大回撤: -{s['max_drawdown_pct']:.2f}% (收盘回撤 -{s['max_drawdown_close_pct']:.2f}%) | "
        f"Sharpe: {s['sharpe_ratio']:.2f} | Calmar: {s['calmar_ratio']:.2f} | 持仓占比: {s['time_in_market_pct']:.1f}%"
    )
    print(
        f"  总笔数: {s['total_trades']} (真胜 {s['true_win_trades']} / 保本 {s['breakeven_trades']} / 真亏 {s['true_loss_trades']}) | "
        f"真实胜率: {s['true_win_rate_pct']:.1f}% (原口径 {s['win_rate_pct']:.1f}%)"
    )
    print(
        f"  平均R期望: {s['expectancy_r']:+.3f}R | 中位R: {s['median_r']:+.2f}R | "
        f"最大单笔: +{s['max_win_r']:.2f}R / {s['max_loss_r']:.2f}R | PF: {s['profit_factor']:.2f}"
    )
    print(
        f"  MFE/MAE统计: 平均最大浮盈 {s['avg_mfe_r']:.2f}R ({s['avg_mfe_atr']:.2f}×ATR) | "
        f"平均最大浮亏 {s['avg_mae_r']:.2f}R | 多空收益: 多${s['long_pnl_usd']:+.0f}({s['long_count']}笔) / 空${s['short_pnl_usd']:+.0f}({s['short_count']}笔)"
    )
    rd = s["r_distribution"]
    dist_str = " | ".join(f"{k}:{v}" for k, v in rd.items())
    print(f"  R分布: {dist_str}")
    if len(s["yearly_breakdown"]) >= 2:
        yr_str = " | ".join(
            f"{y['year']}:{y['trades']}笔/{y['avg_r']:+.2f}R/${y['pnl_usd']:+.0f}"
            for y in s["yearly_breakdown"]
        )
        print(f"  分年表现: {yr_str}")


def run_experiments_on_multi_year(source: str = "dukascopy_xau") -> None:
    bars_1h = query_bars(source, "1h")
    bars_4h = query_bars(source, "4h")
    bars_1d = query_bars(source, "1d")
    if len(bars_1h) < 1000:
        print(f"[提示] {source} 1H 数据不足 ({len(bars_1h)} 根)，请先运行: python3 data_feed.py --backfill-dukascopy")
        return

    print("=" * 88)
    print(f" 多年大数据策略消融实验 | 源: {source} | 1H样本: {len(bars_1h)} 根 ({bars_1h[0]['open_dt']} ~ {bars_1h[-1]['close_dt']})")
    print("=" * 88)

    configs = [
        ("A. V1基线 (双向 + 5.5ATR封顶 + 3.0吊灯)", StrategyConfig(mode="trend_breakout", allow_short=True, tp_atr_mult=5.5, trailing_atr_mult=3.0), None),
        ("B. 去掉止盈封顶 (双向 + tp=0 + 3.0吊灯)", StrategyConfig(mode="trend_breakout", allow_short=True, tp_atr_mult=0.0, trailing_atr_mult=3.0), None),
        ("C. 去掉止盈封顶 + 收紧吊灯2.2 (双向)", StrategyConfig(mode="trend_breakout", allow_short=True, tp_atr_mult=0.0, trailing_atr_mult=2.2), None),
        ("D. 2R平半仓 + 剩余3.0吊灯不封顶 (双向)", StrategyConfig(mode="trend_breakout", allow_short=True, tp_atr_mult=0.0, partial_tp_r=2.0, trailing_atr_mult=3.0), None),
        ("E. 加入4H大周期共振过滤 + 不封顶 (双向)", StrategyConfig(mode="trend_breakout", allow_short=True, tp_atr_mult=0.0, trailing_atr_mult=3.0, mtf_filter=True, mtf_strict=False), bars_4h),
        ("F. 加入1D大周期共振过滤 + 不封顶 (双向)", StrategyConfig(mode="trend_breakout", allow_short=True, tp_atr_mult=0.0, trailing_atr_mult=3.0, mtf_filter=True, mtf_strict=False), bars_1d),
        ("G. 仅做多 + 1D非空头过滤 + 不封顶3.0吊灯", StrategyConfig(mode="trend_breakout", allow_short=False, tp_atr_mult=0.0, trailing_atr_mult=3.0, mtf_filter=True, mtf_strict=False), bars_1d),
        ("H. 仅做多 + 不封顶3.0吊灯 (无MTF)", StrategyConfig(mode="trend_breakout", allow_short=False, tp_atr_mult=0.0, trailing_atr_mult=3.0), None),
    ]

    best_name, best_cfg, best_htf, best_exp = "", None, None, -999.0
    for name, cfg, htf in configs:
        res = run_backtest(bars_1h, cfg, htf_bars=htf)
        print_summary_block(name, res)
        exp = res["summary"]["expectancy_r"]
        if res["summary"]["total_trades"] >= 50 and exp > best_exp:
            best_name, best_cfg, best_htf, best_exp = name, cfg, htf, exp

    if best_cfg is not None:
        print("\n" + "=" * 88)
        print(f" 重点深度体检 (按平均R期望最高方案: {best_name})")
        print("=" * 88)
        sens = run_cost_sensitivity(bars_1h, best_cfg, htf_bars=best_htf, costs=(0.45, 1.0, 2.0))
        print(" [1] 滑点/点差成本敏感性测试:")
        for r in sens:
            print(f"     双边成本 ${r['cost_usd']:.2f}/oz -> 收益 {r['return_pct']:+6.2f}% | 平均R {r['expectancy_r']:+.3f}R | PF {r['profit_factor']:.2f} | 盘中最大回撤 -{r['max_drawdown_pct']:.2f}%")

        # 隔夜利息压力测试 ($0.25/oz/天)
        swap_res = run_backtest(bars_1h, replace(best_cfg, swap_usd_per_oz_day=0.25), htf_bars=best_htf)["summary"]
        print(f" [2] 计入隔夜利息($0.25/oz/天)后 -> 收益 {swap_res['return_pct']:+6.2f}% | 平均R {swap_res['expectancy_r']:+.3f}R | PF {swap_res['profit_factor']:.2f}")

        wf = run_walk_forward(bars_1h, best_cfg, htf_bars=best_htf, train_ratio=0.7)
        print(f" [3] Walk-Forward 样本内外切分 (切分点 {wf['split_date']}):")
        ins, oos = wf["in_sample"], wf["out_of_sample"]
        print(f"     样本内 ({ins['range']}): {ins['trades']}笔 | 收益 {ins['return_pct']:+6.2f}% | 平均R {ins['expectancy_r']:+.3f}R | PF {ins['profit_factor']:.2f} | 回撤 -{ins['max_dd_pct']:.2f}%")
        print(f"     样本外 ({oos['range']}): {oos['trades']}笔 | 净利 ${oos['net_pnl_usd']:+.0f} | 平均R {oos['expectancy_r']:+.3f}R | PF {oos['profit_factor']:.2f}")

        rwf = run_rolling_walk_forward(bars_1h, best_cfg, htf_bars=best_htf, train_days=365, test_days=180)
        print(f" [4] 严格多段滚动 Walk-Forward (每1年高原选参 -> 后半年纯样本外验证):")
        for idx, fd in enumerate(rwf["folds"], 1):
            print(
                f"     Fold {idx}: 训练({fd['train_range']})选[tp={fd['chosen_tp']},trail={fd['chosen_trail']}](高原{fd['train_plateau_r']:+.3f}R) "
                f"-> 样本外({fd['test_range']}): {fd['oos_trades']}笔 | {fd['oos_avg_r']:+.3f}R | ${fd['oos_pnl_usd']:+.0f}"
            )
        print(
            f"     >>> 全部滚动样本外汇总: {rwf['oos_total_trades']}笔 | 总净利 ${rwf['oos_total_pnl_usd']:+.0f} | "
            f"平均R {rwf['oos_mean_r']:+.3f}R | t值 {rwf['oos_t_stat']:.2f} | PF {rwf['oos_pf']:.2f}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="国际黄金量化策略专业回测与实验台")
    parser.add_argument("--refresh", action="store_true", help="强制刷新实时单源")
    parser.add_argument("--source", default=None, help="指定单一数据源 (如 dukascopy_xau / sina_xau)")
    parser.add_argument("--experiments", action="store_true", help="运行多年 1H 历史策略消融实验")
    args = parser.parse_args()

    if args.experiments:
        run_experiments_on_multi_year(args.source or "dukascopy_xau")
        return

    print("当前 SQLite 库分区:")
    for it in list_datasets():
        print(f"  [{it['source']:<14s}] {it['interval']:<4s} | {it['count']:>6d} 根 | {it['start']} ~ {it['end']}")

    for iv in ("15m", "1h", "4h", "1d"):
        src = args.source or DEFAULT_LIVE_SOURCE[iv]
        bars = get_gold_klines(iv, force_refresh=args.refresh, source=src)
        if len(bars) < 130:
            continue
        use_sess = iv in ("15m", "1h")
        cfg_bi = StrategyConfig(mode="trend_breakout", session_filter=use_sess, allow_short=True, tp_atr_mult=0.0, trailing_atr_mult=2.5)
        res = run_backtest(bars, cfg_bi)
        print_summary_block(f"{iv} ({src}, {len(bars)}根) | 双向突破不封顶", res)
        d = res["live_diagnosis"]
        form_tag = "(最新K线未收盘，信号仅以已收盘K线为准)" if d["is_latest_forming"] else "(已收盘)"
        print(f"  >> 实时诊断 [已收盘基准 {d['closed_bar_time']} {form_tag}]: {d['action']} | {d['detail']}")


if __name__ == "__main__":
    main()
