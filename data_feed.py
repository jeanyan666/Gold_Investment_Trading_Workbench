#!/usr/bin/env python3
"""
国际黄金行情数据拉取模块 (V2.0 —— 单源隔离 + 统一 UTC 开盘/收盘时间戳 + SQLite 增量持久化)

设计原则：
1. 严禁跨数据源混拼覆盖：每个数据源写入 SQLite 独立的 source 分区，绝不互相覆盖。
2. 内部统一采用 UTC 秒级 open_ts（开盘时刻）与 close_ts（收盘时刻）：
   - 新浪 / 东财分钟与小时线返回“收盘时间” -> 自动反推 open_ts = close_ts - interval_sec
   - Dukascopy / Yahoo / Binance 返回“开盘时间” -> 自动计算 close_ts = open_ts + interval_sec
3. 支持两类核心场景：
   - 实时盯盘单源 (sina_xau: 15m/1h/4h, eastmoney_xau: 1d)，增量写入 data/market.db
   - 多年历史回测源 (dukascopy_xau: 2019~当前 多年 XAU/USD 现货 1H K线，零外部依赖 lzma 解码)
"""

from __future__ import annotations

import argparse
import csv as _csv_mod
import io
import json
import lzma
import os
import ssl
import struct
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta, time as dt_time
from typing import List, Dict, Any, Optional
from zoneinfo import ZoneInfo

from storage import (
    DATA_DIR,
    DB_PATH,
    CST,
    TZ_NY,
    INTERVAL_SECONDS,
    upsert_bars,
    replace_bars,
    query_bars,
    aggregate_bars,
    list_datasets,
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
}

DEFAULT_LIVE_SOURCE: Dict[str, str] = {
    "15m": "sina_xau",
    "1h": "sina_xau",
    "4h": "sina_xau",
    "1d": "eastmoney_xau",
}


def _build_ssl_context() -> ssl.SSLContext:
    macos_ca = "/etc/ssl/cert.pem"
    if os.path.exists(macos_ca):
        return ssl.create_default_context(cafile=macos_ca)
    return ssl.create_default_context()


SSL_CTX = _build_ssl_context()


def _http_get(url: str, extra_headers: Optional[Dict[str, str]] = None, timeout: int = 15) -> bytes:
    headers = dict(HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        return resp.read()


# ========================= 1. 新浪伦敦金 (实时盯盘主源) =========================

def fetch_sina_xau_klines(interval: str = "1h", datalen: int = 1023) -> List[Dict[str, Any]]:
    """
    拉取新浪财经伦敦现货黄金 XAU 分钟/小时 K 线。
    新浪返回的是北京时间「收盘时间」，这里统一解析为 (open_ts, close_ts)。
    """
    scale_map = {"5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240}
    if interval not in scale_map:
        raise ValueError(f"Sina 不支持周期: {interval}")
    scale = scale_map[interval]
    iv_sec = INTERVAL_SECONDS[interval]

    url = f"https://gu.sina.cn/ft/api/jsonp.php/var%20_XAU=/GlobalService.getMink?symbol=XAU&type={scale}"
    raw = _http_get(url, extra_headers={"Referer": "https://finance.sina.com.cn/"})
    text = raw.decode("utf-8", errors="ignore")
    l_idx = text.find("[")
    r_idx = text.rfind("]")
    if l_idx == -1 or r_idx == -1:
        raise ValueError("Sina 响应解析失败")
    arr = json.loads(text[l_idx : r_idx + 1])

    bars: List[Dict[str, Any]] = []
    for item in arr[-datalen:]:
        dt_str = item.get("d") or item.get("date")
        if not dt_str:
            continue
        fmt = "%Y-%m-%d %H:%M:%S" if len(dt_str) > 16 else "%Y-%m-%d %H:%M"
        close_ts = int(datetime.strptime(dt_str, fmt).replace(tzinfo=CST).timestamp())
        open_ts = close_ts - iv_sec

        o = float(item.get("o") or item.get("open"))
        h = float(item.get("h") or item.get("high"))
        l = float(item.get("l") or item.get("low"))
        c = float(item.get("c") or item.get("close"))
        v = float(item.get("v") or item.get("volume") or 0.0)
        if o <= 0 or c <= 0 or h < l:
            continue
        bars.append({
            "open_ts": open_ts,
            "close_ts": close_ts,
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "volume": v,
        })
    return bars


# ========================= 2. 东方财富伦敦金 (日线主源) =========================

def fetch_eastmoney_xau_klines(interval: str = "1d", lmt: int = 1000) -> List[Dict[str, Any]]:
    """拉取东方财富伦敦现货黄金 (122.XAU) 独立分区 K 线"""
    klt_map = {"15m": "15", "1h": "60", "1d": "101"}
    if interval not in klt_map:
        raise ValueError(f"EastMoney 不支持周期: {interval}")
    iv_sec = INTERVAL_SECONDS[interval]

    url = (
        "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        f"?secid=122.XAU&fields1=f1,f2,f3,f4,f5,f6"
        f"&fields2=f51,f52,f53,f54,f55,f56,f57&klt={klt_map[interval]}&fqt=0&end=20500101&lmt={lmt}"
    )
    raw = _http_get(url, extra_headers={"Referer": "https://quote.eastmoney.com/"})
    payload = json.loads(raw.decode("utf-8"))
    klines = (payload.get("data") or {}).get("klines") or []

    bars: List[Dict[str, Any]] = []
    for line in klines:
        parts = line.split(",")
        if len(parts) < 6:
            continue
        dt_str = parts[0]
        if interval == "1d" or len(dt_str) == 10:
            # 修复6小时未来函数：国际伦敦金日线在纽约17:00收盘（次日05:00夏/06:00冬北京时间），绝非午夜00:00！
            d_obj = datetime.strptime(dt_str[:10], "%Y-%m-%d").date()
            open_ts = int(datetime.combine(d_obj - timedelta(days=1), dt_time(17, 0), tzinfo=TZ_NY).timestamp())
            close_ts = int(datetime.combine(d_obj, dt_time(17, 0), tzinfo=TZ_NY).timestamp())
        else:
            close_ts = int(datetime.strptime(dt_str, "%Y-%m-%d %H:%M").replace(tzinfo=CST).timestamp())
            open_ts = close_ts - iv_sec

        o, c, h, l, v = float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4]), float(parts[5])
        if o <= 0 or c <= 0 or h < l:
            continue
        bars.append({
            "open_ts": open_ts,
            "close_ts": close_ts,
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "volume": v,
        })
    return bars


# ========================= 2.5 国内上海金 Au99.99 (人民币元/克，银行积存金锚) =========================

def sanitize_sge_ohlc(o: float, h: float, l: float, c: float) -> tuple[float, float, float, float]:
    """
    清洗上金所 Au9999 历史数据中的 1 秒单笔乌龙错价影线：
    仅在当日实体涨跌幅 < 4%（正常交易日）且上/下影线偏离实体超过 8% 时，将异常影线钳制至合理边界；
    完整保留真实剧烈波动日（如实体涨跌 >= 4% 的大跌/大涨日），绝不误伤真实行情。
    """
    body_lo = min(o, c)
    body_hi = max(o, c)
    body_chg_pct = abs(c - o) / max(o, 1e-6) * 100.0
    if body_chg_pct < 4.0:
        if body_lo > 0 and (body_lo - l) / body_lo > 0.08:
            l = round(body_lo * 0.99, 2)
        if body_hi > 0 and (h - body_hi) / body_hi > 0.08:
            h = round(body_hi * 1.01, 2)
    h = max(h, body_hi)
    l = min(l, body_lo)
    return round(o, 2), round(h, 2), round(l, 2), round(c, 2)


def fetch_sge_au9999_1d(lmt: int = 6000) -> List[Dict[str, Any]]:
    """
    拉取上海黄金交易所 Au99.99 现货日线（单位：人民币 元/克，覆盖 2004 ~ 至今 23 年历史！）。
    主源：东方财富 118.AU9999；兜底源：华尔街见闻 AU9999.SGE。
    收盘时刻严格对齐上金所日盘 15:30 北京时间（避免盘中提前误判收盘）。
    """
    bars: List[Dict[str, Any]] = []
    try:
        url = (
            "https://push2his.eastmoney.com/api/qt/stock/kline/get"
            f"?secid=118.AU9999&fields1=f1,f2,f3,f4,f5,f6"
            f"&fields2=f51,f52,f53,f54,f55,f56&klt=101&fqt=0&end=20500101&lmt={lmt}"
        )
        raw = _http_get(url, extra_headers={"Referer": "https://quote.eastmoney.com/"}, timeout=12)
        klines = (json.loads(raw.decode("utf-8")).get("data") or {}).get("klines") or []
        for line in klines:
            parts = line.split(",")
            if len(parts) < 6:
                continue
            d_obj = datetime.strptime(parts[0][:10], "%Y-%m-%d").date()
            open_ts = int(datetime.combine(d_obj - timedelta(days=1), dt_time(20, 0), tzinfo=CST).timestamp())
            close_ts = int(datetime.combine(d_obj, dt_time(15, 30), tzinfo=CST).timestamp())
            o, c, h, l, v = float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4]), float(parts[5])
            if o <= 0 or c <= 0 or h < l:
                continue
            o, h, l, c = sanitize_sge_ohlc(o, h, l, c)
            bars.append({
                "open_ts": open_ts,
                "close_ts": close_ts,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": v,
            })
        if bars:
            return bars
    except Exception:
        pass

    # 兜底：华尔街见闻 AU9999.SGE
    url_w = (
        "https://api-ddc-wscn.awtmt.com/market/kline?"
        "prod_code=AU9999.SGE&tick_count=500&period_type=86400&fields=tick_at,open_px,close_px,high_px,low_px"
    )
    raw_w = _http_get(url_w, timeout=10)
    lines = (((json.loads(raw_w.decode("utf-8")).get("data") or {}).get("candle") or {}).get("AU9999.SGE") or {}).get("lines") or []
    for item in lines:
        if len(item) < 5:
            continue
        o, c, h, l, ts = float(item[0]), float(item[1]), float(item[2]), float(item[3]), int(item[4])
        d_obj = datetime.fromtimestamp(ts, tz=CST).date()
        open_ts = int(datetime.combine(d_obj - timedelta(days=1), dt_time(20, 0), tzinfo=CST).timestamp())
        close_ts = int(datetime.combine(d_obj, dt_time(15, 30), tzinfo=CST).timestamp())
        if o > 0 and c > 0 and h >= l:
            o, h, l, c = sanitize_sge_ohlc(o, h, l, c)
            bars.append({
                "open_ts": open_ts,
                "close_ts": close_ts,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 0.0,
            })
    return bars


# ========================= 3. Dukascopy 多年免费现货黄金 1H 数据 =========================

def fetch_dukascopy_xau_1h_month(year: int, month: int) -> List[Dict[str, Any]]:
    """
    从瑞士杜高斯贝银行 (Dukascopy) 拉取单月 XAU/USD 1H 现货 K 线。
    正确路径为按月 0-indexed：/{year}/{month-1:02d}/BID_candles_hour_1.bi5
    每条 24 字节大端 >IIIIIf：[自月初UTC秒偏移, open*1000, close*1000, low*1000, high*1000, volume]
    """
    url = f"https://datafeed.dukascopy.com/datafeed/XAUUSD/{year}/{month - 1:02d}/BID_candles_hour_1.bi5"
    raw_compressed = _http_get(url, timeout=12)
    if not raw_compressed:
        return []
    raw_bytes = lzma.decompress(raw_compressed)
    rec_size = 24
    count = len(raw_bytes) // rec_size
    if count == 0:
        return []

    month_start_ts = int(datetime(year, month, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    bars: List[Dict[str, Any]] = []
    for idx in range(count):
        off, o_i, c_i, l_i, h_i, vol = struct.unpack_from(">IIIIIf", raw_bytes, idx * rec_size)
        if vol <= 0.0 and o_i == c_i == l_i == h_i:
            continue
        o, c, l, h = o_i / 1000.0, c_i / 1000.0, l_i / 1000.0, h_i / 1000.0
        if not (500.0 < o < 20000.0 and 500.0 < c < 20000.0 and h >= l):
            continue
        open_ts = month_start_ts + int(off)
        close_ts = open_ts + 3600
        bars.append({
            "open_ts": open_ts,
            "close_ts": close_ts,
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "volume": round(float(vol), 3),
        })
    return bars


def backfill_dukascopy_history(start_year: int = 2020, end_year: Optional[int] = None) -> Dict[str, Any]:
    """按月并发拉取多年 Dukascopy 纯净 XAU/USD 1H 现货历史并写入 SQLite (source='dukascopy_xau')"""
    now_utc = datetime.now(timezone.utc)
    if end_year is None:
        end_year = now_utc.year

    tasks = []
    for yr in range(start_year, end_year + 1):
        max_m = now_utc.month if yr == now_utc.year else 12
        for mo in range(1, max_m + 1):
            tasks.append((yr, mo))

    all_1h: List[Dict[str, Any]] = []
    failed_months: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(fetch_dukascopy_xau_1h_month, yr, mo): (yr, mo) for yr, mo in tasks}
        for fut in as_completed(futs):
            yr, mo = futs[fut]
            try:
                mb = fut.result()
                if mb:
                    all_1h.extend(mb)
                else:
                    failed_months.append({"month": f"{yr}-{mo:02d}", "error": "返回空数据"})
            except Exception as e:
                failed_months.append({"month": f"{yr}-{mo:02d}", "error": str(e)})

    if failed_months:
        failed_months.sort(key=lambda x: x["month"])
        sample = ", ".join(f"{x['month']}({x['error']})" for x in failed_months[:8])
        more = f" 等共 {len(failed_months)} 个月" if len(failed_months) > 8 else ""
        print(f"[回填告警] Dukascopy 缺失/失败月份 ({len(failed_months)}/{len(tasks)}): {sample}{more}")

    if not all_1h:
        return {"1h": 0, "4h": 0, "1d": 0, "failed_months": failed_months}

    all_1h.sort(key=lambda x: x["open_ts"])
    n1 = upsert_bars("dukascopy_xau", "1h", all_1h)
    bars_1h_db = query_bars("dukascopy_xau", "1h")
    n4 = upsert_bars("dukascopy_xau", "4h", aggregate_bars(bars_1h_db, "4h"))
    nd = upsert_bars("dukascopy_xau", "1d", aggregate_bars(bars_1h_db, "1d"))
    return {"1h": n1, "4h": n4, "1d": nd, "failed_months": failed_months}


def _fetch_binance_vision_month(symbol: str, interval: str, year: int, month: int) -> List[Dict[str, Any]]:
    """
    从 data.binance.vision 公开静态归档拉取单月黄金锚定币 (PAXGUSDT, 1枚=1伦敦金衡盎司) K线。
    注意：Binance 2025年起部分月份时间戳改为微秒(16位)，这里自动兼容毫秒(13位)与微秒(16位)。
    """
    iv_sec = INTERVAL_SECONDS[interval]
    url = f"https://data.binance.vision/data/spot/monthly/klines/{symbol}/{interval}/{symbol}-{interval}-{year}-{month:02d}.zip"
    raw = _http_get(url, timeout=15)
    bars: List[Dict[str, Any]] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        csv_name = zf.namelist()[0]
        with zf.open(csv_name) as cf:
            text = io.TextIOWrapper(cf, encoding="utf-8")
            for row in _csv_mod.reader(text):
                if not row or not row[0].isdigit():
                    continue
                raw_ts = int(row[0])
                if raw_ts > 10_000_000_000_000:  # 微秒 (16位)
                    open_ts = raw_ts // 1_000_000
                elif raw_ts > 10_000_000_000:    # 毫秒 (13位)
                    open_ts = raw_ts // 1_000
                else:
                    open_ts = raw_ts
                o, h, l, c, v = float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])
                if o <= 0 or c <= 0 or h < l:
                    continue
                bars.append({
                    "open_ts": open_ts,
                    "close_ts": open_ts + iv_sec,
                    "open": round(o, 2),
                    "high": round(h, 2),
                    "low": round(l, 2),
                    "close": round(c, 2),
                    "volume": round(v, 3),
                })
    return bars


def backfill_paxg_history(start_year: int = 2021, end_year: Optional[int] = None, interval: str = "1h") -> Dict[str, Any]:
    """
    并发下载 5~6 年完整 PAXGUSDT (1:1 实物黄金) 月度归档并写入 SQLite (source='binance_paxg')，
    同时自动聚合生成同源 4h 与 1d 数据，供多年大数据回测、成本敏感性与 Walk-Forward 检验。
    """
    now_utc = datetime.now(timezone.utc)
    if end_year is None:
        end_year = now_utc.year
    tasks = []
    for yr in range(start_year, end_year + 1):
        max_m = (now_utc.month - 1) if yr == now_utc.year else 12
        for mo in range(1, max_m + 1):
            tasks.append((yr, mo))

    all_bars: List[Dict[str, Any]] = []
    ok_months = 0
    failed_months: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {pool.submit(_fetch_binance_vision_month, "PAXGUSDT", interval, yr, mo): (yr, mo) for yr, mo in tasks}
        for fut in as_completed(futs):
            yr, mo = futs[fut]
            try:
                mb = fut.result()
                if mb:
                    all_bars.extend(mb)
                    ok_months += 1
                else:
                    failed_months.append({"month": f"{yr}-{mo:02d}", "error": "返回空数据"})
            except Exception as e:
                failed_months.append({"month": f"{yr}-{mo:02d}", "error": str(e)})

    if failed_months:
        failed_months.sort(key=lambda x: x["month"])
        sample = ", ".join(f"{x['month']}({x['error']})" for x in failed_months[:8])
        more = f" 等共 {len(failed_months)} 个月" if len(failed_months) > 8 else ""
        print(f"[回填告警] PAXG({interval}) 缺失/失败月份 ({len(failed_months)}/{len(tasks)}): {sample}{more}")

    if not all_bars:
        return {interval: 0, "failed_months": failed_months}

    all_bars.sort(key=lambda x: x["open_ts"])
    n_main = upsert_bars("binance_paxg", interval, all_bars)
    out: Dict[str, Any] = {interval: n_main, "months": ok_months, "failed_months": failed_months}
    if interval == "1h":
        db_1h = query_bars("binance_paxg", "1h")
        out["4h"] = upsert_bars("binance_paxg", "4h", aggregate_bars(db_1h, "4h"))
        out["1d"] = upsert_bars("binance_paxg", "1d", aggregate_bars(db_1h, "1d"))
    return out


# ========================= 4. 统一对外数据接口 =========================

def refresh_live_source(interval: str, source: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    拉取单一实时数据源并增量写入 SQLite（不覆盖早期历史），返回库内最新 K 线。
    """
    src = source or DEFAULT_LIVE_SOURCE[interval]
    fetched: List[Dict[str, Any]] = []
    if src == "sina_xau":
        fetched = fetch_sina_xau_klines(interval=interval, datalen=1023)
    elif src == "eastmoney_xau":
        fetched = fetch_eastmoney_xau_klines(interval=interval, lmt=1000)
    elif src == "sge_au9999":
        fetched = fetch_sge_au9999_1d(lmt=6000)
    else:
        raise ValueError(f"不支持在线刷新的源: {src}")

    if fetched:
        if src == "eastmoney_xau" and interval == "1d":
            # 清理历史上按午夜00:00写入的旧主键，统一对齐 NY 17:00 收盘戳
            replace_bars(src, interval, fetched)
        else:
            upsert_bars(src, interval, fetched)
    return query_bars(src, interval)


def get_gold_klines(
    interval: str = "1h",
    force_refresh: bool = False,
    source: Optional[str] = None,
    limit_latest: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    统一读取接口：
    - 默认严格按单一数据源从 SQLite 读取，严禁混拼！
    - force_refresh=True 时先增量拉取该单一源并写入 SQLite，再返回完整序列。
    """
    src = source or DEFAULT_LIVE_SOURCE[interval]
    if force_refresh:
        try:
            refresh_live_source(interval, source=src)
        except Exception as e:
            print(f"[行情警告] 刷新 {src}/{interval} 失败 ({e})，回退使用 SQLite 已有数据")
    bars = query_bars(src, interval, limit_latest=limit_latest)
    if not bars and not force_refresh:
        try:
            refresh_live_source(interval, source=src)
            bars = query_bars(src, interval, limit_latest=limit_latest)
        except Exception as e:
            raise RuntimeError(f"无法获取 {src}/{interval} 行情数据: {e}")
    return bars


def migrate_legacy_csvs_to_sqlite() -> None:
    """将 V1 旧版 data/xauusd_*.csv 中纯净单源的历史迁移进 SQLite（只做一次性兼容）"""
    import csv as _csv

    for iv in ("15m", "1h", "4h", "1d"):
        p = DATA_DIR / f"xauusd_{iv}.csv"
        if not p.exists():
            continue
        iv_sec = INTERVAL_SECONDS[iv]
        by_src: Dict[str, List[Dict[str, Any]]] = {}
        with p.open("r", encoding="utf-8") as f:
            for row in _csv.DictReader(f):
                raw_src = row.get("source", "")
                if "EastMoney" in raw_src:
                    src_key = "eastmoney_xau"
                elif "Sina" in raw_src:
                    src_key = "sina_xau"
                else:
                    src_key = "legacy_csv"
                ts = int(row["timestamp"])
                if iv == "1d":
                    open_ts = ts
                    close_ts = ts + 86400
                else:
                    close_ts = ts
                    open_ts = ts - iv_sec
                by_src.setdefault(src_key, []).append({
                    "open_ts": open_ts,
                    "close_ts": close_ts,
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row.get("volume", 0.0)),
                })
        for sk, arr in by_src.items():
            upsert_bars(sk, iv, arr)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="国际黄金单源行情拉取与多年历史回填")
    parser.add_argument("--backfill-dukascopy", action="store_true", help="从 Dukascopy 拉取多年 XAU/USD 1H 现货历史")
    parser.add_argument("--backfill-paxg", action="store_true", help="从 Binance Vision 静态归档并发拉取多年 PAXGUSDT(1:1伦敦金) 历史")
    parser.add_argument("--interval", default="1h", choices=["15m", "1h"], help="回填周期 (默认 1h)")
    parser.add_argument("--start-year", type=int, default=2021, help="历史回填起始年份 (默认 2021)")
    parser.add_argument("--live", action="store_true", help="刷新实时盯盘单源 (sina_xau 15m/1h/4h + eastmoney_xau 1d)")
    parser.add_argument("--migrate", action="store_true", help="迁移旧 CSV 数据到 SQLite")
    args = parser.parse_args()

    if args.migrate:
        migrate_legacy_csvs_to_sqlite()
        print("旧 CSV 迁移完成。")

    if args.backfill_dukascopy:
        counts = backfill_dukascopy_history(start_year=args.start_year)
        print(f"Dukascopy 多年历史回填完成: {counts}")

    if args.backfill_paxg:
        counts = backfill_paxg_history(start_year=args.start_year, interval=args.interval)
        print(f"PAXGUSDT (1:1实物黄金) 多年历史回填完成: {counts}")

    if args.live or (not args.backfill_dukascopy and not args.backfill_paxg and not args.migrate):
        for iv in ("15m", "1h", "4h", "1d"):
            try:
                data = get_gold_klines(iv, force_refresh=True)
                if data:
                    print(
                        f"[{iv}] {data[-1]['source']:<14s} | 共 {len(data):>5d} 根 | "
                        f"{data[0]['open_dt']} ~ {data[-1]['close_dt']} | 最新: ${data[-1]['close']:.2f}"
                    )
            except Exception as e:
                print(f"[{iv}] 拉取失败: {e}")

    print("\n当前 SQLite 库汇总:")
    for it in list_datasets():
        print(f"  [{it['source']:<14s}] {it['interval']:<4s} | {it['count']:>6d} 根 | {it['start']} ~ {it['end']}")
