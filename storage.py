#!/usr/bin/env python3
"""
国际黄金行情 SQLite 存储层 (storage.py)
- 零第三方依赖 (Python 标准库 sqlite3)
- 开启 WAL 模式，支持后台 live_server.py 增量写入与前台回测/分析脚本并发读取不打架
- 强制按 (source, interval, open_ts) 主键去重，严禁不同数据源混拼覆盖
- 内部统一使用 UTC 开盘时间戳 (open_ts) 和收盘时间戳 (close_ts)

CLI 用法：
  python3 storage.py info
  python3 storage.py export-csv --source sina_xau --interval 1h --out export_1h.csv
  python3 storage.py import-csv --file data/raw_imports/xauusd_1h.csv --source csv_import --interval 1h
"""

from __future__ import annotations

import argparse
import csv
import io
import sqlite3
import tarfile
import tempfile
from datetime import datetime, timezone, timedelta, time as dt_time
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
from zoneinfo import ZoneInfo

DATA_DIR = Path(__file__).parent / "data"
RAW_IMPORTS_DIR = DATA_DIR / "raw_imports"
DB_PATH = DATA_DIR / "market.db"

CST = timezone(timedelta(hours=8))
TZ_NY = ZoneInfo("America/New_York")

EXTRA_COLUMNS = (
    ("bid_open", "REAL"),
    ("bid_high", "REAL"),
    ("bid_low", "REAL"),
    ("bid_close", "REAL"),
    ("ask_open", "REAL"),
    ("ask_high", "REAL"),
    ("ask_low", "REAL"),
    ("ask_close", "REAL"),
    ("bar_count", "INTEGER"),
)

INTERVAL_SECONDS: Dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}


def get_conn(db_path: Path = DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    RAW_IMPORTS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bars (
            source   TEXT    NOT NULL,
            interval TEXT    NOT NULL,
            open_ts  INTEGER NOT NULL,
            close_ts INTEGER NOT NULL,
            open     REAL    NOT NULL,
            high     REAL    NOT NULL,
            low      REAL    NOT NULL,
            close    REAL    NOT NULL,
            volume   REAL    NOT NULL DEFAULT 0.0,
            PRIMARY KEY (source, interval, open_ts)
        );
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_bars_lookup
        ON bars(source, interval, open_ts);
        """
    )
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(bars)").fetchall()}
    for col_name, col_type in EXTRA_COLUMNS:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE bars ADD COLUMN {col_name} {col_type};")
    return conn


def _opt_float(val: Any) -> Optional[float]:
    return None if val is None else round(float(val), 3)


def _opt_int(val: Any) -> Optional[int]:
    return None if val is None else int(val)


def _build_bar_rows(source: str, interval: str, bars: List[Dict[str, Any]]) -> List[Tuple[Any, ...]]:
    iv_sec = INTERVAL_SECONDS.get(interval, 3600)
    rows: List[Tuple[Any, ...]] = []
    for b in bars:
        open_ts = int(b["open_ts"])
        close_ts = int(b.get("close_ts", open_ts + iv_sec))
        rows.append(
            (
                source,
                interval,
                open_ts,
                close_ts,
                round(float(b["open"]), 3),
                round(float(b["high"]), 3),
                round(float(b["low"]), 3),
                round(float(b["close"]), 3),
                float(b.get("volume", 0.0)),
                _opt_float(b.get("bid_open")),
                _opt_float(b.get("bid_high")),
                _opt_float(b.get("bid_low")),
                _opt_float(b.get("bid_close")),
                _opt_float(b.get("ask_open")),
                _opt_float(b.get("ask_high")),
                _opt_float(b.get("ask_low")),
                _opt_float(b.get("ask_close")),
                _opt_int(b.get("bar_count")),
            )
        )
    return rows


_UPSERT_SQL = """
INSERT INTO bars (
    source, interval, open_ts, close_ts, open, high, low, close, volume,
    bid_open, bid_high, bid_low, bid_close,
    ask_open, ask_high, ask_low, ask_close, bar_count
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(source, interval, open_ts) DO UPDATE SET
    close_ts  = excluded.close_ts,
    open      = excluded.open,
    high      = excluded.high,
    low       = excluded.low,
    close     = excluded.close,
    volume    = excluded.volume,
    bid_open  = COALESCE(excluded.bid_open, bars.bid_open),
    bid_high  = COALESCE(excluded.bid_high, bars.bid_high),
    bid_low   = COALESCE(excluded.bid_low, bars.bid_low),
    bid_close = COALESCE(excluded.bid_close, bars.bid_close),
    ask_open  = COALESCE(excluded.ask_open, bars.ask_open),
    ask_high  = COALESCE(excluded.ask_high, bars.ask_high),
    ask_low   = COALESCE(excluded.ask_low, bars.ask_low),
    ask_close = COALESCE(excluded.ask_close, bars.ask_close),
    bar_count = COALESCE(excluded.bar_count, bars.bar_count)
"""


def upsert_bars(
    source: str,
    interval: str,
    bars: List[Dict[str, Any]],
    db_path: Path = DB_PATH,
) -> int:
    """按 (source, interval, open_ts) 增量写入或更新最新未收盘K线，绝不破坏历史记录"""
    if not bars:
        return 0
    rows = _build_bar_rows(source, interval, bars)
    conn = get_conn(db_path)
    try:
        with conn:
            conn.executemany(_UPSERT_SQL, rows)
        return len(rows)
    finally:
        conn.close()


def replace_bars(
    source: str,
    interval: str,
    bars: List[Dict[str, Any]],
    db_path: Path = DB_PATH,
) -> int:
    """原子重建指定单一 (source, interval) 的全部 K 线，避免残留旧聚合/残缺桶"""
    rows = _build_bar_rows(source, interval, bars)
    conn = get_conn(db_path)
    try:
        with conn:
            conn.execute("DELETE FROM bars WHERE source = ? AND interval = ?", (source, interval))
            if rows:
                conn.executemany(_UPSERT_SQL, rows)
        return len(rows)
    finally:
        conn.close()


def query_bars(
    source: str,
    interval: str,
    start_ts: Optional[int] = None,
    end_ts: Optional[int] = None,
    limit_latest: Optional[int] = None,
    db_path: Path = DB_PATH,
) -> List[Dict[str, Any]]:
    """
    从 SQLite 读取指定单一数据源的 K 线（按 open_ts 升序）。
    每条记录同时提供：
      - open_ts / close_ts (UTC 秒级时间戳，策略与收盘判定唯一依据)
      - open_dt  (北京时间开盘时间 YYYY-MM-DD HH:MM)
      - close_dt (北京时间收盘时间 YYYY-MM-DD HH:MM)
      - datetime (兼容展示用：分钟/小时为国内习惯 close_dt，日线为交易日期)
      - timestamp (兼容旧代码：等同 close_ts)
      - 若库内存在真实 Bid/Ask 报价，自动附加 bid_* / ask_* 与 bar_count
    """
    conn = get_conn(db_path)
    try:
        clauses = ["source = ?", "interval = ?"]
        params: List[Any] = [source, interval]
        if start_ts is not None:
            clauses.append("open_ts >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            clauses.append("open_ts <= ?")
            params.append(int(end_ts))

        cols = (
            "open_ts, close_ts, open, high, low, close, volume, "
            "bid_open, bid_high, bid_low, bid_close, "
            "ask_open, ask_high, ask_low, ask_close, bar_count"
        )
        where_sql = " AND ".join(clauses)
        if limit_latest is not None:
            sql = (
                f"SELECT {cols} FROM ("
                f"SELECT {cols} FROM bars "
                f"WHERE {where_sql} ORDER BY open_ts DESC LIMIT ?"
                f") ORDER BY open_ts ASC"
            )
            params.append(int(limit_latest))
        else:
            sql = f"SELECT {cols} FROM bars WHERE {where_sql} ORDER BY open_ts ASC"

        cur = conn.execute(sql, params)
        out: List[Dict[str, Any]] = []
        for row in cur.fetchall():
            open_ts, close_ts, o, h, l, c, v, bo, bh, bl, bc, ao, ah, al, ac, bcnt = row
            open_dt = datetime.fromtimestamp(open_ts, tz=CST).strftime("%Y-%m-%d %H:%M")
            close_dt = datetime.fromtimestamp(close_ts, tz=CST).strftime("%Y-%m-%d %H:%M")
            if interval == "1d":
                # 纽约17:00收盘的日线，close_dt 在次日凌晨 05:00/06:00 CST，用美东收盘日期或开盘日展示更直观
                ny_close_date = datetime.fromtimestamp(close_ts - 1, tz=TZ_NY).strftime("%Y-%m-%d")
                disp_dt = ny_close_date + " 00:00"
            else:
                disp_dt = close_dt
            item: Dict[str, Any] = {
                "open_ts": int(open_ts),
                "close_ts": int(close_ts),
                "timestamp": int(close_ts),
                "open_dt": open_dt,
                "close_dt": close_dt,
                "datetime": disp_dt,
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": float(v),
                "source": source,
            }
            if bo is not None and ao is not None:
                item["bid_open"] = float(bo)
                item["bid_high"] = float(bh)
                item["bid_low"] = float(bl)
                item["bid_close"] = float(bc)
                item["ask_open"] = float(ao)
                item["ask_high"] = float(ah)
                item["ask_low"] = float(al)
                item["ask_close"] = float(ac)
            if bcnt is not None:
                item["bar_count"] = int(bcnt)
            out.append(item)
        return out
    finally:
        conn.close()


def list_datasets(db_path: Path = DB_PATH) -> List[Dict[str, Any]]:
    conn = get_conn(db_path)
    try:
        cur = conn.execute(
            """
            SELECT source, interval, COUNT(*), MIN(open_ts), MAX(close_ts)
            FROM bars
            GROUP BY source, interval
            ORDER BY source, interval
            """
        )
        res = []
        for src, iv, cnt, mn, mx in cur.fetchall():
            res.append(
                {
                    "source": src,
                    "interval": iv,
                    "count": cnt,
                    "start": datetime.fromtimestamp(mn, tz=CST).strftime("%Y-%m-%d %H:%M"),
                    "end": datetime.fromtimestamp(mx, tz=CST).strftime("%Y-%m-%d %H:%M"),
                }
            )
        return res
    finally:
        conn.close()


def aggregate_bars(
    bars: List[Dict[str, Any]],
    target_interval: str,
    min_bars: Optional[int] = None,
    ny_close_daily: Optional[bool] = None,
    return_stats: bool = False,
) -> Any:
    """
    将低周期 K 线聚合为高周期 (如 1h -> 4h / 1d)，严格校验桶完整度并保留真实 Bid/Ask 报价：
      - 1d 默认采用国际伦敦金行业标准「纽约 17:00 收盘（自动适配美东夏冬令时）」日切
        （周日开盘自动归入周一，彻底消灭 ~1,300 根周日残缺日线；24/7 加密数据源自动回退 UTC 日切）。
      - 校验每桶有效低周期 K 线数量 (bar_count >= min_bars)，过滤样本边界、休市边缘与数据缺口残柱：
          * 1h -> 4h 默认 min_bars = 3（保留正常 4h 柱及每日 1h 休市结算的 3h 柱，剔除 1~2h 残柱）
          * 1h -> 1d 默认 min_bars = 12（保留完整 23~24h 与节假日 17~22h 交易日，剔除极短残柱）
    """
    if not bars:
        return ([], {"total_buckets": 0, "kept": 0, "dropped_incomplete": 0}) if return_stats else []

    iv_sec = INTERVAL_SECONDS[target_interval]
    src_name = str(bars[0].get("source", ""))
    if ny_close_daily is None:
        ny_close_daily = (target_interval == "1d") and (not src_name.startswith("binance_"))

    # 推断源周期步长，用于设置合理的默认完整度阈值
    sample_steps = [
        int(b["close_ts"]) - int(b["open_ts"])
        for b in bars[:50]
        if int(b.get("close_ts", 0)) > int(b.get("open_ts", 0))
    ]
    src_step = sorted(sample_steps)[len(sample_steps) // 2] if sample_steps else 3600
    if min_bars is None:
        if target_interval == "4h" and src_step == 3600:
            min_bars = 3
        elif target_interval == "1d" and src_step == 3600:
            min_bars = 12
        else:
            min_bars = 1

    buckets: Dict[Tuple[int, int], List[Dict[str, Any]]] = {}
    for b in bars:
        ots = int(b["open_ts"])
        if target_interval == "1d" and ny_close_daily:
            dt_ny = datetime.fromtimestamp(ots, tz=TZ_NY)
            trade_date = dt_ny.date() + timedelta(days=1) if dt_ny.hour >= 17 else dt_ny.date()
            b_open = int(datetime.combine(trade_date - timedelta(days=1), dt_time(17, 0), tzinfo=TZ_NY).timestamp())
            b_close = int(datetime.combine(trade_date, dt_time(17, 0), tzinfo=TZ_NY).timestamp())
            key = (b_open, b_close)
        else:
            b_open = (ots // iv_sec) * iv_sec
            b_close = b_open + iv_sec
            key = (b_open, b_close)
        buckets.setdefault(key, []).append(b)

    out: List[Dict[str, Any]] = []
    dropped_incomplete = 0
    for b_open, b_close in sorted(buckets.keys()):
        chunk = sorted(buckets[(b_open, b_close)], key=lambda x: int(x["open_ts"]))
        if len(chunk) < min_bars:
            dropped_incomplete += 1
            continue
        open_dt = datetime.fromtimestamp(b_open, tz=CST).strftime("%Y-%m-%d %H:%M")
        close_dt = datetime.fromtimestamp(b_close, tz=CST).strftime("%Y-%m-%d %H:%M")
        if target_interval == "1d":
            ny_date = datetime.fromtimestamp(b_close - 1, tz=TZ_NY).strftime("%Y-%m-%d")
            disp_dt = ny_date + " 00:00"
        else:
            disp_dt = close_dt

        item: Dict[str, Any] = {
            "open_ts": b_open,
            "close_ts": b_close,
            "timestamp": b_close,
            "open_dt": open_dt,
            "close_dt": close_dt,
            "datetime": disp_dt,
            "open": chunk[0]["open"],
            "high": max(x["high"] for x in chunk),
            "low": min(x["low"] for x in chunk),
            "close": chunk[-1]["close"],
            "volume": sum(x["volume"] for x in chunk),
            "source": chunk[0]["source"],
            "bar_count": len(chunk),
        }
        if all("bid_open" in x and "ask_open" in x for x in chunk):
            item["bid_open"] = chunk[0]["bid_open"]
            item["bid_high"] = max(x["bid_high"] for x in chunk)
            item["bid_low"] = min(x["bid_low"] for x in chunk)
            item["bid_close"] = chunk[-1]["bid_close"]
            item["ask_open"] = chunk[0]["ask_open"]
            item["ask_high"] = max(x["ask_high"] for x in chunk)
            item["ask_low"] = min(x["ask_low"] for x in chunk)
            item["ask_close"] = chunk[-1]["ask_close"]
        out.append(item)

    stats = {
        "total_buckets": len(buckets),
        "kept": len(out),
        "dropped_incomplete": dropped_incomplete,
    }
    return (out, stats) if return_stats else out


def import_generic_csv(
    csv_path: Path,
    source: str,
    interval: str,
    tz_offset_hours: int = 0,
    is_close_time: bool = False,
) -> int:
    """
    导入外部历史 CSV（兼容 Dukascopy / HistData / MetaTrader / 通用 OHLCV CSV）。
    自动识别列名: datetime/time/date/Gmt time, open, high, low, close, volume
    """
    iv_sec = INTERVAL_SECONDS[interval]
    src_tz = timezone(timedelta(hours=tz_offset_hours))
    bars: List[Dict[str, Any]] = []

    with csv_path.open("r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError("CSV 缺少表头")
        col_map = {c.strip().lower(): c for c in reader.fieldnames}

        def _col(*names: str) -> Optional[str]:
            for n in names:
                if n in col_map:
                    return col_map[n]
            return None

        c_dt = _col("open_dt", "datetime", "gmt time", "utc time", "time", "date", "timestamp")
        c_o = _col("open", "o")
        c_h = _col("high", "h")
        c_l = _col("low", "l")
        c_c = _col("close", "c")
        c_v = _col("volume", "vol", "v")
        if not all([c_dt, c_o, c_h, c_l, c_c]):
            raise ValueError(f"无法识别必要列，当前列为: {reader.fieldnames}")

        fmts = (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y.%m.%d %H:%M:%S",
            "%Y.%m.%d %H:%M",
            "%d.%m.%Y %H:%M:%S.%f",
            "%d.%m.%Y %H:%M:%S",
            "%Y-%m-%d",
        )
        for row in reader:
            raw_dt = row[c_dt].strip()
            if not raw_dt:
                continue
            if raw_dt.isdigit() and len(raw_dt) >= 9:
                ts = int(raw_dt)
                if ts > 10_000_000_000:
                    ts //= 1000
            else:
                # 去掉末尾可能的 GMT/UTC 字样
                cleaned = raw_dt.replace(" GMT", "").replace(" UTC", "").strip()
                dt_obj = None
                for fmt in fmts:
                    try:
                        dt_obj = datetime.strptime(cleaned, fmt).replace(tzinfo=src_tz)
                        break
                    except ValueError:
                        continue
                if dt_obj is None:
                    continue
                ts = int(dt_obj.timestamp())

            o = float(row[c_o])
            h = float(row[c_h])
            l = float(row[c_l])
            c = float(row[c_c])
            v = float(row[c_v]) if c_v and row.get(c_v) else 0.0
            if o <= 0 or c <= 0 or h < l:
                continue

            if is_close_time:
                close_ts = ts
                open_ts = ts - iv_sec
            else:
                open_ts = ts
                close_ts = ts + iv_sec

            bars.append(
                {
                    "open_ts": open_ts,
                    "close_ts": close_ts,
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "volume": v,
                }
            )
    return upsert_bars(source, interval, bars)


def import_dukascopy_bid_ask_csv(
    csv_path: Path,
    source: str = "dukascopy_xau",
    interval: str = "1h",
) -> Dict[str, Any]:
    """
    专用导入器：读取 Dukascopy Bid+Ask 合并 CSV (time_utc, bid_*, ask_*)，
    执行全量数据质量检验（缺失、乱序、重复、OHLC合法性、点差分布），
    按中间价 (Bid+Ask)/2 写入 SQLite 并自动聚合生成同源 4h / 1d。
    """
    import statistics as _stats

    iv_sec = INTERVAL_SECONDS[interval]
    bars: List[Dict[str, Any]] = []
    spreads: List[float] = []
    spreads_by_year: Dict[str, List[float]] = {}
    skipped_incomplete = 0
    invalid_ohlc = 0
    weekend_sat_bars = 0
    seen_ts = set()
    dup_ts = 0

    with csv_path.open("r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            raw_t = (row.get("time_utc") or "").strip()
            if not raw_t:
                continue
            dt_utc = datetime.strptime(raw_t.replace("Z", "+00:00"), "%Y-%m-%dT%H:%M:%S%z")
            open_ts = int(dt_utc.timestamp())
            if open_ts in seen_ts:
                dup_ts += 1
                continue
            seen_ts.add(open_ts)

            # 要求 Bid 与 Ask 均非空，保证中间价纯净无跳变
            req_fields = ("bid_open", "bid_high", "bid_low", "bid_close", "ask_open", "ask_high", "ask_low", "ask_close")
            if any(not (row.get(k) or "").strip() for k in req_fields):
                skipped_incomplete += 1
                continue

            bo, bh, bl, bc = float(row["bid_open"]), float(row["bid_high"]), float(row["bid_low"]), float(row["bid_close"])
            ao, ah, al, ac = float(row["ask_open"]), float(row["ask_high"]), float(row["ask_low"]), float(row["ask_close"])
            bv = float(row["bid_volume"]) if (row.get("bid_volume") or "").strip() else 0.0
            av = float(row["ask_volume"]) if (row.get("ask_volume") or "").strip() else 0.0

            o = round((bo + ao) / 2.0, 3)
            h = round((bh + ah) / 2.0, 3)
            l = round((bl + al) / 2.0, 3)
            c = round((bc + ac) / 2.0, 3)
            if not (o > 0 and c > 0 and h >= max(o, c) and l <= min(o, c) and h >= l):
                invalid_ohlc += 1
                continue

            sp = ac - bc
            if sp >= 0:
                spreads.append(sp)
                spreads_by_year.setdefault(raw_t[:4], []).append(sp)
            if dt_utc.weekday() == 5:
                weekend_sat_bars += 1

            bars.append({
                "open_ts": open_ts,
                "close_ts": open_ts + iv_sec,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": round(bv + av, 4),
                "bid_open": round(bo, 3),
                "bid_high": round(bh, 3),
                "bid_low": round(bl, 3),
                "bid_close": round(bc, 3),
                "ask_open": round(ao, 3),
                "ask_high": round(ah, 3),
                "ask_low": round(al, 3),
                "ask_close": round(ac, 3),
                "bar_count": 1,
            })

    bars.sort(key=lambda x: x["open_ts"])
    n1 = replace_bars(source, interval, bars)
    db_1h = query_bars(source, interval)
    if interval == "1h":
        bars_4h, stats_4h = aggregate_bars(db_1h, "4h", min_bars=3, return_stats=True)
        bars_1d, stats_1d = aggregate_bars(db_1h, "1d", min_bars=12, ny_close_daily=True, return_stats=True)
        n4 = replace_bars(source, "4h", bars_4h)
        nd = replace_bars(source, "1d", bars_1d)
    else:
        n4, nd = 0, 0
        stats_4h = {"dropped_incomplete": 0}
        stats_1d = {"dropped_incomplete": 0}

    spreads_sorted = sorted(spreads)
    p90 = spreads_sorted[int(len(spreads_sorted) * 0.90)] if spreads_sorted else 0.0
    p95 = spreads_sorted[int(len(spreads_sorted) * 0.95)] if spreads_sorted else 0.0
    return {
        "imported_1h": n1,
        "aggregated_4h": n4,
        "aggregated_1d": nd,
        "dropped_incomplete_4h": stats_4h["dropped_incomplete"],
        "dropped_incomplete_1d": stats_1d["dropped_incomplete"],
        "skipped_incomplete": skipped_incomplete,
        "invalid_ohlc": invalid_ohlc,
        "dup_ts": dup_ts,
        "weekend_sat_bars": weekend_sat_bars,
        "spread_mean": round(_stats.mean(spreads), 3) if spreads else 0.0,
        "spread_median": round(_stats.median(spreads), 3) if spreads else 0.0,
        "spread_p90": round(p90, 3),
        "spread_p95": round(p95, 3),
        "spread_by_year": {yr: round(_stats.mean(v), 3) for yr, v in sorted(spreads_by_year.items())},
    }


def export_to_csv(source: str, interval: str, out_path: Path) -> int:
    bars = query_bars(source, interval)
    if not bars:
        return 0
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["open_ts", "close_ts", "open_dt", "close_dt", "open", "high", "low", "close", "volume", "source"]
    if any("bid_open" in b for b in bars[:5]):
        fields += ["bid_open", "bid_high", "bid_low", "bid_close", "ask_open", "ask_high", "ask_low", "ask_close"]
    if any("bar_count" in b for b in bars[:5]):
        fields.append("bar_count")
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for b in bars:
            w.writerow({k: b.get(k, "") for k in fields})
    return len(bars)


def export_macro_csv(table: str, out_path: Path, db_path: Path = DB_PATH) -> int:
    """导出宏观日历表 (events -> macro_events) 或宏观序列 (series -> macro_series) 到 CSV"""
    table_map = {
        "events": ("macro_events", "SELECT event_id, event_ts, source, country, title, impact, tier, actual, forecast, previous, unit, updated_at FROM macro_events ORDER BY event_ts ASC"),
        "series": ("macro_series", "SELECT series_id, obs_date, value, open, high, low FROM macro_series ORDER BY series_id ASC, obs_date ASC"),
    }
    if table not in table_map:
        raise ValueError(f"不支持的表类型: {table}，仅支持 events / series")
    tbl_name, sql = table_map[table]
    conn = get_conn(db_path)
    try:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl_name,)).fetchone()
        if not exists:
            return 0
        cur = conn.execute(sql)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
    finally:
        conn.close()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        w.writerows(rows)
    return len(rows)


def hot_backup_db(dst_path: Path, src_path: Path = DB_PATH) -> Dict[str, Any]:
    """
    WAL 安全的 SQLite 在线热备份：
    即使后台 live_server.py 正在持续写入，也能无损合并 WAL 日志并导出完整一致的单文件数据库，
    随后执行 PRAGMA integrity_check 校验完整性。
    """
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_path.exists():
        dst_path.unlink()

    src_conn = sqlite3.connect(str(src_path), timeout=30.0)
    dst_conn = sqlite3.connect(str(dst_path))
    try:
        with dst_conn:
            src_conn.backup(dst_conn)
        check = dst_conn.execute("PRAGMA integrity_check;").fetchone()
        integrity = str(check[0]) if check else "unknown"
        if integrity != "ok":
            raise RuntimeError(f"热备份数据库完整性校验失败: {integrity}")
        size_mb = round(dst_path.stat().st_size / (1024 * 1024), 2)
        return {"path": str(dst_path), "size_mb": size_mb, "integrity": integrity}
    finally:
        dst_conn.close()
        src_conn.close()


def create_migration_bundle(
    out_path: Optional[Path] = None,
    include_raw_imports: bool = False,
    db_path: Path = DB_PATH,
) -> Dict[str, Any]:
    """
    一键生成可跨机迁移的完整归档包 (.tar.gz)：
      - 包含全部源码 (*.py / *.md / dashboard.html)
      - 包含 WAL 在线热备并校验通过的 data/market.db
      - 包含实时状态机 data/monitor_state.json 与提醒日志 data/alerts.log
      - 可选包含 data/raw_imports/ 原始历史 CSV
      - 附带 RESTORE_GUIDE.txt 迁移启动说明
    """
    proj_dir = Path(__file__).parent
    ts_tag = datetime.now(CST).strftime("%Y%m%d-%H%M%S")
    if out_path is None:
        out_path = proj_dir / "backups" / f"gold-quant-backup-{ts_tag}.tar.gz"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    root_arc = "gold-quant"
    included_files: List[str] = []

    with tempfile.TemporaryDirectory(prefix="gold_backup_") as tmp_dir:
        tmp_db = Path(tmp_dir) / "market.db"
        db_info = hot_backup_db(tmp_db, src_path=db_path)

        guide_text = (
            "国际黄金量化工作台 (gold-quant) 迁移恢复说明\n"
            "=========================================\n"
            f"打包时间 (北京时间): {datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"SQLite 完整性校验 : {db_info['integrity']} ({db_info['size_mb']} MB)\n\n"
            "在新电脑 (Mac / Linux / Windows，只需安装 Python 3.9+，零第三方依赖) 恢复步骤：\n"
            "  1. 解压归档包：\n"
            f"     tar -xzf {out_path.name}\n"
            "  2. 进入目录并启动实时看板与盯盘服务：\n"
            "     cd gold-quant\n"
            "     python3 live_server.py --port 8765\n"
            "  3. 浏览器打开 http://127.0.0.1:8765 即可原样接续全部历史数据、宏观日历与持仓状态机。\n"
        )

        with tarfile.open(out_path, "w:gz") as tar:
            # 1. 代码与文档
            for pattern in ("*.py", "*.md", "dashboard.html"):
                for p in sorted(proj_dir.glob(pattern)):
                    if p.is_file():
                        tar.add(p, arcname=f"{root_arc}/{p.name}")
                        included_files.append(p.name)

            # 2. WAL 热备数据库
            tar.add(tmp_db, arcname=f"{root_arc}/data/market.db")
            included_files.append("data/market.db")

            # 3. 实时状态机与日志
            for fname in ("monitor_state.json", "alerts.log"):
                fp = DATA_DIR / fname
                if fp.exists():
                    tar.add(fp, arcname=f"{root_arc}/data/{fname}")
                    included_files.append(f"data/{fname}")

            # 4. 可选原始 CSV 归档
            if include_raw_imports and RAW_IMPORTS_DIR.exists():
                for fp in sorted(RAW_IMPORTS_DIR.glob("*")):
                    if fp.is_file():
                        tar.add(fp, arcname=f"{root_arc}/data/raw_imports/{fp.name}")
                        included_files.append(f"data/raw_imports/{fp.name}")

            # 5. 写入迁移说明文件
            guide_bytes = guide_text.encode("utf-8")
            ti = tarfile.TarInfo(name=f"{root_arc}/RESTORE_GUIDE.txt")
            ti.size = len(guide_bytes)
            ti.mtime = int(datetime.now(timezone.utc).timestamp())
            tar.addfile(ti, io.BytesIO(guide_bytes))
            included_files.append("RESTORE_GUIDE.txt")

    bundle_mb = round(out_path.stat().st_size / (1024 * 1024), 2)
    return {
        "bundle_path": str(out_path),
        "bundle_size_mb": bundle_mb,
        "db_size_mb": db_info["size_mb"],
        "db_integrity": db_info["integrity"],
        "file_count": len(included_files),
        "datasets": list_datasets(db_path),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="SQLite 黄金行情数据库与一键热备迁移工具")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info", help="查看库内各数据源和周期的统计信息")

    p_imp = sub.add_parser("import-csv", help="导入外部历史 CSV 到 SQLite")
    p_imp.add_argument("--file", required=True, help="CSV 文件路径")
    p_imp.add_argument("--source", required=True, help="数据源名称 (如 dukascopy_xau)")
    p_imp.add_argument("--interval", required=True, choices=list(INTERVAL_SECONDS.keys()))
    p_imp.add_argument("--tz", type=int, default=0, help="CSV 时间列时区偏移小时 (UTC=0, 北京=8)")
    p_imp.add_argument("--close-time", action="store_true", help="如果 CSV 时间是收盘时间则加此参数")

    p_exp = sub.add_parser("export-csv", help="将指定数据源和周期导出为 CSV (含 Bid/Ask)")
    p_exp.add_argument("--source", required=True)
    p_exp.add_argument("--interval", required=True)
    p_exp.add_argument("--out", required=True)

    p_mexp = sub.add_parser("export-macro", help="导出宏观财经日历 (events) 或宏观利率/美元序列 (series) 到 CSV")
    p_mexp.add_argument("--table", required=True, choices=("events", "series"))
    p_mexp.add_argument("--out", required=True)

    p_bak = sub.add_parser("backup", help="WAL 在线热备并生成一键跨机迁移包 (.tar.gz，无需停服)")
    p_bak.add_argument("--out", default=None, help="自定义输出 .tar.gz 路径（默认写入 backups/ 目录）")
    p_bak.add_argument("--include-raw", action="store_true", help="同时打包 data/raw_imports/ 原始导入 CSV")

    args = parser.parse_args()
    if args.cmd == "info":
        items = list_datasets()
        if not items:
            print("数据库为空:", DB_PATH)
        else:
            print(f"SQLite 数据库: {DB_PATH}")
            for it in items:
                print(f"  [{it['source']:<16s}] {it['interval']:<4s} | {it['count']:>6d} 根 | {it['start']} ~ {it['end']}")
    elif args.cmd == "import-csv":
        n = import_generic_csv(Path(args.file), args.source, args.interval, args.tz, args.close_time)
        print(f"成功导入 {n} 根 K 线至 {DB_PATH} ({args.source} / {args.interval})")
    elif args.cmd == "export-csv":
        n = export_to_csv(args.source, args.interval, Path(args.out))
        print(f"已导出 {n} 根 K 线至 {args.out}")
    elif args.cmd == "export-macro":
        n = export_macro_csv(args.table, Path(args.out))
        print(f"已导出 {n} 条宏观 {args.table} 记录至 {args.out}")
    elif args.cmd == "backup":
        out_p = Path(args.out) if args.out else None
        rep = create_migration_bundle(out_path=out_p, include_raw_imports=args.include_raw)
        print("=" * 72)
        print("  ✅ 黄金量化工作台 WAL 在线热备与迁移包已生成（服务无需停止）")
        print(f"  压缩包路径 : {rep['bundle_path']}")
        print(f"  压缩包体积 : {rep['bundle_size_mb']} MB (内含 {rep['file_count']} 个文件)")
        print(f"  数据库校验 : PRAGMA integrity_check = {rep['db_integrity']} (热备库 {rep['db_size_mb']} MB)")
        print("  包含数据集 :")
        for it in rep["datasets"]:
            print(f"    - [{it['source']:<14s}] {it['interval']:<3s}: {it['count']:>6d} 根 ({it['start']} ~ {it['end']})")
        print("=" * 72)


if __name__ == "__main__":
    main()
