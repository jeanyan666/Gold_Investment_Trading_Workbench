#!/usr/bin/env python3
"""
Dukascopy XAU/USD Bid+Ask 历史 CSV 全量数据质量审计脚本 (audit_csv.py)
逐行检查全部 14 万+ 行数据的完整性、连续性、合法性、异常尖刺、点差与按年覆盖率。
"""

from __future__ import annotations

import csv
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Any


def audit(csv_path: Path) -> None:
    total_rows = 0
    valid_both = 0
    missing_bid = 0
    missing_ask = 0
    dup_ts = 0
    non_monotonic = 0
    invalid_ohlc_bid = 0
    invalid_ohlc_ask = 0
    inverted_spread = 0
    huge_spreads: List[tuple] = []
    extreme_moves: List[tuple] = []
    long_gaps: List[tuple] = []
    sat_bars = 0

    prev_ts = None
    prev_mid = None
    seen_ts = set()

    by_year: Dict[str, Dict[str, Any]] = {}
    all_spreads: List[float] = []

    with csv_path.open("r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            total_rows += 1
            raw_t = (row.get("time_utc") or "").strip()
            dt = datetime.strptime(raw_t.replace("Z", "+00:00"), "%Y-%m-%dT%H:%M:%S%z")
            ts = int(dt.timestamp())
            yr = raw_t[:4]

            if ts in seen_ts:
                dup_ts += 1
            seen_ts.add(ts)
            if prev_ts is not None and ts <= prev_ts:
                non_monotonic += 1

            b_keys = ("bid_open", "bid_high", "bid_low", "bid_close")
            a_keys = ("ask_open", "ask_high", "ask_low", "ask_close")
            has_b = all((row.get(k) or "").strip() for k in b_keys)
            has_a = all((row.get(k) or "").strip() for k in a_keys)
            if not has_b:
                missing_bid += 1
            if not has_a:
                missing_ask += 1
            if not (has_b and has_a):
                prev_ts = ts
                continue

            bo, bh, bl, bc = (float(row[k]) for k in b_keys)
            ao, ah, al, ac = (float(row[k]) for k in a_keys)

            if not (bo > 0 and bc > 0 and bh >= max(bo, bc) and bl <= min(bo, bc)):
                invalid_ohlc_bid += 1
            if not (ao > 0 and ac > 0 and ah >= max(ao, ac) and al <= min(ao, ac)):
                invalid_ohlc_ask += 1

            valid_both += 1
            mid_c = (bc + ac) / 2.0
            mid_h = (bh + ah) / 2.0
            mid_l = (bl + al) / 2.0
            sp = ac - bc
            if sp < -1e-6:
                inverted_spread += 1
            else:
                all_spreads.append(sp)
            if sp > 15.0:
                huge_spreads.append((raw_t, round(sp, 2), round(mid_c, 2)))

            if dt.weekday() == 5:
                sat_bars += 1

            # 检查大断档 (超过 96 小时 = 4 天，排除正常周末 48~50 小时和 3 天节假日)
            if prev_ts is not None:
                gap_h = (ts - prev_ts) / 3600.0
                if gap_h > 96:
                    long_gaps.append((
                        datetime.fromtimestamp(prev_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
                        raw_t[:16],
                        round(gap_h / 24.0, 1),
                    ))

            # 检查单小时极端跳变 (> 6% 单小时变动，排查脏 tick)
            if prev_mid is not None and prev_mid > 0:
                pct = abs(mid_c - prev_mid) / prev_mid * 100.0
                if pct > 6.0:
                    extreme_moves.append((raw_t, round(prev_mid, 2), round(mid_c, 2), round(pct, 2)))
            bar_range_pct = (mid_h - mid_l) / mid_l * 100.0 if mid_l > 0 else 0.0
            if bar_range_pct > 10.0:
                extreme_moves.append((raw_t + " [单根振幅]", round(mid_l, 2), round(mid_h, 2), round(bar_range_pct, 2)))

            ys = by_year.setdefault(yr, {"n": 0, "lo": 1e9, "hi": 0.0, "sp": [], "first": raw_t[:10], "last": raw_t[:10]})
            ys["n"] += 1
            ys["lo"] = min(ys["lo"], mid_l)
            ys["hi"] = max(ys["hi"], mid_h)
            ys["sp"].append(sp)
            ys["last"] = raw_t[:10]

            prev_ts = ts
            prev_mid = mid_c

    print(f"=== 全量审计报告: {csv_path.name} ===")
    print(f"总行数: {total_rows} | 双边完整有效行数: {valid_both}")
    print(f"缺Bid: {missing_bid} | 缺Ask: {missing_ask} | 重复时间戳: {dup_ts} | 时间乱序: {non_monotonic}")
    print(f"非法OHLC(Bid/Ask): {invalid_ohlc_bid} / {invalid_ohlc_ask} | 倒挂点差(Ask<Bid): {inverted_spread} | 周六K线数: {sat_bars}")
    sp_s = sorted(all_spreads)
    print(
        f"全周期点差分布($/oz): 均值={statistics.mean(sp_s):.3f} | 中位数={statistics.median(sp_s):.3f} | "
        f"P95={sp_s[int(len(sp_s)*0.95)]:.3f} | P99={sp_s[int(len(sp_s)*0.99)]:.3f} | 最大={sp_s[-1]:.2f}"
    )
    print(f"超大点差(>$15)条数: {len(huge_spreads)}" + (f" 示例: {huge_spreads[:5]}" if huge_spreads else ""))
    print(f"超长断档(>4天)段数: {len(long_gaps)}" + (f" 明细: {long_gaps[:8]}" if long_gaps else ""))
    print(f"单小时极端波动(>6%或振幅>10%)条数: {len(extreme_moves)}")
    for em in extreme_moves[:10]:
        print("  ", em)

    print("\n--- 按年份统计 (正常满年1H约 5,800~6,000 根) ---")
    print(f"{'年份':<6s} {'K线数':>7s} {'最低价':>9s} {'最高价':>9s} {'均点差$':>8s} {'均点差%':>8s} {'起止日期'}")
    for yr in sorted(by_year.keys()):
        d = by_year[yr]
        avg_sp = statistics.mean(d["sp"])
        mid_avg = (d["lo"] + d["hi"]) / 2.0
        sp_pct = avg_sp / mid_avg * 100.0
        print(f"{yr:<6s} {d['n']:>7d} {d['lo']:>9.2f} {d['hi']:>9.2f} {avg_sp:>8.3f} {sp_pct:>7.4f}%  {d['first']} ~ {d['last']}")


if __name__ == "__main__":
    audit(Path(sys.argv[1]))
