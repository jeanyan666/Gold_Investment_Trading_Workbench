#!/usr/bin/env python3
"""
宏观因子与财经日历模块 (macro_feed.py)
零第三方依赖、全免费免 API Key：
1. 宏观日线与实时锚（存入 SQLite data/market.db -> macro_series）：
   - DXY (美元指数): 新浪外汇日K线 (DINIW) + 实时报价
   - US10Y (美国10年期国债名义收益率): 美联储 FRED 公开 CSV (DGS10)
   - TIPS10Y (美国10年期实际利率): 美联储 FRED 公开 CSV (DFII10)
2. 财经日历（存入 SQLite data/market.db -> macro_events，历史事件自动永久归档）：
   - 主源 1：Forex Factory 本周官方 JSON (ff_calendar_thisweek.json)
   - 主源 2：华尔街见闻宏观日历公开接口（覆盖过去30天历史 + 本周 + 下两周，自带中文名与实际/预期/前值）
3. 方案 A 实时新闻风控门控 (evaluate_news_risk)：
   - 仅对 Tier-1 核弹级美元数据（非农 NFP / CPI / Core PCE / FOMC利率决议及鲍威尔发布会）生效：
     * 空仓时：数据公布前 2 小时 ~ 公布后 1 小时禁止新开仓；
     * 持仓时：绝不自动收紧止损防插针，仅在公布前 1 小时触发静音预警供人工复核浮盈。
"""

from __future__ import annotations

import concurrent.futures
import csv
import io
import json
import math
import os
import re
import ssl
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from storage import DB_PATH, get_conn, CST

def _build_ssl_context() -> ssl.SSLContext:
    macos_ca = "/etc/ssl/cert.pem"
    if os.path.exists(macos_ca):
        return ssl.create_default_context(cafile=macos_ca)
    return ssl.create_default_context()


SSL_CTX = _build_ssl_context()
HEADERS_GENERIC = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
HEADERS_SINA = {**HEADERS_GENERIC, "Referer": "https://finance.sina.com.cn"}

# Tier-1 核弹级黄金波动事件（仅此类事件触发方案 A 禁开新仓保护窗）
TIER1_PATTERNS = (
    # 非农就业 / 失业率
    r"non[-\s]?farm",
    r"季调后非农就业",
    r"非农就业人口",
    r"非农就业人数变动",
    r"美国\d+月失业率",
    r"^unemployment rate$",
    # CPI 通胀
    r"\bcpi\b",
    r"核心cpi",
    r"美国\d+月.*cpi",
    # PCE 通胀
    r"\bpce\b",
    r"核心pce",
    r"pce物价指数",
    # FOMC 利率决议 / 美联储主席讲话
    r"\bfomc\b",
    r"federal funds rate",
    r"美联储.*利率决定",
    r"美联储.*利率决议",
    r"美联储公布利率",
    r"美联储主席.*新闻发布会",
    r"powell speaks",
    r"fed chair.*speaks",
    r"fomc press conference",
)

# 排除明显非宏观指标的噪声标题（如企业财报、听证会、拍卖等）
NOISE_PATTERNS = (
    r"黄仁勋", r"英伟达", r"财报", r"听证会", r"国债拍卖", r"国债竞拍",
    r"eia天然气", r"石油钻井", r"api原油", r"股指期货",
)


def init_macro_tables(db_path: Path = DB_PATH) -> None:
    conn = get_conn(db_path)
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS macro_events (
                    event_id   TEXT PRIMARY KEY,
                    event_ts   INTEGER NOT NULL,
                    source     TEXT NOT NULL,
                    country    TEXT NOT NULL,
                    title      TEXT NOT NULL,
                    impact     TEXT NOT NULL,
                    tier       INTEGER NOT NULL DEFAULT 2,
                    actual     TEXT DEFAULT '',
                    forecast   TEXT DEFAULT '',
                    previous   TEXT DEFAULT '',
                    unit       TEXT DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_macro_events_ts ON macro_events(event_ts);"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS macro_series (
                    series_id TEXT NOT NULL,
                    obs_date  TEXT NOT NULL,
                    value     REAL NOT NULL,
                    open      REAL,
                    high      REAL,
                    low       REAL,
                    PRIMARY KEY (series_id, obs_date)
                );
                """
            )
    finally:
        conn.close()


def classify_event_tier(title: str, impact: str, country: str) -> int:
    """
    判定事件对伦敦金的冲击等级：
      - 1: Tier-1 核弹级（非农/CPI/PCE/FOMC利率决议/鲍威尔发布会）-> 触发方案A禁开仓保护
      - 2: 高影响（GDP/ISM/ADP/零售销售/PPI/初请失业金等美元重磅数据）-> 仅展示预警，不拦截开仓
      - 3: 中低影响
    """
    t = title.strip()
    tl = t.lower()
    if country not in ("USD", "美国"):
        return 3
    if any(re.search(p, tl) for p in NOISE_PATTERNS):
        return 3
    # 剔除仅“预期调查/联储官员例行讲话/会议纪要”误标为 Tier-1
    if any(re.search(p, tl) for p in TIER1_PATTERNS):
        if "密歇根" in t or "通胀预期" in t or "纪要" in t or "fomc member" in tl:
            return 2
        return 1
    if impact in ("High", "3", "4", "5"):
        return 2
    return 3


def _http_get_text(url: str, headers: Dict[str, str] = HEADERS_GENERIC, timeout: int = 10) -> str:
    ctx = ssl.create_default_context(cafile="/etc/ssl/cert.pem")
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def fetch_wscn_kline(prod_code: str, count: int = 120) -> List[Tuple[str, float, float, float, float]]:
    """从华尔街见闻行情直连拉取海外利率/汇率日K线 (US10YR.OTC / US2YR.OTC)，国内直连秒级稳定"""
    url = (
        f"https://api-ddc-wscn.awtmt.com/market/kline?"
        f"prod_code={prod_code}&tick_count={count}&period_type=86400&fields=tick_at,open_px,close_px,high_px,low_px"
    )
    raw = _http_get_text(url, timeout=8)
    data = json.loads(raw)
    lines = (((data.get("data") or {}).get("candle") or {}).get(prod_code) or {}).get("lines") or []
    rows: List[Tuple[str, float, float, float, float]] = []
    for item in lines:
        if len(item) < 5:
            continue
        # 返回顺序: [open_px, close_px, high_px, low_px, tick_at]
        try:
            o, c, h, l, ts = float(item[0]), float(item[1]), float(item[2]), float(item[3]), int(item[4])
            d = datetime.fromtimestamp(ts, tz=CST).strftime("%Y-%m-%d")
            if c > 0:
                rows.append((d, c, o, h, l))
        except Exception:
            continue
    return rows


def fetch_forexfactory_events() -> List[Dict[str, Any]]:
    raw = _http_get_text("https://nfs.faireconomy.media/ff_calendar_thisweek.json", timeout=8)
    arr = json.loads(raw)
    out: List[Dict[str, Any]] = []
    for idx, it in enumerate(arr):
        country = str(it.get("country") or "").strip().upper()
        impact = str(it.get("impact") or "").strip()
        if country != "USD" or impact not in ("High", "Medium"):
            continue
        raw_dt = str(it.get("date") or "").strip()
        if not raw_dt:
            continue
        try:
            dt = datetime.fromisoformat(raw_dt)
            ts = int(dt.timestamp())
        except Exception:
            continue
        title = str(it.get("title") or "").strip()
        tier = classify_event_tier(title, impact, country)
        if tier > 2 and impact != "High":
            continue
        out.append({
            "event_id": f"ff|{ts}|{re.sub(r'[^a-z0-9]+', '_', title.lower())[:40]}",
            "event_ts": ts,
            "source": "forexfactory",
            "country": "USD",
            "title": title,
            "impact": impact,
            "tier": tier,
            "actual": str(it.get("actual") or "").strip(),
            "forecast": str(it.get("forecast") or "").strip(),
            "previous": str(it.get("previous") or "").strip(),
            "unit": "",
        })
    return out


def fetch_wscn_events(days_back: int = 14, days_ahead: int = 14) -> List[Dict[str, Any]]:
    """分段拉取华尔街见闻美国高影响宏观日历（每段最多 14 天，避免单次跨度过大被接口截断）"""
    now = int(time.time())
    chunks = [
        (now - days_back * 86400, now),
        (now, now + days_ahead * 86400),
    ]
    out: List[Dict[str, Any]] = []
    seen_ids = set()
    for start, end in chunks:
        url = f"https://api-one-wscn.awtmt.com/apiv1/finance/macrodatas?start={start}&end={end}"
        raw = _http_get_text(url, timeout=15)
        data = json.loads(raw)
        items = (data.get("data") or {}).get("items") or []
        for it in items:
            country = str(it.get("country") or "").strip()
            if country != "美国":
                continue
            imp = int(it.get("importance") or 0)
            title = str(it.get("title") or "").strip()
            if not title or imp < 3:
                continue
            if any(re.search(p, title.lower()) for p in NOISE_PATTERNS):
                continue
            ts = int(it.get("public_date") or 0)
            if ts <= 0:
                continue
            ev_id = f"wscn|{it.get('id')}"
            if ev_id in seen_ids:
                continue
            seen_ids.add(ev_id)
            has_num = any(str(it.get(k) or "").strip() for k in ("actual", "forecast", "previous"))
            tier = classify_event_tier(title, "High" if imp >= 3 else "Medium", country)
            if (not has_num) and tier > 1:
                continue
            out.append({
                "event_id": ev_id,
                "event_ts": ts,
                "source": "wscn",
                "country": "USD",
                "title": title,
                "impact": "High",
                "tier": tier,
                "actual": str(it.get("actual") or "").strip(),
                "forecast": str(it.get("forecast") or "").strip(),
                "previous": str(it.get("previous") or "").strip(),
                "unit": str(it.get("unit") or "").strip(),
            })
    return out


def upsert_macro_events(events: List[Dict[str, Any]], db_path: Path = DB_PATH) -> int:
    if not events:
        return 0
    init_macro_tables(db_path)
    now_str = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    rows = [
        (
            e["event_id"], int(e["event_ts"]), e["source"], e["country"],
            e["title"], e["impact"], int(e["tier"]),
            e.get("actual", ""), e.get("forecast", ""), e.get("previous", ""), e.get("unit", ""),
            now_str,
        )
        for e in events
    ]
    conn = get_conn(db_path)
    try:
        with conn:
            conn.executemany(
                """
                INSERT INTO macro_events (
                    event_id, event_ts, source, country, title, impact, tier,
                    actual, forecast, previous, unit, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    event_ts   = excluded.event_ts,
                    title      = excluded.title,
                    impact     = excluded.impact,
                    tier       = excluded.tier,
                    actual     = CASE WHEN excluded.actual != '' THEN excluded.actual ELSE macro_events.actual END,
                    forecast   = CASE WHEN excluded.forecast != '' THEN excluded.forecast ELSE macro_events.forecast END,
                    previous   = CASE WHEN excluded.previous != '' THEN excluded.previous ELSE macro_events.previous END,
                    unit       = excluded.unit,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
        return len(rows)
    finally:
        conn.close()


def query_macro_events(
    start_ts: Optional[int] = None,
    end_ts: Optional[int] = None,
    db_path: Path = DB_PATH,
) -> List[Dict[str, Any]]:
    init_macro_tables(db_path)
    conn = get_conn(db_path)
    try:
        clauses = ["1=1"]
        params: List[Any] = []
        if start_ts is not None:
            clauses.append("event_ts >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            clauses.append("event_ts <= ?")
            params.append(int(end_ts))
        sql = (
            "SELECT event_id, event_ts, source, country, title, impact, tier, actual, forecast, previous, unit, updated_at "
            f"FROM macro_events WHERE {' AND '.join(clauses)} ORDER BY event_ts ASC, tier ASC"
        )
        raw_rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    # 跨源去重：同一时刻同为 Tier-1 时优先保留中文 wscn，否则保留全部独立事件
    out: List[Dict[str, Any]] = []
    seen_wscn_t1_ts = {int(r[1]) for r in raw_rows if r[2] == "wscn" and int(r[6]) == 1}
    seen_wscn_ts = {int(r[1]) for r in raw_rows if r[2] == "wscn"}
    for r in raw_rows:
        ev_id, ts, src, country, title, impact, tier, act, fc, prev, unit, upd = r
        ts_i = int(ts)
        if src == "forexfactory" and ((int(tier) == 1 and ts_i in seen_wscn_t1_ts) or (int(tier) == 2 and ts_i in seen_wscn_ts)):
            continue
        dt_cst = datetime.fromtimestamp(ts_i, tz=CST).strftime("%Y-%m-%d %H:%M")
        out.append({
            "event_id": ev_id,
            "event_ts": ts_i,
            "datetime": dt_cst,
            "source": src,
            "country": country,
            "title": title,
            "impact": impact,
            "tier": int(tier),
            "actual": act or "",
            "forecast": fc or "",
            "previous": prev or "",
            "unit": unit or "",
            "updated_at": upd,
        })
    return out


def fetch_sina_dxy_series() -> List[Tuple[str, float, float, float, float]]:
    url = "https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/cb/NewForexService.getDayKLine?symbol=DINIW"
    raw = _http_get_text(url, headers=HEADERS_SINA, timeout=10)
    m = re.search(r'"([^"]+)"', raw)
    if not m:
        return []
    rows: List[Tuple[str, float, float, float, float]] = []
    for rec in m.group(1).split("|")[-180:]:
        parts = rec.strip().split(",")
        if len(parts) < 5:
            continue
        try:
            # 格式: date, open, low, high, close
            d = parts[0].strip()
            o, l, h, c = float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4])
            if c > 0:
                rows.append((d, c, o, h, l))
        except ValueError:
            continue
    # 尝试用实时行情更新当天最新值
    try:
        rt_raw = _http_get_text("https://hq.sinajs.cn/list=DINIW", headers=HEADERS_SINA, timeout=5)
        m2 = re.search(r'"([^"]+)"', rt_raw)
        if m2:
            p = m2.group(1).split(",")
            if len(p) >= 11:
                cur_c = float(p[1])
                cur_o = float(p[5]) if p[5] else cur_c
                cur_h = float(p[6]) if p[6] else cur_c
                cur_l = float(p[7]) if p[7] else cur_c
                cur_d = p[10].strip()
                if cur_c > 0 and len(cur_d) == 10:
                    rows = [x for x in rows if x[0] != cur_d] + [(cur_d, cur_c, cur_o, cur_h, cur_l)]
    except Exception:
        pass
    return rows


def fetch_fred_series(series_code: str, days_back: int = 240) -> List[Tuple[str, float, None, None, None]]:
    since = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%d")
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_code}&cosd={since}"
    raw = _http_get_text(url, timeout=22)
    rows: List[Tuple[str, float, None, None, None]] = []
    reader = csv.reader(io.StringIO(raw))
    next(reader, None)
    for r in reader:
        if len(r) < 2:
            continue
        d, v = r[0].strip(), r[1].strip()
        if not v or v == ".":
            continue
        try:
            rows.append((d, float(v), None, None, None))
        except ValueError:
            continue
    return rows


def upsert_macro_series(series_id: str, rows: List[Tuple[str, float, Any, Any, Any]], db_path: Path = DB_PATH) -> int:
    if not rows:
        return 0
    init_macro_tables(db_path)
    conn = get_conn(db_path)
    try:
        with conn:
            conn.executemany(
                """
                INSERT INTO macro_series (series_id, obs_date, value, open, high, low)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(series_id, obs_date) DO UPDATE SET
                    value = excluded.value,
                    open  = excluded.open,
                    high  = excluded.high,
                    low   = excluded.low
                """,
                [(series_id, d, v, o, h, l) for d, v, o, h, l in rows],
            )
        return len(rows)
    finally:
        conn.close()


def query_macro_series(series_id: str, limit: int = 120, db_path: Path = DB_PATH) -> List[Dict[str, Any]]:
    init_macro_tables(db_path)
    conn = get_conn(db_path)
    try:
        cur = conn.execute(
            """
            SELECT obs_date, value FROM (
                SELECT obs_date, value FROM macro_series
                WHERE series_id = ? ORDER BY obs_date DESC LIMIT ?
            ) ORDER BY obs_date ASC
            """,
            (series_id, limit),
        )
        return [{"date": d, "value": float(v)} for d, v in cur.fetchall()]
    finally:
        conn.close()


def refresh_macro_data(db_path: Path = DB_PATH) -> Dict[str, Any]:
    """顺序稳定拉取国内直连宏观因子(DXY / US10Y / US2Y)与双源财经日历(WSCN + ForexFactory)，自动落盘 SQLite"""
    init_macro_tables(db_path)
    status: Dict[str, Any] = {"ok": [], "errors": []}

    # 1. 日历双源：优先华尔街见闻(国内直连稳、含历史+未来两周)，补拉 ForexFactory
    for name, fn in (("wscn", lambda: fetch_wscn_events(14, 14)), ("forexfactory", fetch_forexfactory_events)):
        try:
            evs = fn()
            n = upsert_macro_events(evs, db_path)
            status["ok"].append(f"{name}:{n}")
        except Exception as e:
            status["errors"].append(f"{name}:{e}")

    # 2. 宏观三锚（全部国内直连秒开）：DXY(新浪) + US10Y(华尔街见闻/FRED兜底) + US2Y(华尔街见闻)
    def _fetch_us10y():
        try:
            r = fetch_wscn_kline("US10YR.OTC", 120)
            if r:
                return r
        except Exception:
            pass
        return fetch_fred_series("DGS10", 180)

    for sid, fn in (
        ("DXY", fetch_sina_dxy_series),
        ("US10Y", _fetch_us10y),
        ("US2Y", lambda: fetch_wscn_kline("US2YR.OTC", 120)),
    ):
        try:
            rows = fn()
            n = upsert_macro_series(sid, rows, db_path)
            status["ok"].append(f"{sid}:{n}")
        except Exception as e:
            status["errors"].append(f"{sid}:{e}")

    return status


def evaluate_news_risk(
    events: List[Dict[str, Any]],
    now_ts: int,
    pre_block_sec: int = 2 * 3600,
    post_block_sec: int = 1 * 3600,
    warn_before_sec: int = 1 * 3600,
) -> Dict[str, Any]:
    """
    方案 A 实时新闻风控门控（纯函数，易于单元测试）：
    - 仅 Tier-1 核弹级美元数据（非农/CPI/PCE/FOMC/鲍威尔）触发禁开新仓保护窗（前2h ~ 后1h）；
    - 公布前 1h 内返回 warn_event 用于触发一次性静音预警（持仓时不自动收紧止损，仅提醒人工复核浮盈）。
    """
    tier1 = [e for e in events if int(e.get("tier", 3)) == 1]
    blocking_events: List[Dict[str, Any]] = []
    warn_events: List[Dict[str, Any]] = []
    upcoming_t1: List[Dict[str, Any]] = []
    upcoming_all: List[Dict[str, Any]] = []

    for e in events:
        ets = int(e["event_ts"])
        if ets >= now_ts - post_block_sec:
            upcoming_all.append(e)
        if int(e.get("tier", 3)) != 1:
            continue
        delta = ets - now_ts  # 正数表示距离公布还有多少秒
        if -post_block_sec <= delta <= pre_block_sec:
            blocking_events.append({**e, "delta_sec": delta})
        if 0 < delta <= warn_before_sec:
            warn_events.append({**e, "delta_sec": delta})
        if delta > 0:
            upcoming_t1.append({**e, "delta_sec": delta})

    upcoming_t1.sort(key=lambda x: x["delta_sec"])
    blocking_events.sort(key=lambda x: abs(x["delta_sec"]))
    warn_events.sort(key=lambda x: x["delta_sec"])

    next_t1 = upcoming_t1[0] if upcoming_t1 else None
    active_block = blocking_events[0] if blocking_events else None

    if active_block:
        d = active_block["delta_sec"]
        phase = f"距公布 {max(0, d // 60)} 分钟" if d >= 0 else f"已公布 {abs(d) // 60} 分钟（余震观察期）"
        reason = f"核弹数据【{active_block['title']}】保护窗生效中（{phase}），暂停自动新开仓"
    else:
        reason = "当前不在核弹数据保护窗内，策略正常允许新开仓"

    return {
        "block_new_entry": active_block is not None,
        "blocking_event": active_block,
        "block_reason": reason,
        "warn_event": warn_events[0] if warn_events else None,
        "next_tier1": next_t1,
        "tier1_count_upcoming": len(upcoming_t1),
        "pre_block_hours": round(pre_block_sec / 3600.0, 1),
        "post_block_hours": round(post_block_sec / 3600.0, 1),
    }


def _pearson_corr(xs: List[float], ys: List[float]) -> Optional[float]:
    n = min(len(xs), len(ys))
    if n < 10:
        return None
    mx = sum(xs[:n]) / n
    my = sum(ys[:n]) / n
    num = sum((xs[i] - mx) * (ys[i] - my) for i in range(n))
    dx = math.sqrt(sum((xs[i] - mx) ** 2 for i in range(n)))
    dy = math.sqrt(sum((ys[i] - my) ** 2 for i in range(n)))
    if dx <= 0 or dy <= 0:
        return None
    return round(num / (dx * dy), 2)


def _analyze_factor(
    series_id: str,
    label: str,
    unit: str,
    pts: List[Dict[str, Any]],
    gold_by_date: Dict[str, float],
) -> Dict[str, Any]:
    if not pts:
        return {
            "id": series_id, "label": label, "unit": unit, "latest": None, "latest_date": "",
            "chg_1d": None, "chg_5d": None, "ma20": None, "gold_bias": "neutral",
            "gold_bias_cn": "暂无数据", "corr_20d": None, "corr_note": "样本不足", "sparkline": [],
        }
    vals = [p["value"] for p in pts]
    latest = vals[-1]
    latest_date = pts[-1]["date"]
    prev1 = vals[-2] if len(vals) >= 2 else latest
    prev5 = vals[-6] if len(vals) >= 6 else vals[0]
    chg_1d = round(latest - prev1, 3)
    chg_5d = round(latest - prev5, 3)
    ma20 = round(sum(vals[-20:]) / min(20, len(vals)), 3)

    # 美元指数 & 美债收益率与黄金呈负相关：低于MA20且5日走弱 -> 对黄金顺风(tailwind)
    diff_ma = latest - ma20
    thresh = 0.25 if series_id == "DXY" else 0.04
    if diff_ma <= -thresh:
        bias, bias_cn = "tailwind", "🟢 利多黄金（顺风）"
    elif diff_ma >= thresh:
        bias, bias_cn = "headwind", "🔴 压制黄金（逆风）"
    else:
        bias, bias_cn = "neutral", "🟡 贴近均线（中性）"

    # 计算与黄金日线收益率的 20 日滚动相关性
    common_dates = [p["date"] for p in pts if p["date"] in gold_by_date]
    pmap = {p["date"]: p["value"] for p in pts}
    corr = None
    if len(common_dates) >= 12:
        recent = common_dates[-22:]
        g_rets, f_rets = [], []
        for k in range(1, len(recent)):
            d0, d1 = recent[k - 1], recent[k]
            if gold_by_date[d0] > 0:
                g_rets.append((gold_by_date[d1] - gold_by_date[d0]) / gold_by_date[d0])
                f_rets.append(pmap[d1] - pmap[d0])
        corr = _pearson_corr(g_rets, f_rets)

    if corr is None:
        corr_note = "样本不足"
    elif corr <= -0.35:
        corr_note = f"负相关有效 ({corr:+.2f})"
    elif corr >= 0.15:
        corr_note = f"避险钝化/同涨 ({corr:+.2f})"
    else:
        corr_note = f"相关性偏弱 ({corr:+.2f})"

    return {
        "id": series_id,
        "label": label,
        "unit": unit,
        "latest": round(latest, 3 if series_id == "DXY" else 2),
        "latest_date": latest_date,
        "chg_1d": chg_1d,
        "chg_5d": chg_5d,
        "ma20": ma20,
        "gold_bias": bias,
        "gold_bias_cn": bias_cn,
        "corr_20d": corr,
        "corr_note": corr_note,
        "sparkline": pts[-60:],
    }


def build_macro_snapshot(
    gold_1d_bars: List[Dict[str, Any]],
    now_ts: Optional[int] = None,
    db_path: Path = DB_PATH,
) -> Dict[str, Any]:
    """构建供网页新 Tab 页与顶部风险条直接渲染的完整宏观与日历快照"""
    if now_ts is None:
        now_ts = int(time.time())
    init_macro_tables(db_path)

    gold_by_date = {b["datetime"][:10]: float(b["close"]) for b in gold_1d_bars if b.get("close")}
    dxy = _analyze_factor("DXY", "美元指数 (DXY)", "", query_macro_series("DXY", 120, db_path), gold_by_date)
    us10y = _analyze_factor("US10Y", "10年美债收益率 (US10Y)", "%", query_macro_series("US10Y", 120, db_path), gold_by_date)
    us2y = _analyze_factor("US2Y", "2年美债收益率 (美联储政策锚)", "%", query_macro_series("US2Y", 120, db_path), gold_by_date)

    factors = [dxy, us10y, us2y]
    score = sum(1 if f["gold_bias"] == "tailwind" else (-1 if f["gold_bias"] == "headwind" else 0) for f in factors)
    if score >= 2:
        overall = {"bias": "tailwind", "label": "🟢 宏观顺风（美元与利率偏弱，利于黄金多头）", "score": score}
    elif score <= -2:
        overall = {"bias": "headwind", "label": "🔴 宏观逆风（美元与利率走强，黄金多头承压）", "score": score}
    else:
        overall = {"bias": "neutral", "label": "🟡 宏观中性拉锯（各因子方向分歧，以4H技术面为主）", "score": score}

    # 读取过去 14 天 ~ 未来 14 天的已归档 + 待公布高影响事件
    events = query_macro_events(now_ts - 14 * 86400, now_ts + 14 * 86400, db_path)
    risk = evaluate_news_risk(events, now_ts)

    return {
        "updated_at": datetime.fromtimestamp(now_ts, tz=CST).strftime("%Y-%m-%d %H:%M:%S"),
        "overall": overall,
        "factors": factors,
        "risk": risk,
        "events": events,
    }


if __name__ == "__main__":
    st = refresh_macro_data()
    print("Refresh status:", st)
    snap = build_macro_snapshot([])
    print("Overall:", snap["overall"])
    for f in snap["factors"]:
        print(f"  {f['id']:8s}: {f['latest']} (MA20={f['ma20']}, 1d={f['chg_1d']}, 5d={f['chg_5d']}) -> {f['gold_bias_cn']}")
    print("Risk:", snap["risk"]["block_reason"], "| next_tier1:", snap["risk"]["next_tier1"])
    print(f"Events loaded: {len(snap['events'])} (Tier-1: {sum(1 for e in snap['events'] if e['tier']==1)})")
