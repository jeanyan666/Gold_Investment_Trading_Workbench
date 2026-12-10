#!/usr/bin/env python3
"""
构建本地交互式【国际黄金量化买卖点观察与模拟交易工作台】(dashboard.html)
零外部依赖，直接用浏览器打开即可查看 15m / 1h / 4h / 1d 真实伦敦金 K 线、买卖点标记、
实时参数调优对比、资金曲线、逐笔交易复盘表以及本地模拟跟单记录本。

用法：
  python3 build_dashboard.py            # 基于本地缓存生成 dashboard.html
  python3 build_dashboard.py --refresh  # 先联网拉取最新国际金价再生成
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from storage import query_bars
from data_feed import get_gold_klines, DEFAULT_LIVE_SOURCE

OUT_HTML = Path(__file__).parent / "dashboard.html"


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>国际黄金 (XAU/USD) 量化买卖点观察与模拟交易工作台</title>
<style>
  :root {
    --bg: #0b1018;
    --panel: #131b26;
    --panel-2: #192331;
    --border: #263447;
    --text: #e6edf5;
    --muted: #8b9bb0;
    --gold: #f5b841;
    --up: #10b981;
    --down: #ef4444;
    --blue: #3b82f6;
    --purple: #a855f7;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 0;
    background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", sans-serif;
    font-size: 13px; line-height: 1.45;
  }
  .app-shell { display: flex; min-height: 100vh; }
  .side-nav {
    width: 226px; flex-shrink: 0;
    background: #0f1621; border-right: 1px solid var(--border);
    display: flex; flex-direction: column; justify-content: space-between;
    position: sticky; top: 0; height: 100vh; padding: 18px 14px 14px;
    z-index: 40;
  }
  .side-brand { display: flex; align-items: center; gap: 10px; padding: 0 4px; }
  .au-badge {
    width: 38px; height: 38px; flex-shrink: 0; border-radius: 10px;
    background: linear-gradient(135deg, #d4a347, #8b601c);
    color: #fff; font-weight: 800; font-size: 16px; letter-spacing: 0.4px;
    display: flex; align-items: center; justify-content: center;
    box-shadow: 0 3px 10px rgba(245,184,65,0.22);
  }
  .side-brand-text h1 { margin: 0; font-size: 15px; font-weight: 700; color: var(--text); line-height: 1.25; }
  .side-brand-text .brand-sub { font-size: 11px; color: var(--muted); margin-top: 2px; }
  .side-divider { border: none; border-top: 1px solid var(--border); margin: 14px 0 16px; }
  .side-sec-title { font-size: 11px; color: var(--muted); padding: 0 10px; margin-bottom: 8px; letter-spacing: 1px; }
  .side-menu { display: flex; flex-direction: column; gap: 4px; }
  .side-item {
    width: 100%; text-align: left; background: transparent; border: none;
    border-left: 3px solid transparent; border-radius: 0 8px 8px 0;
    padding: 9px 10px; font-size: 13px; font-weight: 500; color: var(--muted);
    cursor: pointer; display: flex; align-items: center; justify-content: space-between; gap: 6px;
    white-space: nowrap; transition: all 0.15s;
  }
  .side-item:hover { background: rgba(255,255,255,0.04); color: var(--text); }
  .side-item.active {
    background: rgba(245,184,65,0.14); border-left-color: var(--gold);
    color: var(--gold); font-weight: 700;
  }
  .side-item .nav-num {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px; opacity: 0.72; margin-right: 6px;
  }
  .side-item.active .nav-num { opacity: 1; color: var(--gold); }
  .side-footer { display: flex; flex-direction: column; gap: 8px; padding-top: 12px; border-top: 1px solid var(--border); }
  .main-content { flex: 1; min-width: 0; padding: 12px 18px 24px; }
  @media (max-width: 920px) {
    .app-shell { flex-direction: column; }
    .side-nav {
      width: 100%; height: auto; position: relative; border-right: none; border-bottom: 1px solid var(--border);
      padding: 10px 14px; gap: 10px;
    }
    .side-divider, .side-sec-title { display: none; }
    .side-menu { flex-direction: row; flex-wrap: wrap; }
    .side-item { width: auto; border-left: none; border-bottom: 2px solid transparent; border-radius: 7px; padding: 6px 10px; }
    .side-item.active { border-left: none; border-bottom-color: var(--gold); }
    .side-footer { flex-direction: row; align-items: center; justify-content: space-between; border-top: none; padding-top: 0; }
  }
  .topbar {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 10px; padding-bottom: 10px; border-bottom: 1px solid var(--border); margin-bottom: 10px;
  }
  .topbar-left, .topbar-right { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .seg-control {
    display: inline-flex; background: var(--panel); border: 1px solid var(--border);
    border-radius: 8px; padding: 2px; gap: 2px;
  }
  .seg-btn {
    border: none; background: transparent; color: var(--muted); border-radius: 6px;
    padding: 5px 11px; font-size: 12px; font-weight: 600; cursor: pointer; transition: all 0.15s;
  }
  .seg-btn:hover { color: var(--text); }
  .seg-btn.active { background: rgba(245,184,65,0.18); color: var(--gold); }
  .seg-btn.jicun-active { background: rgba(16,185,129,0.20); color: #34d399; }
  .status-pill {
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
    padding: 6px 10px; border-radius: 8px;
    background: var(--panel); border: 1px solid var(--border); font-size: 11px; color: var(--muted);
    cursor: default; white-space: nowrap;
  }
  .status-dot { width: 7px; height: 7px; border-radius: 50%; background: #10b981; display: inline-block; flex-shrink: 0; }
  .status-dot.warn { background: #f5b841; }
  .status-dot.danger { background: #ef4444; }
  .subbar {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 8px; margin-bottom: 10px; min-height: 30px;
  }
  .subbar-left, .subbar-right { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .macro-chip {
    display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 99px;
    background: rgba(59,130,246,0.08); border: 1px solid rgba(59,130,246,0.24);
    color: var(--muted); font-size: 11px; cursor: pointer; transition: border-color 0.15s;
  }
  .macro-chip:hover { border-color: rgba(59,130,246,0.55); color: var(--text); }
  .macro-chip.warn { background: rgba(245,158,11,0.12); border-color: rgba(245,158,11,0.45); color: #fcd34d; }
  .macro-chip.danger { background: rgba(239,68,68,0.16); border-color: rgba(239,68,68,0.6); color: #fca5a5; }
  .alert-banner {
    display: none; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px;
    margin-bottom: 10px; padding: 7px 12px; border-radius: 8px; font-size: 12px;
  }
  .alert-banner.show { display: flex; }
  .alert-banner.warn { background: rgba(245,184,65,0.12); border: 1px solid rgba(245,184,65,0.45); color: #fde68a; }
  .alert-banner.danger { background: rgba(239,68,68,0.16); border: 1px solid rgba(239,68,68,0.6); color: #fecaca; }
  .card {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 10px; padding: 14px;
  }
  .card h2 {
    margin: 0 0 10px; font-size: 14px; font-weight: 600;
    display: flex; justify-content: space-between; align-items: center;
  }
  .btn-group { display: flex; gap: 5px; flex-wrap: wrap; }
  button, select, input[type="number"], input[type="text"] {
    background: var(--panel-2); color: var(--text);
    border: 1px solid var(--border); border-radius: 6px;
    padding: 5px 10px; font-size: 12px; cursor: pointer;
  }
  button.active { background: var(--gold); color: #111; border-color: var(--gold); font-weight: 600; }
  button.primary { background: var(--blue); border-color: var(--blue); color: #fff; font-weight: 600; }
  button.up-btn { background: rgba(16,185,129,0.18); border-color: var(--up); color: #34d399; font-weight: 600; }
  button.down-btn { background: rgba(239,68,68,0.18); border-color: var(--down); color: #f87171; font-weight: 600; }
  button.ghost-btn { background: transparent; border-color: var(--border); color: var(--muted); padding: 4px 9px; font-size: 11px; }
  button.ghost-btn:hover { color: var(--text); border-color: #3b4f69; }
  button.drawer-active { background: rgba(245,184,65,0.16); border-color: var(--gold); color: var(--gold); font-weight: 600; }
  .param-row { margin-bottom: 10px; }
  .param-row label { display: flex; justify-content: space-between; color: var(--muted); margin-bottom: 3px; font-size: 12px; }
  .param-row label span { color: var(--text); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  input[type="range"] { width: 100%; accent-color: var(--gold); cursor: pointer; }
  .alloc-group { display: none; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 12px; color: var(--muted); }
  .alloc-group.show { display: flex; }
  .alloc-pill {
    padding: 4px 11px; border-radius: 99px; font-size: 11px; font-weight: 600;
    background: var(--panel); border: 1px solid var(--border); color: var(--muted); cursor: pointer;
  }
  .alloc-pill:hover { color: var(--text); }
  .alloc-pill.active { background: #10b981; border-color: #10b981; color: #0b1018; }
  button:disabled { opacity: 0.35; cursor: not-allowed; }
  /* 主诊断卡片：左结论 + 右三锚点 */
  .diag-box {
    background: linear-gradient(100deg, rgba(245,184,65,0.10), rgba(19,27,38,0.92) 48%, rgba(59,130,246,0.06));
    border: 1px solid rgba(245,184,65,0.36); border-radius: 10px;
    padding: 13px 16px; margin-bottom: 10px;
    display: grid; grid-template-columns: 1.15fr 1.85fr; gap: 14px; align-items: center;
  }
  .diag-box.jicun-theme {
    background: linear-gradient(100deg, rgba(16,185,129,0.11), rgba(19,27,38,0.92) 48%, rgba(59,130,246,0.06));
    border-color: rgba(16,185,129,0.36);
  }
  @media (max-width: 980px) { .diag-box { grid-template-columns: 1fr; } }
  .diag-left { display: flex; flex-direction: column; gap: 5px; }
  .diag-badge { font-size: 18px; font-weight: 800; letter-spacing: 0.2px; line-height: 1.25; }
  .diag-action { font-size: 12px; color: var(--muted); line-height: 1.45; }
  .diag-action b { color: var(--text); }
  .anchor-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 9px; }
  @media (max-width: 720px) { .anchor-grid { grid-template-columns: 1fr; } }
  .p-pill {
    background: rgba(11, 16, 24, 0.62); border: 1px solid var(--border);
    border-radius: 8px; padding: 9px 12px;
  }
  .p-pill .p-lbl { font-size: 11px; color: var(--muted); }
  .p-pill .p-num { font-size: 17px; font-weight: 700; font-family: ui-monospace, monospace; margin-top: 3px; }
  .p-pill .p-sub { font-size: 11px; color: var(--muted); margin-top: 2px; }
  /* 1排4格核心KPI + 可展开详细统计条 */
  .kpi-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 10px; }
  @media (max-width: 900px) { .kpi-grid { grid-template-columns: repeat(2, 1fr); } }
  .kpi { background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 9px 12px; }
  .kpi .k-label { color: var(--muted); font-size: 11px; display: flex; justify-content: space-between; align-items: center; }
  .kpi .k-val { font-size: 16px; font-weight: 700; margin-top: 3px; font-family: ui-monospace, monospace; }
  .kpi .k-sub { font-size: 11px; color: var(--muted); margin-top: 2px; }
  .kpi-detail-bar {
    display: none; flex-wrap: wrap; gap: 16px; align-items: center;
    margin: -4px 0 10px; padding: 7px 14px; border-radius: 8px;
    background: var(--panel); border: 1px dashed var(--border); font-size: 12px; color: var(--muted);
  }
  .kpi-detail-bar.show { display: flex; }
  .kpi-detail-bar b { color: var(--text); font-family: ui-monospace, monospace; }
  /* 侧滑抽屉：默认收起，主图100%全宽 */
  .param-drawer {
    position: fixed; top: 58px; right: 16px; bottom: 16px; width: 324px; max-width: calc(100vw - 32px);
    background: var(--panel); border: 1px solid var(--gold); border-radius: 12px;
    padding: 14px; overflow-y: auto; z-index: 80;
    box-shadow: -8px 12px 36px rgba(0, 0, 0, 0.58);
    transform: translateX(115%); opacity: 0; pointer-events: none;
    transition: transform 0.2s ease, opacity 0.18s ease;
  }
  .param-drawer.open { transform: translateX(0); opacity: 1; pointer-events: auto; }
  .canvas-box { position: relative; width: 100%; }
  canvas { display: block; width: 100%; border-radius: 6px; background: #0d141e; }
  .chart-toolbar {
    display: flex; flex-wrap: wrap; gap: 10px; font-size: 11px; color: var(--muted);
    margin-bottom: 8px; align-items: center; justify-content: space-between;
  }
  .chart-meta-pill {
    font-family: ui-monospace, monospace; font-size: 11px; color: var(--muted);
    background: rgba(11,16,24,0.6); border: 1px solid var(--border); padding: 2px 8px; border-radius: 5px;
  }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { padding: 7px 9px; border-bottom: 1px solid var(--border); text-align: left; }
  th { color: var(--muted); font-weight: 600; position: sticky; top: 0; background: var(--panel); }
  .pos-green { color: var(--up); font-weight: 600; }
  .neg-red { color: var(--down); font-weight: 600; }
  .tag { display: inline-block; padding: 2px 6px; border-radius: 4px; font-size: 11px; font-weight: 600; }
  .tag-long { background: rgba(16,185,129,0.16); color: #34d399; }
  .tag-short { background: rgba(239,68,68,0.16); color: #f87171; }
  .scroll-table { max-height: 300px; overflow-y: auto; }
  /* 底部全宽Tab切换区 */
  .bottom-card { margin-top: 12px; }
  .subtab-header {
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;
    border-bottom: 1px solid var(--border); padding-bottom: 10px; margin-bottom: 10px;
  }
  .subtab-btns { display: flex; gap: 6px; }
  .subtab-btn {
    padding: 6px 13px; border-radius: 7px; border: 1px solid var(--border);
    background: var(--panel-2); color: var(--muted); font-size: 12px; font-weight: 600; cursor: pointer;
  }
  .subtab-btn.active { background: rgba(245,184,65,0.15); border-color: var(--gold); color: var(--gold); }
  .tab-badge {
    font-size: 10px; padding: 2px 6px; border-radius: 99px; font-weight: 700;
    background: rgba(239,68,68,0.22); color: #fca5a5;
    white-space: nowrap; flex-shrink: 0; line-height: 1.2;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .macro-strip {
    display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px;
    margin: -4px 0 12px; padding: 7px 12px; border-radius: 8px; font-size: 12px;
    background: rgba(59,130,246,0.08); border: 1px solid rgba(59,130,246,0.28); color: var(--text);
  }
  .macro-strip.warn { background: rgba(245,158,11,0.14); border-color: rgba(245,158,11,0.55); }
  .macro-strip.danger { background: rgba(239,68,68,0.16); border-color: rgba(239,68,68,0.65); }
  .macro-cards { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 14px; }
  @media (max-width: 1100px) { .macro-cards { grid-template-columns: repeat(2, 1fr); } }
  @media (max-width: 640px) { .macro-cards { grid-template-columns: 1fr; } }
  .macro-card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 13px 14px;
    display: flex; flex-direction: column; justify-content: space-between; gap: 6px;
  }
  .macro-card .mc-title { font-size: 12px; color: var(--muted); display: flex; justify-content: space-between; }
  .macro-card .mc-val { font-size: 22px; font-weight: 700; font-family: ui-monospace, monospace; }
  .macro-card .mc-sub { font-size: 11px; color: var(--muted); line-height: 1.5; }
  .tier-badge-1 { background: rgba(239,68,68,0.22); color: #fca5a5; padding: 2px 7px; border-radius: 4px; font-size: 11px; font-weight: 700; }
  .tier-badge-2 { background: rgba(245,158,11,0.18); color: #fcd34d; padding: 2px 7px; border-radius: 4px; font-size: 11px; font-weight: 600; }
  .cal-row-active { background: rgba(239,68,68,0.12); }
  .cal-row-past { opacity: 0.62; }
</style>
</head>
<body>

<div class="app-shell">
  <!-- 左侧清晰目录导航栏 -->
  <aside class="side-nav">
    <div>
      <div class="side-brand">
        <div class="au-badge">Au</div>
        <div class="side-brand-text">
          <h1 id="pageTitle">黄金量化工作台</h1>
          <div class="brand-sub" id="brandSub">国际伦敦金 · 4H波段 V3</div>
        </div>
      </div>
      <hr class="side-divider" />
      <div class="side-sec-title">目录</div>
      <nav class="side-menu">
        <button class="side-item active" id="tabBtnTrade" onclick="navigateSection('trade')">
          <span><span class="nav-num">01</span>实时交易看盘</span>
        </button>
        <button class="side-item" id="tabBtnMacro" onclick="navigateSection('macro')">
          <span><span class="nav-num">02</span>宏观与日历</span>
          <span id="macroTabBadge" class="tab-badge" style="display:none;"></span>
        </button>
        <button class="side-item" id="navBtnTrades" onclick="navigateSection('trades')">
          <span><span class="nav-num">03</span>历史买卖明细</span>
        </button>
        <button class="side-item" id="navBtnPaper" onclick="navigateSection('paper')">
          <span><span class="nav-num">04</span>手工模拟观察本</span>
        </button>
      </nav>
    </div>

    <div class="side-footer">
      <div class="status-pill" id="statusPill" title="正在连接本地 Python 引擎...">
        <span style="display:inline-flex; align-items:center; gap:6px;">
          <span class="status-dot" id="statusDot"></span>
          <span id="statusText">连接中</span>
        </span>
        <span id="liveCountdown" style="font-family:ui-monospace,monospace; opacity:0.75;"></span>
      </div>
      <button id="drawerToggleBtn" onclick="toggleParamDrawer()" style="width:100%; padding:7px 10px;">⚙️ 策略调参实验室</button>
    </div>
  </aside>

  <!-- 右侧主内容区 -->
  <main class="main-content">
    <!-- 唯一精简顶栏：市场模式切换 + 周期/仓位档位 + 宏观速览 + 刷新 -->
    <div class="topbar">
      <div class="topbar-left">
        <div class="seg-control">
          <button class="seg-btn active" id="presetLondonBtn" onclick="switchMarketPreset('xau_usd')">🌍 国际伦敦金 ($/oz)</button>
          <button class="seg-btn" id="presetJicunjinBtn" onclick="switchMarketPreset('sge_cny')">🏦 银行积存金 (¥/克)</button>
        </div>
        <div class="btn-group" id="tfButtons">
          <button data-tf="15m">15m</button>
          <button data-tf="1h">1H</button>
          <button data-tf="4h" class="active">4H 主力</button>
          <button data-tf="1d">1D 日线</button>
        </div>
        <div class="alloc-group" id="jicunjinAllocGroup">
          <button class="alloc-pill active" data-alloc="100" onclick="setJicunjinAlloc(100)">满仓 100%</button>
          <button class="alloc-pill" data-alloc="65" onclick="setJicunjinAlloc(65)">平衡 65%</button>
          <button class="alloc-pill" data-alloc="45" onclick="setJicunjinAlloc(45)">防守 45%</button>
        </div>
      </div>
      <div class="topbar-right">
        <div id="macroChip" class="macro-chip" onclick="navigateSection('macro')" style="display:none;" title="点击查看完整宏观因子与美国财经日历">
          <span id="macroChipText">🌍 加载宏观中...</span>
        </div>
        <button id="liveRefreshBtn" class="primary" style="display:none;">↻ 刷新</button>
      </div>
    </div>

    <!-- 智能告警条：平时隐藏，仅断连 / 核弹禁开仓 / 沙盘改参 / 离线快照时浮出 -->
    <div id="alertBanner" class="alert-banner">
      <span id="alertBannerText"></span>
      <button id="alertBannerAction" style="display:none; padding:3px 10px; font-size:11px;"></button>
    </div>

    <div id="tabTrade">
      <!-- 核心诊断卡：左结论 + 右三锚点 -->
      <div class="diag-box" id="diagBox"></div>

      <!-- 1排4格核心KPI + 可展开详细统计 -->
      <div class="kpi-grid" id="kpiGrid"></div>
      <div class="kpi-detail-bar" id="kpiDetailBar"></div>

      <!-- 100% 全宽 K 线图 + 资金净值曲线 -->
      <div class="card">
        <div class="chart-toolbar">
          <div id="hoverInfo">移入 K 线查看逐根指标与信号原因（滚轮缩放）</div>
          <div style="display:flex; gap:10px; flex-wrap:wrap; align-items:center;">
            <div id="chartLegendItems" style="display:flex; gap:9px; flex-wrap:wrap;"></div>
            <span id="dataMeta" class="chart-meta-pill">加载中...</span>
            <button id="colorToggleBtn" class="ghost-btn">红涨绿跌</button>
          </div>
        </div>
        <div class="canvas-box">
          <canvas id="klineCanvas" height="420"></canvas>
        </div>
        <div class="canvas-box" style="margin-top:8px;">
          <canvas id="equityCanvas" height="120"></canvas>
        </div>
      </div>

      <!-- 底部全宽 Tab 切换区：策略历史明细 | 手工模拟观察本 -->
      <div class="card bottom-card" id="bottomPanelAnchor">
    <div class="subtab-header">
      <div class="subtab-btns">
        <button class="subtab-btn active" id="subTabTrades" onclick="switchBottomTab('trades')">📋 策略历史买卖明细 <span id="tradeCountBadge" style="opacity:0.8; font-weight:400;"></span></button>
        <button class="subtab-btn" id="subTabPaper" onclick="switchBottomTab('paper')">📒 手工模拟观察本 <span id="paperCountBadge" style="opacity:0.8; font-weight:400;"></span></button>
      </div>
      <button id="clearPaperBtn" class="ghost-btn" style="display:none;">清空本市场模拟单</button>
    </div>

    <div id="panelTrades">
      <div class="scroll-table">
        <table>
          <thead>
            <tr>
              <th>#</th><th>方向 / 信号类型</th><th>开仓时间 / 价格</th><th>平仓时间 / 价格</th><th>出场原因</th><th id="thPnl">盈亏($)</th><th>R倍数</th>
            </tr>
          </thead>
          <tbody id="tradesTbody"></tbody>
        </table>
      </div>
    </div>

    <div id="panelPaper" style="display:none;">
      <div style="display:flex; flex-wrap:wrap; gap:6px; margin-bottom:10px; align-items:center;">
        <input type="number" id="simPrice" step="0.01" placeholder="入场价(默认最新)" style="width:130px;" />
        <input type="number" id="simSl" step="0.01" placeholder="止损价 SL" style="width:115px;" />
        <input type="number" id="simOz" step="0.01" placeholder="盎司数(如0.5)" style="width:115px;" />
        <input type="text" id="simNote" placeholder="记录开仓理由(如4H突破买点)" style="flex:1; min-width:160px;" />
        <button class="up-btn" id="simBuyBtn">+ 模拟买入</button>
        <button class="down-btn" id="simShortBtn">+ 模拟做空</button>
      </div>
      <div id="paperSummary" style="font-size:12px; color:var(--muted); margin-bottom:8px;"></div>
      <div class="scroll-table" style="max-height:240px;">
        <table>
          <thead>
            <tr><th>方向</th><th>开仓价</th><th id="thPaperSl">止损</th><th id="thPaperQty">盎司</th><th>浮动/平仓盈亏</th><th>备注</th><th>操作</th></tr>
          </thead>
          <tbody id="paperTbody"></tbody>
        </table>
      </div>
    </div>
  </div>
</div><!-- /#tabTrade -->

<!-- 可收起右侧「策略参数实验室」抽屉（默认收起，不挤占主图） -->
<div class="param-drawer" id="paramDrawer">
  <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; padding-bottom:8px; border-bottom:1px solid var(--border);">
    <span style="font-size:14px; font-weight:700; color:var(--gold);">⚙️ 策略参数实验室</span>
    <div style="display:flex; gap:6px;">
      <button id="resetParamsBtn" class="ghost-btn">恢复默认</button>
      <button onclick="toggleParamDrawer(false)" class="ghost-btn" title="收起抽屉">✕</button>
    </div>
  </div>

  <div class="param-row">
    <label>买卖点逻辑模式</label>
    <select id="p_mode" style="width:100%">
      <option value="trend_breakout" selected>纯顺势波动率突破 (Donchian + ER，伦敦金主力)</option>
      <option value="jicunjin_1d">🏦 积存金 1D 牛熊长拿 (死叉清仓 · 年卖~0.6次)</option>
      <option value="combo">双擎共振 (顺势突破 + 均线回踩)</option>
      <option value="trend_pullback">纯趋势回踩企稳 (EMA回踩 + RSI洗盘)</option>
    </select>
  </div>

  <div class="param-row">
    <label>快线周期 EMA Fast <span id="v_emaFast">34</span></label>
    <input type="range" id="p_emaFast" min="10" max="60" step="2" value="34" />
  </div>

  <div class="param-row">
    <label>慢线周期 EMA Slow (牛熊分水岭) <span id="v_emaSlow">120</span></label>
    <input type="range" id="p_emaSlow" min="50" max="240" step="5" value="120" />
  </div>

  <div id="jicunjinParamsGroup" style="display:none; padding:8px 10px; margin:6px 0 10px; border-radius:8px; background:rgba(16,185,129,0.07); border:1px solid rgba(16,185,129,0.28);">
    <div style="font-size:11px; color:#34d399; font-weight:700; margin-bottom:6px;">🏦 积存金真实账本与定投参数</div>
    <div class="param-row">
      <label>最高持金仓位上限 (% 本金) <span id="v_alloc">100%</span></label>
      <input type="range" id="p_alloc" min="20" max="100" step="5" value="100" />
    </div>
    <div class="param-row">
      <label>0费回踩定投参考线 EMA <span id="v_dcaEma">20</span></label>
      <input type="range" id="p_dcaEma" min="10" max="50" step="2" value="20" />
    </div>
    <div class="param-row">
      <label>牛熊线防抖缓冲带 (%) <span id="v_buf">1.0%</span></label>
      <input type="range" id="p_buf" min="0.0" max="3.0" step="0.5" value="1.0" />
    </div>
    <div class="param-row">
      <label>买入费率 (%) <span id="v_buyFee">0.00%</span></label>
      <input type="range" id="p_buyFee" min="0.0" max="1.0" step="0.05" value="0.0" />
    </div>
    <div class="param-row" style="margin-bottom:0;">
      <label>卖出费率 (% · 银行赎回税) <span id="v_sellFee">0.50%</span></label>
      <input type="range" id="p_sellFee" min="0.0" max="1.5" step="0.05" value="0.5" />
    </div>
  </div>

  <div id="swingParamsGroup">
    <div class="param-row">
      <label>唐奇安突破周期 (前N根极值) <span id="v_dc">20</span></label>
      <input type="range" id="p_dc" min="8" max="55" step="1" value="20" />
    </div>
    <div class="param-row">
      <label>趋势效率过滤 ER (防横盘震荡) <span id="v_er">0.22</span></label>
      <input type="range" id="p_er" min="0.05" max="0.50" step="0.01" value="0.22" />
    </div>
    <div class="param-row">
      <label>初始硬止损 (× ATR) <span id="v_sl">3.0</span></label>
      <input type="range" id="p_sl" min="1.0" max="4.0" step="0.1" value="3.0" />
    </div>
    <div class="param-row">
      <label>推保本触发阈值 (× ATR) <span id="v_be">1.6</span></label>
      <input type="range" id="p_be" min="0.8" max="3.5" step="0.1" value="1.6" />
    </div>
    <div class="param-row">
      <label>吊灯移动止盈回撤 (× ATR) <span id="v_trail">2.0</span></label>
      <input type="range" id="p_trail" min="1.5" max="6.0" step="0.1" value="2.0" />
    </div>
    <div class="param-row">
      <label>固定止盈上限 (0=不封顶纯吊灯) <span id="v_tp">不封顶</span></label>
      <input type="range" id="p_tp" min="0.0" max="10.0" step="0.5" value="0.0" />
    </div>
    <div class="param-row">
      <label>单笔定额风险 (% 本金) <span id="v_risk">1.0%</span></label>
      <input type="range" id="p_risk" min="0.25" max="3.0" step="0.25" value="1.0" />
    </div>
    <div class="param-row" style="display:flex; gap:12px; align-items:center; margin-top:8px;">
      <label style="margin:0; cursor:pointer;"><input type="checkbox" id="p_session" /> 欧美活跃盘过滤(仅15m/1h)</label>
    </div>
    <div class="param-row" style="display:flex; gap:12px; align-items:center;">
      <label style="margin:0; cursor:pointer;"><input type="checkbox" id="p_mtf" /> 1D 日线大周期过滤</label>
    </div>
    <div class="param-row" style="display:flex; gap:14px; align-items:center;">
      <label style="margin:0; cursor:pointer;"><input type="checkbox" id="p_long" checked /> 允许做多</label>
      <label style="margin:0; cursor:pointer;"><input type="checkbox" id="p_short" /> 允许做空</label>
    </div>
  </div>
</div>

<!-- Tab 2: 宏观因子与财经日历独立舱 -->
<div id="tabMacro" style="display:none;">
  <div class="card" style="margin-bottom:14px;">
    <h2>
      <span>🛡️ 方案 A 实时新闻风控门控（防非农 / CPI / PCE / FOMC 插针扫损）</span>
      <div style="display:flex; gap:8px; align-items:center;">
        <button id="macroRefreshBtn" class="primary">立即刷新宏观与日历</button>
      </div>
    </h2>
    <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px;">
      <div>
        <div id="macroGateBanner" style="font-size:14px; font-weight:700; margin-bottom:4px;">正在读取核弹数据保护窗状态...</div>
        <div style="font-size:12px; color:var(--muted);">
          规则：仅对 <b>Tier-1 核弹级美元数据</b>（非农 NFP / CPI / Core PCE / FOMC 利率决议与鲍威尔发布会）生效 ——
          <b>空仓时</b>公布前 2 小时 ~ 公布后 1 小时自动暂停新开仓；<b>持仓时</b>绝不自动收紧止损防双向扫针，仅提前 1 小时发静音预警提醒人工复核浮盈。
          所有拉取过的事件自动永久归档至 SQLite <code>macro_events</code> 表。
        </div>
      </div>
      <label style="display:inline-flex; align-items:center; gap:8px; cursor:pointer; font-size:13px; padding:8px 12px; border-radius:8px; background:var(--panel-2); border:1px solid var(--border);">
        <input type="checkbox" id="newsGateToggle" checked />
        <span>开启方案 A 实时禁开新仓保护</span>
      </label>
    </div>
  </div>

  <div class="macro-cards" id="macroCardsGrid">
    <div class="macro-card"><div class="mc-title"><span>加载中...</span></div></div>
  </div>

  <div class="card">
    <h2>
      <span>📅 美国高影响财经日历（北京时间 · 自动归档历史 + 展望未来两周）</span>
      <div class="btn-group" id="calFilterBtns">
        <button class="active" data-cal="upcoming_all" onclick="setCalFilter('upcoming_all', this)">即将公布 (全部高影响)</button>
        <button data-cal="tier1_only" onclick="setCalFilter('tier1_only', this)">仅核弹级 (Tier-1)</button>
        <button data-cal="all_with_hist" onclick="setCalFilter('all_with_hist', this)">含近14天已归档历史</button>
      </div>
    </h2>
    <div class="scroll-table" style="max-height:420px;">
      <table>
        <thead>
          <tr>
            <th style="width:135px;">北京时间</th>
            <th style="width:120px;">状态 / 倒计时</th>
            <th style="width:88px;">冲击级别</th>
            <th>事件名称（美元 / 美联储）</th>
            <th style="width:90px;">公布值</th>
            <th style="width:90px;">预期值</th>
            <th style="width:90px;">前值</th>
            <th style="width:76px;">来源</th>
          </tr>
        </thead>
        <tbody id="macroCalTbody">
          <tr><td colspan="8" style="text-align:center; color:var(--muted);">正在加载财经日历...</td></tr>
        </tbody>
      </table>
    </div>
  </div>
</div>
  </main>
</div><!-- /.app-shell -->

<script>
let DATASETS = __DATASETS_JSON__;

let state = {
  market: 'xau_usd', // 'xau_usd' (国际伦敦金 $/oz) | 'sge_cny' (国内银行积存金 ¥/克)
  tf: '4h',
  cnColor: true, // true: 国内红涨绿跌 (对齐同花顺AUUSDO), false: 国际绿涨红跌
  viewCount: 180,
  viewEndOffset: 0, // 0 means rightmost latest bar
  hoverIdx: -1,
  highlightBarIdx: -1,
  result: null
};

function getCfg() {
  const isCny = state.market === 'sge_cny';
  const modeVal = document.getElementById('p_mode').value;
  const isJicun = isCny || modeVal === 'jicunjin_1d';
  return {
    market: state.market,
    mode: modeVal,
    ema_fast: parseInt(document.getElementById('p_emaFast').value, 10),
    ema_slow: parseInt(document.getElementById('p_emaSlow').value, 10),
    dca_ema_period: parseInt(document.getElementById('p_dcaEma').value, 10),
    jicunjin_buffer_pct: parseFloat(document.getElementById('p_buf').value),
    donchian_period: parseInt(document.getElementById('p_dc').value, 10),
    er_period: 14,
    er_min: parseFloat(document.getElementById('p_er').value),
    rsi_period: 14,
    atr_period: 14,
    sl_atr_mult: parseFloat(document.getElementById('p_sl').value),
    breakeven_trigger_atr: parseFloat(document.getElementById('p_be').value),
    trailing_atr_mult: parseFloat(document.getElementById('p_trail').value),
    tp_atr_mult: parseFloat(document.getElementById('p_tp').value),
    risk_per_trade_pct: parseFloat(document.getElementById('p_risk').value),
    max_position_alloc_pct: parseFloat(document.getElementById('p_alloc').value),
    buy_fee_pct: isJicun ? parseFloat(document.getElementById('p_buyFee').value) : 0.0,
    sell_fee_pct: isJicun ? parseFloat(document.getElementById('p_sellFee').value) : 0.0,
    session_filter: document.getElementById('p_session').checked,
    mtf_filter: document.getElementById('p_mtf').checked,
    allow_long: document.getElementById('p_long').checked,
    allow_short: isJicun ? false : document.getElementById('p_short').checked,
    initial_capital: 10000.0,
    max_leverage: isCny ? 1.0 : 5.0,
    spread_slippage_usd: isCny ? 0.0 : 0.45
  };
}

let uiState = {
  drawerOpen: false,
  bottomTab: 'trades',
  kpiDetailOpen: false,
  backendError: null,
  sandboxNotice: null,
  macroBlockNotice: null,
  offlineNotice: null
};

function updateAlertBanner() {
  const el = document.getElementById('alertBanner');
  const txt = document.getElementById('alertBannerText');
  const act = document.getElementById('alertBannerAction');
  if (!el) return;
  el.className = 'alert-banner';
  act.style.display = 'none';
  act.onclick = null;

  if (uiState.backendError) {
    el.classList.add('show', 'danger');
    txt.innerHTML = uiState.backendError;
    act.style.display = 'inline-block';
    act.textContent = '重试刷新';
    act.onclick = () => document.getElementById('liveRefreshBtn').click();
  } else if (uiState.macroBlockNotice) {
    el.classList.add('show', 'danger');
    txt.innerHTML = uiState.macroBlockNotice;
    act.style.display = 'inline-block';
    act.textContent = '查看日历 →';
    act.onclick = () => switchMainTab('macro');
  } else if (uiState.sandboxNotice) {
    el.classList.add('show', 'warn');
    txt.innerHTML = uiState.sandboxNotice;
    act.style.display = 'inline-block';
    act.textContent = '恢复实盘默认';
    act.onclick = () => document.getElementById('resetParamsBtn').click();
  } else if (uiState.offlineNotice) {
    el.classList.add('show', 'warn');
    txt.innerHTML = uiState.offlineNotice;
  }
}

window.toggleParamDrawer = function(forceVal) {
  uiState.drawerOpen = (typeof forceVal === 'boolean') ? forceVal : !uiState.drawerOpen;
  document.getElementById('paramDrawer').classList.toggle('open', uiState.drawerOpen);
  document.getElementById('drawerToggleBtn').classList.toggle('drawer-active', uiState.drawerOpen);
};

window.switchBottomTab = function(tab) {
  uiState.bottomTab = tab;
  const isTrades = tab === 'trades';
  document.getElementById('panelTrades').style.display = isTrades ? 'block' : 'none';
  document.getElementById('panelPaper').style.display = isTrades ? 'none' : 'block';
  document.getElementById('subTabTrades').classList.toggle('active', isTrades);
  document.getElementById('subTabPaper').classList.toggle('active', !isTrades);
  document.getElementById('clearPaperBtn').style.display = isTrades ? 'none' : 'inline-block';
};

window.toggleKpiDetail = function() {
  uiState.kpiDetailOpen = !uiState.kpiDetailOpen;
  const bar = document.getElementById('kpiDetailBar');
  if (bar) bar.classList.toggle('show', uiState.kpiDetailOpen);
  const lnk = document.getElementById('kpiDetailToggle');
  if (lnk) lnk.textContent = uiState.kpiDetailOpen ? '收起详情 ▴' : '详细统计 ▾';
};

function syncPresetUI() {
  const isCny = state.market === 'sge_cny';
  const modeVal = document.getElementById('p_mode').value;
  const isJicun = isCny || modeVal === 'jicunjin_1d';

  document.getElementById('presetLondonBtn').className = 'seg-btn' + (!isCny ? ' active' : '');
  document.getElementById('presetJicunjinBtn').className = 'seg-btn' + (isCny ? ' jicun-active' : '');
  // 按模式自动净化子栏：积存金隐藏 15m/1H/4H 按钮，只展示 3 档仓位胶囊；伦敦金隐藏仓位胶囊
  document.getElementById('tfButtons').style.display = isCny ? 'none' : 'flex';
  document.getElementById('jicunjinAllocGroup').classList.toggle('show', isCny);
  document.getElementById('jicunjinParamsGroup').style.display = isJicun ? 'block' : 'none';
  document.getElementById('swingParamsGroup').style.display = (modeVal === 'jicunjin_1d') ? 'none' : 'block';
  document.getElementById('diagBox').classList.toggle('jicun-theme', isCny);
  const subEl = document.getElementById('brandSub');
  if (subEl) subEl.textContent = isCny ? '银行积存金 · 上海金元/克' : '国际伦敦金 · 4H波段 V3';

  document.querySelectorAll('#tfButtons button[data-tf]').forEach(b => {
    b.classList.toggle('active', b.dataset.tf === state.tf);
  });

  const curAlloc = parseInt(document.getElementById('p_alloc').value, 10);
  document.querySelectorAll('#jicunjinAllocGroup .alloc-pill').forEach(p => {
    p.classList.toggle('active', parseInt(p.dataset.alloc, 10) === curAlloc);
  });

  // 手工模拟观察本按市场自动净化外盘残留（克数 vs 盎司、隐藏积存金做空按钮）
  const simOz = document.getElementById('simOz');
  const simSl = document.getElementById('simSl');
  const simNote = document.getElementById('simNote');
  const simShortBtn = document.getElementById('simShortBtn');
  const thPaperQty = document.getElementById('thPaperQty');
  const thPaperSl = document.getElementById('thPaperSl');
  if (simOz) simOz.placeholder = isCny ? '克数(如10)' : '盎司数(如0.5)';
  if (simSl) simSl.placeholder = isCny ? '防守参考价(可选)' : '止损价 SL';
  if (simNote) simNote.placeholder = isCny ? '记录买入理由(如回踩EMA20定投)' : '记录开仓理由(如4H突破买点)';
  if (simShortBtn) simShortBtn.style.display = isCny ? 'none' : 'inline-block';
  if (thPaperQty) thPaperQty.textContent = isCny ? '克数' : '盎司';
  if (thPaperSl) thPaperSl.textContent = isCny ? '防守参考' : '止损';

  const legend = document.getElementById('chartLegendItems');
  if (legend) {
    if (modeVal === 'jicunjin_1d') {
      legend.innerHTML = `
        <span style="color:#2dd4bf;">┄ 定投线</span>
        <span style="color:#60a5fa;">━ 快线</span>
        <span style="color:#c084fc;">━ 牛熊防守线</span>
        <span style="color:#10b981;">▲ 建仓</span>
        <span style="color:#fbbf24;">○ 清仓</span>
        <span style="color:#34d399;">● 0费定投</span>
      `;
    } else {
      legend.innerHTML = `
        <span style="color:#60a5fa;">━ EMA快</span>
        <span style="color:#c084fc;">━ EMA慢</span>
        <span style="color:#f59e0b;">┄ 止损线</span>
        <span style="color:#10b981;">▲ 买点</span>
        <span style="color:#ef4444;">▼ 卖点</span>
      `;
    }
  }
}

window.switchMarketPreset = async function(market) {
  state.market = market;
  state.viewEndOffset = 0;
  state.highlightBarIdx = -1;
  if (market === 'sge_cny') {
    state.tf = '1d';
    state.viewCount = 360;
    document.getElementById('p_mode').value = 'jicunjin_1d';
    document.getElementById('p_emaFast').value = 50;
    document.getElementById('p_emaSlow').value = 150;
    document.getElementById('p_dcaEma').value = 20;
    document.getElementById('p_buf').value = 1.0;
    document.getElementById('p_buyFee').value = 0.0;
    document.getElementById('p_sellFee').value = 0.5;
    document.getElementById('p_session').checked = false;
    document.getElementById('p_mtf').checked = false;
    document.getElementById('p_long').checked = true;
    document.getElementById('p_short').checked = false;
  } else {
    state.viewCount = 180;
    const synced = await syncDefaultsFromServer();
    if (!synced) {
      applyMonitorConfigToUI('4h', {
        mode: 'trend_breakout', ema_fast: 34, ema_slow: 120, donchian_period: 20, er_min: 0.22,
        sl_atr_mult: 3.0, breakeven_trigger_atr: 1.6, trailing_atr_mult: 2.0, tp_atr_mult: 0.0,
        risk_per_trade_pct: 1.0, session_filter: false, mtf_filter: false, allow_long: true, allow_short: false
      });
    }
    document.getElementById('p_alloc').value = 100;
    document.getElementById('p_buyFee').value = 0.0;
    document.getElementById('p_sellFee').value = 0.0;
  }
  syncPresetUI();
  recompute();
};

window.setJicunjinAlloc = function(pct) {
  document.getElementById('p_alloc').value = pct;
  syncPresetUI();
  recompute();
};

function calcEMA(vals, period) {
  const out = new Array(vals.length).fill(null);
  if (vals.length < period) return out;
  const k = 2 / (period + 1);
  let sum = 0;
  for (let i = 0; i < period; i++) sum += vals[i];
  let prev = sum / period;
  out[period - 1] = prev;
  for (let i = period; i < vals.length; i++) {
    prev = vals[i] * k + prev * (1 - k);
    out[i] = prev;
  }
  return out;
}

function calcATR(bars, period) {
  const n = bars.length;
  const out = new Array(n).fill(null);
  if (n < period + 1) return out;
  const trs = [bars[0].high - bars[0].low];
  for (let i = 1; i < n; i++) {
    const h = bars[i].high, l = bars[i].low, pc = bars[i - 1].close;
    trs.push(Math.max(h - l, Math.abs(h - pc), Math.abs(l - pc)));
  }
  let sum = 0;
  for (let i = 1; i <= period; i++) sum += trs[i];
  let prev = sum / period;
  out[period] = prev;
  for (let i = period + 1; i < n; i++) {
    prev = (prev * (period - 1) + trs[i]) / period;
    out[i] = prev;
  }
  return out;
}

function calcRSI(closes, period) {
  const n = closes.length;
  const out = new Array(n).fill(null);
  if (n < period + 1) return out;
  let g = 0, l = 0;
  for (let i = 1; i <= period; i++) {
    const d = closes[i] - closes[i - 1];
    if (d > 0) g += d; else l -= d;
  }
  let ag = g / period, al = l / period;
  out[period] = al === 0 ? 100 : 100 - 100 / (1 + ag / al);
  for (let i = period + 1; i < n; i++) {
    const d = closes[i] - closes[i - 1];
    ag = (ag * (period - 1) + Math.max(d, 0)) / period;
    al = (al * (period - 1) + Math.max(-d, 0)) / period;
    out[i] = al === 0 ? 100 : 100 - 100 / (1 + ag / al);
  }
  return out;
}

function calcER(closes, period) {
  const n = closes.length;
  const out = new Array(n).fill(null);
  for (let i = period; i < n; i++) {
    const net = Math.abs(closes[i] - closes[i - period]);
    let vol = 0;
    for (let j = i - period + 1; j <= i; j++) vol += Math.abs(closes[j] - closes[j - 1]);
    out[i] = vol > 1e-9 ? net / vol : 0;
  }
  return out;
}

function inSession(bar, sessionFilter, tf) {
  if (!sessionFilter || tf === '4h' || tf === '1d') return true;
  // 使用真实 open_dt (开盘时间) 判断，消除国内收盘时间偏移 1 小时问题
  const refDt = bar.open_dt || bar.datetime;
  const hr = parseInt(refDt.slice(11, 13), 10);
  return hr >= 14 || hr < 2;
}

function runStrategyJS(rawBars, cfg, tf) {
  const closes = rawBars.map(b => b.close);
  const efArr = calcEMA(closes, cfg.ema_fast);
  const esArr = calcEMA(closes, cfg.ema_slow);
  const edcaArr = calcEMA(closes, cfg.dca_ema_period || 20);
  const atrArr = calcATR(rawBars, cfg.atr_period);
  const rsiArr = calcRSI(closes, cfg.rsi_period);
  const erArr = calcER(closes, cfg.er_period);

  const dcUp = new Array(rawBars.length).fill(null);
  const dcDn = new Array(rawBars.length).fill(null);
  for (let i = cfg.donchian_period; i < rawBars.length; i++) {
    let hi = -Infinity, lo = Infinity;
    for (let j = i - cfg.donchian_period; j < i; j++) {
      if (rawBars[j].high > hi) hi = rawBars[j].high;
      if (rawBars[j].low < lo) lo = rawBars[j].low;
    }
    dcUp[i] = hi; dcDn[i] = lo;
  }

  const isJicun = cfg.mode === 'jicunjin_1d';
  const usePctFees = isJicun || (cfg.buy_fee_pct > 0) || (cfg.sell_fee_pct > 0);
  let equity = cfg.initial_capital;
  let peak = equity, maxDdPct = 0, totalFees = 0;
  let peakUwEq = equity, peakUwTs = rawBars.length ? (rawBars[0].close_ts || rawBars[0].timestamp || 0) : 0, maxUwDays = 0;
  let pos = null, lastDcaIdx = -999, dcaHints = 0;
  const trades = [];
  const bars = [];
  const halfCost = usePctFees ? 0 : (cfg.spread_slippage_usd / 2);
  const buf = Math.max(0, cfg.jicunjin_buffer_pct || 0) / 100;
  const warmIdx = Math.max(cfg.ema_slow, cfg.donchian_period, cfg.atr_period);

  for (let i = 0; i < rawBars.length; i++) {
    const b = Object.assign({}, rawBars[i]);
    const ef = efArr[i], es = esArr[i], edca = edcaArr[i], at = atrArr[i], rs = rsiArr[i], er = erArr[i], du = dcUp[i], dl = dcDn[i];
    b.ema_fast = ef; b.ema_slow = es; b.ema_dca = edca; b.atr = at; b.rsi = rs; b.er = er; b.dc_upper = du; b.dc_lower = dl;
    b.dcaHint = false;

    let regime = 'neutral';
    if (ef !== null && es !== null && at && at > 0 && i >= 3 && esArr[i - 3] !== null) {
      const slopeNorm = (es - esArr[i - 3]) / at;
      if (b.close > es && ef > es && slopeNorm >= 0) regime = 'bull';
      else if (b.close < es && ef < es && slopeNorm <= 0) regime = 'bear';
    }
    b.regime = regime;

    let sig = 0, tag = '', reason = '';
    const ready = ef !== null && es !== null && at !== null && rs !== null && er !== null && du !== null && i >= 2;
    if (ready && at > 0) {
      const pb = rawBars[i - 1];
      if (isJicun) {
        if (regime === 'bull' && b.close > es * (1 + buf) && ef > es) {
          sig = 1; tag = '日线牛市建仓';
          reason = `日线站稳EMA${cfg.ema_slow}(${es.toFixed(2)})+${(buf*100).toFixed(1)}%缓冲且多头斜率共振`;
          if (((edca && b.low <= edca * 1.003) || b.low <= ef * 1.005) && (i - lastDcaIdx >= 5)) {
            b.dcaHint = true; lastDcaIdx = i; dcaHints += 1;
          }
        } else if (b.close < es * (1 - buf) && ef < es) {
          sig = -1; tag = '日线熊市清仓';
          reason = `日线跌破EMA${cfg.ema_slow}(${es.toFixed(2)})-${(buf*100).toFixed(1)}%缓冲且死叉避险`;
        }
      } else if (inSession(b, cfg.session_filter, tf)) {
        if (cfg.mode === 'trend_breakout' || cfg.mode === 'combo') {
          if (cfg.allow_long && regime === 'bull' && b.close > du && pb.close <= (dcUp[i - 1] || du) && er >= cfg.er_min) {
            sig = 1; tag = '顺势突破做多';
            reason = `多头趋势 + 收盘突破${cfg.donchian_period}周期高点($${du.toFixed(2)}) + ER=${er.toFixed(2)}`;
          } else if (cfg.allow_short && regime === 'bear' && b.close < dl && pb.close >= (dcDn[i - 1] || dl) && er >= cfg.er_min) {
            sig = -1; tag = '顺势破位做空';
            reason = `空头趋势 + 收盘跌破${cfg.donchian_period}周期低点($${dl.toFixed(2)}) + ER=${er.toFixed(2)}`;
          }
        }
        if (sig === 0 && (cfg.mode === 'trend_pullback' || cfg.mode === 'combo')) {
          const touchLong = Math.min(b.low, pb.low) <= ef + 0.50 * at && b.low >= es;
          const bullReb = b.close > b.open && b.close > ef && b.close > pb.high;
          if (cfg.allow_long && regime === 'bull' && touchLong && bullReb && rs >= 35 && rs <= 52) {
            sig = 1; tag = '回踩企稳做多';
            reason = `多头回踩EMA${cfg.ema_fast}($${ef.toFixed(2)})企稳 + RSI(${rs.toFixed(1)})健康 + 阳线反包前高`;
          }
          const touchShort = Math.max(b.high, pb.high) >= ef - 0.50 * at && b.high <= es;
          const bearRej = b.close < b.open && b.close < ef && b.close < pb.low;
          if (sig === 0 && cfg.allow_short && regime === 'bear' && touchShort && bearRej && rs >= 48 && rs <= 65) {
            sig = -1; tag = '反抽受阻做空';
            reason = `空头反抽EMA${cfg.ema_fast}($${ef.toFixed(2)})受阻 + RSI(${rs.toFixed(1)})衰竭 + 阴线破前低`;
          }
        }
      }
    }

    if (pos !== null) {
      let exitP = null, exitR = '';
      if (isJicun) {
        if (es) pos.sl = +es.toFixed(2);
        if (sig === -1) { exitP = b.close; exitR = '日线熊市死叉清仓'; }
      } else if (pos.dir === 1) {
        if (b.open <= pos.sl) {
          exitP = b.open - halfCost;
          exitR = '跳空' + (pos.be && pos.sl > pos.entry ? (pos.sl > pos.bePrice + 0.5 ? '移动止盈' : '保本止损') : '初始止损');
        } else if (b.low <= pos.sl) {
          exitP = pos.sl - halfCost;
          exitR = pos.be && pos.sl > pos.entry ? (pos.sl > pos.bePrice + 0.5 ? '移动止盈' : '保本止损') : '初始止损';
        } else if (pos.tp && b.high >= pos.tp) {
          exitP = Math.max(b.open, pos.tp) - halfCost; exitR = '目标止盈';
        } else if (sig === -1) {
          exitP = b.close - halfCost; exitR = '反向信号平仓';
        } else {
          pos.hi = Math.max(pos.hi, b.high);
          const fav = pos.hi - pos.entry;
          const curAtr = at || pos.atr;
          if (!pos.be && fav >= cfg.breakeven_trigger_atr * pos.atr) {
            const beLvl = +(pos.entry + cfg.spread_slippage_usd + 0.1 * pos.atr).toFixed(2);
            if (beLvl > pos.sl) { pos.sl = beLvl; pos.bePrice = beLvl; pos.be = true; }
          }
          if (pos.be || fav >= cfg.breakeven_trigger_atr * pos.atr) {
            const tr = +(pos.hi - cfg.trailing_atr_mult * curAtr).toFixed(2);
            if (tr > pos.sl) pos.sl = tr;
          }
        }
      } else {
        if (b.open >= pos.sl) {
          exitP = b.open + halfCost;
          exitR = '跳空' + (pos.be && pos.sl < pos.entry ? (pos.sl < pos.bePrice - 0.5 ? '移动止盈' : '保本止损') : '初始止损');
        } else if (b.high >= pos.sl) {
          exitP = pos.sl + halfCost;
          exitR = pos.be && pos.sl < pos.entry ? (pos.sl < pos.bePrice - 0.5 ? '移动止盈' : '保本止损') : '初始止损';
        } else if (pos.tp && b.low <= pos.tp) {
          exitP = Math.min(b.open, pos.tp) + halfCost; exitR = '目标止盈';
        } else if (sig === 1) {
          exitP = b.close + halfCost; exitR = '反向信号平仓';
        } else {
          pos.lo = Math.min(pos.lo, b.low);
          const fav = pos.entry - pos.lo;
          const curAtr = at || pos.atr;
          if (!pos.be && fav >= cfg.breakeven_trigger_atr * pos.atr) {
            const beLvl = +(pos.entry - cfg.spread_slippage_usd - 0.1 * pos.atr).toFixed(2);
            if (beLvl < pos.sl) { pos.sl = beLvl; pos.bePrice = beLvl; pos.be = true; }
          }
          if (pos.be || fav >= cfg.breakeven_trigger_atr * pos.atr) {
            const tr = +(pos.lo + cfg.trailing_atr_mult * curAtr).toFixed(2);
            if (tr < pos.sl) pos.sl = tr;
          }
        }
      }

      if (exitP !== null) {
        const gross = (exitP - pos.entry) * pos.dir * pos.oz;
        const sellFee = usePctFees ? (exitP * pos.oz * ((cfg.sell_fee_pct || 0) / 100)) : 0;
        const feeTotal = (pos.buyFee || 0) + sellFee;
        totalFees += sellFee;
        const pnl = gross - sellFee - (pos.buyFee || 0);
        const rMult = pos.riskUsd > 0 ? (pnl / pos.riskUsd) : 0;
        equity += gross - sellFee;
        trades.push({
          id: trades.length + 1,
          side: pos.dir === 1 ? 'LONG' : 'SHORT',
          tag: pos.tag,
          reason: pos.reason,
          entryTime: pos.entryTime,
          entryIdx: pos.entryIdx,
          entryPrice: +pos.entry.toFixed(2),
          exitTime: b.datetime,
          exitIdx: i,
          exitPrice: +exitP.toFixed(2),
          exitReason: exitR,
          fee: +feeTotal.toFixed(2),
          pnl: +pnl.toFixed(2),
          rMult: +rMult.toFixed(2)
        });
        b.exitMarker = { price: +exitP.toFixed(2), reason: exitR, pnl: +pnl.toFixed(2), side: pos.dir === 1 ? 'LONG' : 'SHORT' };
        pos = null;
      }
    }

    if (pos === null && sig !== 0 && at && at > 0) {
      if (isJicun && sig === 1) {
        const entry = b.close;
        const allocFrac = Math.min(1, Math.max(0.05, (cfg.max_position_alloc_pct || 100) / 100));
        const investAmt = equity * allocFrac;
        const buyFee = investAmt * ((cfg.buy_fee_pct || 0) / 100);
        totalFees += buyFee; equity -= buyFee;
        const oz = (investAmt - buyFee) / entry;
        const riskUsd = Math.max(1, equity * 0.05);
        pos = {
          dir: 1, tag, reason, entryTime: b.datetime, entryIdx: i,
          entry, atr: at, sl: +(es || entry).toFixed(2), bePrice: +entry.toFixed(2), tp: null,
          oz, riskUsd, buyFee, be: false, hi: entry, lo: entry
        };
        b.entryMarker = { dir: 1, price: +entry.toFixed(2), sl: pos.sl, tag, reason };
      } else if (!isJicun) {
        const entry = b.close + (sig === 1 ? halfCost : -halfCost);
        const slDist = cfg.sl_atr_mult * at;
        const sl = sig === 1 ? entry - slDist : entry + slDist;
        const tp = cfg.tp_atr_mult > 0 ? (sig === 1 ? entry + cfg.tp_atr_mult * at : entry - cfg.tp_atr_mult * at) : null;
        const riskUsd = equity * (cfg.risk_per_trade_pct / 100);
        const oz = Math.min(riskUsd / (slDist + cfg.spread_slippage_usd), (equity * cfg.max_leverage) / entry);
        pos = {
          dir: sig, tag, reason, entryTime: b.datetime, entryIdx: i,
          entry, atr: at, sl: +sl.toFixed(2), bePrice: +entry.toFixed(2), tp: tp ? +tp.toFixed(2) : null,
          oz, riskUsd, buyFee: 0, be: false, hi: entry, lo: entry
        };
        b.entryMarker = { dir: sig, price: +entry.toFixed(2), sl: +sl.toFixed(2), tag, reason };
      }
    }

    b.activeSl = pos ? pos.sl : null;
    const floatPnl = pos ? (b.close - pos.entry) * pos.dir * pos.oz : 0;
    b.equity = +(equity + floatPnl).toFixed(2);
    if (b.equity > peak) peak = b.equity;
    const dd = peak > 0 ? ((peak - b.equity) / peak) * 100 : 0;
    if (dd > maxDdPct) maxDdPct = dd;
    const curTs = b.close_ts || b.timestamp || 0;
    if (i <= warmIdx || b.equity >= peakUwEq) {
      peakUwEq = Math.max(peakUwEq, b.equity);
      peakUwTs = curTs;
    } else if (curTs > peakUwTs) {
      maxUwDays = Math.max(maxUwDays, Math.floor((curTs - peakUwTs) / 86400));
    }
    bars.push(b);
  }

  const wins = trades.filter(t => t.pnl > 0);
  const losses = trades.filter(t => t.pnl <= 0);
  const trueWins = trades.filter(t => t.rMult >= 0.15);
  const trueLosses = trades.filter(t => t.rMult <= -0.15);
  const decCnt = trueWins.length + trueLosses.length;
  const avgR = trades.length ? +(trades.reduce((a, b) => a + b.rMult, 0) / trades.length).toFixed(2) : 0;
  const gp = wins.reduce((a, b) => a + b.pnl, 0);
  const gl = Math.abs(losses.reduce((a, b) => a + b.pnl, 0));
  const finalEq = bars.length ? bars[bars.length - 1].equity : cfg.initial_capital;
  const bhStartIdx = Math.min(cfg.ema_slow, Math.max(0, bars.length - 1));
  const bhPct = bars.length > bhStartIdx + 1 ? +(((bars[bars.length - 1].close - bars[bhStartIdx].close) / bars[bhStartIdx].close) * 100).toFixed(2) : 0;

  return {
    bars, trades, openPos: pos,
    summary: {
      finalEq,
      netProfit: +(finalEq - cfg.initial_capital).toFixed(2),
      retPct: +(((finalEq - cfg.initial_capital) / cfg.initial_capital) * 100).toFixed(2),
      bhPct,
      total: trades.length,
      winRate: decCnt ? +((trueWins.length / decCnt) * 100).toFixed(1) : 0,
      avgR,
      payoff: (wins.length && losses.length) ? +((gp / wins.length) / (gl / losses.length)).toFixed(2) : 0,
      pf: gl > 0 ? +(gp / gl).toFixed(2) : (gp > 0 ? 99 : 0),
      maxDdPct: +maxDdPct.toFixed(2),
      totalFees: +totalFees.toFixed(2),
      maxUwDays,
      dcaHints
    }
  };
}

const IS_HTTP_LIVE = (window.location.protocol === 'http:' || window.location.protocol === 'https:');
let recomputeSeq = 0;

function applyComputedResult(res, cfg, sourceHint) {
  state.result = res;
  const bars = res.bars || [];
  const cur = res.currency || (state.market === 'sge_cny' ? '¥' : '$');
  const unit = res.unit || (state.market === 'sge_cny' ? '克' : '盎司');
  const thPnl = document.getElementById('thPnl');
  if (thPnl) thPnl.textContent = `盈亏(${cur})`;
  if (bars.length) {
    const last = bars[bars.length - 1];
    const nowSec = Math.floor(Date.now() / 1000);
    const formingTag = (last.close_ts && last.close_ts > nowSec) ? ' · 未收盘' : '';
    const mtfTag = (cfg.mtf_filter && state.market !== 'sge_cny' && state.tf !== '1d') ? ' · +1D过滤' : '';
    const srcLabel = last.source || sourceHint;
    const metaEl = document.getElementById('dataMeta');
    metaEl.textContent = `${srcLabel} ${state.tf.toUpperCase()} · ${bars.length}根${mtfTag}${formingTag}`;
    metaEl.title = `时间跨度: ${bars[0].datetime} ~ ${last.datetime} | 最新价: ${cur}${last.close.toFixed(2)}/${unit} | 引擎: ${res.engine === 'python_unified' ? 'Python统一后端(100%同源)' : '离线JS近似预览'}`;
  }
  renderDiagnosis(cfg);
  renderKPIs();
  renderTradesTable();
  renderPaperBook();
  drawCharts();
}

async function recompute() {
  syncPresetUI();
  const cfg = getCfg();
  document.getElementById('v_emaFast').textContent = cfg.ema_fast;
  document.getElementById('v_emaSlow').textContent = cfg.ema_slow;
  document.getElementById('v_alloc').textContent = cfg.max_position_alloc_pct.toFixed(0) + '%';
  document.getElementById('v_dcaEma').textContent = cfg.dca_ema_period;
  document.getElementById('v_buf').textContent = cfg.jicunjin_buffer_pct.toFixed(1) + '%';
  document.getElementById('v_buyFee').textContent = parseFloat(document.getElementById('p_buyFee').value).toFixed(2) + '%';
  document.getElementById('v_sellFee').textContent = parseFloat(document.getElementById('p_sellFee').value).toFixed(2) + '%';
  document.getElementById('v_dc').textContent = cfg.donchian_period;
  document.getElementById('v_er').textContent = cfg.er_min.toFixed(2);
  document.getElementById('v_sl').textContent = cfg.sl_atr_mult.toFixed(1);
  document.getElementById('v_be').textContent = cfg.breakeven_trigger_atr.toFixed(1);
  document.getElementById('v_trail').textContent = cfg.trailing_atr_mult.toFixed(1);
  document.getElementById('v_tp').textContent = cfg.tp_atr_mult > 0 ? cfg.tp_atr_mult.toFixed(1) : '不封顶';
  document.getElementById('v_risk').textContent = cfg.risk_per_trade_pct.toFixed(2) + '%';

  if (IS_HTTP_LIVE) {
    const seq = ++recomputeSeq;
    try {
      const resp = await fetch('/api/backtest', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(Object.assign({ tf: state.tf }, cfg))
      });
      const data = await resp.json();
      if (seq !== recomputeSeq) return; // 丢弃过时并发响应
      if (data && data.bars) {
        applyComputedResult(data, cfg, 'SQLite');
        uiState.backendError = null;
        const dotEl = document.getElementById('statusDot');
        const txtEl = document.getElementById('statusText');
        const pillEl = document.getElementById('statusPill');
        const alertTxt = data.last_alert ? `最近弹窗: ${data.last_alert}` : '暂无新触发提醒';
        const hhmm = (data.updated_at || '').slice(0, 5);
        if (state.market === 'sge_cny') {
          dotEl.className = 'status-dot';
          txtEl.textContent = `实时 · ${hhmm}`;
          pillEl.title = `银行积存金模式 (上海金 Au99.99 · Python统一后端 · 后台同步4H静音盯盘) | 更新于 ${data.updated_at} | ${alertTxt}`;
          uiState.sandboxNotice = null;
        } else if (data.matches_live_monitor) {
          dotEl.className = 'status-dot';
          txtEl.textContent = `实盘同参 · ${hhmm}`;
          pillEl.title = `看板=回测=后台4H静音盯盘100%同参 (已屏蔽未收盘假买点) | 更新于 ${data.updated_at} | ${alertTxt}`;
          uiState.sandboxNotice = null;
        } else {
          dotEl.className = 'status-dot warn';
          txtEl.textContent = `沙盘试算 · ${hhmm}`;
          const monTf = (data.monitor_config && data.monitor_config.tf) ? data.monitor_config.tf.toUpperCase() : '4H';
          pillEl.title = `沙盘试算模式：当前页面参数与后台固定 ${monTf} 盯盘策略不同 | 更新于 ${data.updated_at}`;
          uiState.sandboxNotice = `🧪 <b>沙盘试算模式</b>：当前页面为自定义参数/周期推演，后台仍按固定 ${monTf} 策略静音盯盘`;
        }
        updateAlertBanner();
        return;
      }
    } catch (e) {
      // HTTP 服务模式下绝不静默降级到近似 JS 引擎，直接红色告警避免误导实盘判断
      document.getElementById('statusDot').className = 'status-dot danger';
      document.getElementById('statusText').textContent = '后端断连';
      uiState.backendError = `🔴 <b>后端 Python 引擎断连 (${e.message})</b> — 已暂停渲染以防离线近似误差，请确认 live_server.py 运行中`;
      updateAlertBanner();
      return;
    }
    return;
  }

  const rawBars = (state.market === 'sge_cny' ? DATASETS['sge_1d'] : DATASETS[state.tf]) || [];
  const res = runStrategyJS(rawBars, cfg, state.tf);
  res.engine = 'js_offline';
  res.currency = state.market === 'sge_cny' ? '¥' : '$';
  res.unit = state.market === 'sge_cny' ? '克' : '盎司';
  applyComputedResult(res, cfg, '离线快照');
}

function renderDiagnosis(cfg) {
  const { bars, openPos } = state.result;
  if (!bars.length) return;
  const cur = state.result.currency || (state.market === 'sge_cny' ? '¥' : '$');
  const unit = state.result.unit || (state.market === 'sge_cny' ? '克' : '盎司');
  const nowSec = Math.floor(Date.now() / 1000);
  const liveBar = bars[bars.length - 1];
  const isForming = !!(liveBar.close_ts && liveBar.close_ts > nowSec);
  // 严格用「最新已收盘K线」判定牛熊/定投/触发线，仅最新价用实时盘中价，彻底消除收盘前闪烁
  let ref = liveBar;
  if (isForming && bars.length >= 2) {
    for (let k = bars.length - 1; k >= 0; k--) {
      if (!bars[k].close_ts || bars[k].close_ts <= nowSec) { ref = bars[k]; break; }
    }
  }
  const at = ref.atr || 15;
  const liveTag = isForming ? ' 盘中' : '';

  // 🏦 银行积存金 1D：左结论 + 右三锚点（极简清晰，无重复长文）
  if (cfg.mode === 'jicunjin_1d') {
    const emaSlow = ref.ema_slow || 0;
    const emaFast = ref.ema_fast || 0;
    const emaDca = ref.ema_dca || 0;
    const bufPct = cfg.jicunjin_buffer_pct || 0;
    const buyTrig = +(emaSlow * (1 + bufPct / 100)).toFixed(2);
    const sellTrig = +(emaSlow * (1 - bufPct / 100)).toFixed(2);
    const cushion = emaSlow > 0 ? +(liveBar.close - emaSlow).toFixed(2) : 0;
    const cushionPct = emaSlow > 0 ? +((cushion / emaSlow) * 100).toFixed(2) : 0;
    const cushCol = cushion >= 0 ? '#34d399' : '#f87171';
    const isBull = (ref.regime === 'bull') && !!openPos;

    let badgeHtml = '', actionHtml = '';
    if (openPos) {
      const uPct = openPos.entry > 0 ? +(((liveBar.close - openPos.entry) / openPos.entry) * 100).toFixed(1) : 0;
      badgeHtml = `<span style="color:#34d399;">🟢 牛市持金中</span> <span style="font-size:13px; color:${uPct>=0?'#34d399':'#f87171'}; font-weight:700;">浮盈 ${uPct >= 0 ? '+' : ''}${uPct}%</span>`;
      actionHtml = `建仓均价 <b>${cur}${openPos.entry.toFixed(2)}/${unit}</b> · 正常回调死拿不交税，收盘跌破 <b>${cur}${sellTrig.toFixed(2)}</b> 且死叉再清仓`;
    } else {
      badgeHtml = `<span style="color:#fbbf24;">🛡️ 空仓观望避险</span>`;
      actionHtml = `等日线收盘站上 <b>${cur}${buyTrig.toFixed(2)}/${unit}</b>（防守线+${bufPct.toFixed(1)}%）且快慢线金叉再建仓`;
    }

    const dcaNum = !isBull
      ? `<span style="color:#94a3b8; font-size:15px;">⏸️ 暂停中</span>`
      : (ref.dcaHint ? `<span style="color:#34d399; font-size:15px;">💚 今日触发</span>` : `<span style="color:#2dd4bf;">${cur}${emaDca.toFixed(2)}</span>`);
    const dcaSub = !isBull
      ? `熊市不做左侧抄底 · 快线 ${cur}${emaFast.toFixed(2)}`
      : (ref.dcaHint ? `已收盘确认回踩 EMA${cfg.dca_ema_period}` : `回踩 EMA${cfg.dca_ema_period} 可 0 费分批补仓`);

    document.getElementById('diagBox').innerHTML = `
      <div class="diag-left">
        <div class="diag-badge">${badgeHtml}</div>
        <div class="diag-action">${actionHtml}</div>
      </div>
      <div class="anchor-grid">
        <div class="p-pill">
          <div class="p-lbl">当前国内金价 (${liveBar.datetime.slice(5,10)}${liveTag})</div>
          <div class="p-num">${cur}${liveBar.close.toFixed(2)}<span style="font-size:11px;font-weight:500;color:var(--muted);">/${unit}</span></div>
          <div class="p-sub">日线ATR ${cur}${at.toFixed(1)} · RSI ${(ref.rsi||0).toFixed(0)}</div>
        </div>
        <div class="p-pill">
          <div class="p-lbl">牛熊防守线 EMA${cfg.ema_slow}</div>
          <div class="p-num" style="color:${cushCol};">${cur}${emaSlow.toFixed(2)}</div>
          <div class="p-sub" style="color:${cushCol};">安全垫 ${cushion>=0?'+':''}${cushion}元 (${cushionPct>=0?'+':''}${cushionPct}%)</div>
        </div>
        <div class="p-pill">
          <div class="p-lbl">0费回踩定投 (仅牛市)</div>
          <div class="p-num">${dcaNum}</div>
          <div class="p-sub">${dcaSub}</div>
        </div>
      </div>
    `;
    return;
  }

  // 🌍 国际伦敦金模式：同样左结论 + 右三锚点
  const last = liveBar;
  const slDist = +(cfg.sl_atr_mult * at).toFixed(2);
  const riskUsd = +(ref.equity * (cfg.risk_per_trade_pct / 100)).toFixed(0);
  const oz = Math.min(riskUsd / (slDist + 0.45), (ref.equity * cfg.max_leverage) / last.close).toFixed(2);
  const regLabel = ref.regime === 'bull' ? '多头趋势' : (ref.regime === 'bear' ? '空头趋势' : '震荡观望');
  const regCol = ref.regime === 'bull' ? '#34d399' : (ref.regime === 'bear' ? '#f87171' : '#94a3b8');

  let badgeHtml = '', actionHtml = '', a2Lbl = '', a2Num = '', a2Sub = '';
  if (openPos) {
    const uPnl = +((last.close - openPos.entry) * openPos.dir * openPos.oz).toFixed(2);
    const isLong = openPos.dir === 1;
    badgeHtml = `<span style="color:${isLong?'#34d399':'#f87171'};">${isLong ? '🟢 做多持仓中' : '🔴 做空持仓中'}</span> <span style="font-size:13px; color:${uPnl>=0?'#34d399':'#f87171'}; font-weight:700;">${uPnl>=0?'+':''}${cur}${uPnl}</span>`;
    actionHtml = `开仓价 <b>${cur}${openPos.entry.toFixed(2)}</b> (${openPos.entryTime.slice(5)}) · 未破动态防守线前让利润奔跑`;
    a2Lbl = isLong ? '动态防守止损 (跌破平仓)' : '动态防守止损 (突破平仓)';
    a2Num = `<span style="color:#fbbf24;">${cur}${openPos.sl.toFixed(2)}</span>`;
    a2Sub = openPos.tp ? `目标止盈 ${cur}${openPos.tp.toFixed(2)}` : '纯吊灯移动止盈 · 不封顶';
  } else {
    badgeHtml = `<span style="color:#fbbf24;">⏳ 空仓等待信号</span>`;
    if (ref.regime === 'bull') {
      actionHtml = `多头趋势中：等收盘突破前高 <b>${cur}${(ref.dc_upper||0).toFixed(2)}</b> 且 ER ≥ ${cfg.er_min.toFixed(2)} 触发顺势做多`;
      a2Lbl = '向上突破买点触发价';
      a2Num = `<span style="color:#34d399;">${ref.dc_upper ? cur + ref.dc_upper.toFixed(2) : '-'}</span>`;
    } else if (ref.regime === 'bear') {
      actionHtml = cfg.allow_short
        ? `空头趋势中：等收盘跌破前低 <b>${cur}${(ref.dc_lower||0).toFixed(2)}</b> 且 ER ≥ ${cfg.er_min.toFixed(2)} 触发做空`
        : `空头趋势中：当前仅做多策略保持空仓，等快线重回慢线上方转多`;
      a2Lbl = cfg.allow_short ? '向下破位触发价' : '多空分水岭 EMA' + cfg.ema_slow;
      a2Num = `<span style="color:#f87171;">${cur}${(cfg.allow_short ? (ref.dc_lower||0) : (ref.ema_slow||0)).toFixed(2)}</span>`;
    } else {
      actionHtml = `快线 ${cur}${(ref.ema_fast||0).toFixed(2)} 与慢线 ${cur}${(ref.ema_slow||0).toFixed(2)} 交织，等待趋势方向共振`;
      a2Lbl = `突破参考 (前${cfg.donchian_period}根高点)`;
      a2Num = `<span style="color:#60a5fa;">${ref.dc_upper ? cur + ref.dc_upper.toFixed(2) : '-'}</span>`;
    }
    a2Sub = `若开仓初损 ±${cur}${slDist} (${oz}${unit})`;
  }

  document.getElementById('diagBox').innerHTML = `
    <div class="diag-left">
      <div class="diag-badge">${badgeHtml}</div>
      <div class="diag-action">${actionHtml}</div>
    </div>
    <div class="anchor-grid">
      <div class="p-pill">
        <div class="p-lbl">当前最新金价 (${last.datetime.slice(5,16)}${liveTag})</div>
        <div class="p-num">${cur}${last.close.toFixed(2)}</div>
        <div class="p-sub">EMA${cfg.ema_fast} ${cur}${(ref.ema_fast||0).toFixed(1)} · EMA${cfg.ema_slow} ${cur}${(ref.ema_slow||0).toFixed(1)}</div>
      </div>
      <div class="p-pill">
        <div class="p-lbl">${a2Lbl}</div>
        <div class="p-num">${a2Num}</div>
        <div class="p-sub">${a2Sub}</div>
      </div>
      <div class="p-pill">
        <div class="p-lbl">大势与趋势效率</div>
        <div class="p-num" style="color:${regCol}; font-size:15px;">${regLabel}</div>
        <div class="p-sub">ATR ${cur}${at.toFixed(1)} · ER ${(ref.er||0).toFixed(2)} · RSI ${(ref.rsi||0).toFixed(0)}</div>
      </div>
    </div>
  `;
}

function renderKPIs() {
  const s = state.result.summary;
  const cur = state.result.currency || (state.market === 'sge_cny' ? '¥' : '$');
  const pnlCls = s.netProfit >= 0 ? 'pos-green' : 'neg-red';
  const rCls = s.avgR >= 0 ? 'pos-green' : 'neg-red';
  const fees = s.totalFees !== undefined ? s.totalFees : 0;
  const uwDays = s.maxUwDays !== undefined ? s.maxUwDays : 0;
  const uwSub = uwDays >= 365 ? `约 ${(uwDays / 365.25).toFixed(1)} 年未创新高` : (uwDays > 0 ? `最长套牢/横盘期` : `暂无回撤`);
  const cagrTxt = s.cagrPct !== undefined ? `年化 ${s.cagrPct >= 0 ? '+' : ''}${s.cagrPct}% · 买持 ${s.bhPct >= 0 ? '+' : ''}${s.bhPct}%` : `同期买持 ${s.bhPct >= 0 ? '+' : ''}${s.bhPct}%`;
  const calmarTxt = s.calmar !== undefined ? `Calmar ${s.calmar} · 终值 ${cur}${(s.finalEq || 10000).toFixed(0)}` : `终值 ${cur}${(s.finalEq || 10000).toFixed(0)}`;
  const dcaBit = (s.dcaHints && s.dcaHints > 0) ? `<span>0费定投提示 <b>${s.dcaHints} 次</b></span>` : '';

  document.getElementById('kpiGrid').innerHTML = `
    <div class="kpi">
      <div class="k-label"><span>总收益 & 年化</span></div>
      <div class="k-val ${pnlCls}">${s.retPct >= 0 ? '+' : ''}${s.retPct}% <span style="font-size:12px;font-weight:500;">(${s.netProfit >= 0 ? '+' : ''}${cur}${s.netProfit})</span></div>
      <div class="k-sub">${cagrTxt}</div>
    </div>
    <div class="kpi">
      <div class="k-label"><span>最大回撤</span></div>
      <div class="k-val neg-red">-${s.maxDdPct}%</div>
      <div class="k-sub">${calmarTxt}</div>
    </div>
    <div class="kpi">
      <div class="k-label"><span>最长水下不赚钱期</span></div>
      <div class="k-val" style="color:#f87171;">${uwDays} 天</div>
      <div class="k-sub">${uwSub}</div>
    </div>
    <div class="kpi">
      <div class="k-label">
        <span>累计手续费 & 笔数</span>
        <a id="kpiDetailToggle" href="javascript:void(0)" onclick="toggleKpiDetail()" style="color:var(--gold); text-decoration:none; font-size:11px;">${uiState.kpiDetailOpen ? '收起详情 ▴' : '详细统计 ▾'}</a>
      </div>
      <div class="k-val" style="color:#fbbf24;">${cur}${fees.toFixed(0)} <span style="font-size:12px;color:var(--text);font-weight:500;">/ ${s.total} 笔</span></div>
      <div class="k-sub">胜率 ${s.winRate}% · PF ${s.pf} · 均R ${s.avgR >= 0 ? '+' : ''}${s.avgR}R</div>
    </div>
  `;

  document.getElementById('kpiDetailBar').innerHTML = `
    <span>真实胜率(剔除保本) <b>${s.winRate}%</b></span>
    <span>盈利因子 PF <b>${s.pf}</b></span>
    <span>盈亏比 <b>${s.payoff || 0}</b></span>
    <span>平均 R 期望 <b class="${rCls}">${s.avgR >= 0 ? '+' : ''}${s.avgR} R</b></span>
    <span>账户终值 <b>${cur}${(s.finalEq || 10000).toFixed(2)}</b></span>
    <span>累计费用明细 <b>${cur}${fees.toFixed(2)}</b></span>
    ${dcaBit}
  `;
}

function renderTradesTable() {
  const { trades: rawTrades, openPos, bars } = state.result;
  const cur = state.result.currency || (state.market === 'sge_cny' ? '¥' : '$');
  const trades = rawTrades.slice().reverse();
  document.getElementById('tradeCountBadge').textContent =
    `(${trades.length}笔` + (openPos ? '+持仓1' : '') + ')';

  let openRow = '';
  if (openPos && bars.length) {
    const lastP = bars[bars.length - 1].close;
    const uPnl = +((lastP - openPos.entry) * openPos.dir * openPos.oz).toFixed(2);
    const uR = openPos.riskUsd > 0 ? +(uPnl / openPos.riskUsd).toFixed(2) : 0;
    const isLong = openPos.dir === 1;
    const slNote = document.getElementById('p_mode').value === 'jicunjin_1d'
      ? `防守线 ${cur}${(bars[bars.length - 1].ema_slow || 0).toFixed(2)}`
      : `止损 ${cur}${openPos.sl.toFixed(2)}`;
    openRow = `
      <tr style="cursor:pointer; background:rgba(245,184,65,0.12);" onclick="focusTrade(${openPos.entryIdx})">
        <td><b style="color:var(--gold);">持仓</b></td>
        <td><span class="tag ${isLong ? 'tag-long' : 'tag-short'}">${isLong ? '做多' : '做空'}·${openPos.tag}</span></td>
        <td>${openPos.entryTime.slice(0,16)}<br/><b>${cur}${openPos.entry.toFixed(2)}</b></td>
        <td>现价 <b>${cur}${lastP.toFixed(2)}</b><br/><span style="color:#fbbf24;">${slNote}</span></td>
        <td style="color:var(--gold); font-weight:600;">持仓进行中</td>
        <td class="${uPnl >= 0 ? 'pos-green' : 'neg-red'}">${uPnl >= 0 ? '+' : ''}${cur}${uPnl.toFixed(2)}</td>
        <td class="${uR >= 0 ? 'pos-green' : 'neg-red'}">${uR >= 0 ? '+' : ''}${uR}R</td>
      </tr>
    `;
  }

  const tbody = document.getElementById('tradesTbody');
  tbody.innerHTML = openRow + trades.map(t => {
    const feeTxt = (t.fee && t.fee > 0) ? `<br/><span style="font-size:10px;color:var(--muted);">费 ${cur}${t.fee.toFixed(1)}</span>` : '';
    return `
    <tr style="cursor:pointer;" onclick="focusTrade(${t.entryIdx})">
      <td>${t.id}</td>
      <td><span class="tag ${t.side === 'LONG' ? 'tag-long' : 'tag-short'}">${t.side === 'LONG' ? '做多' : '做空'}·${t.tag}</span></td>
      <td>${t.entryTime.slice(0,16)}<br/><b>${cur}${t.entryPrice.toFixed(2)}</b></td>
      <td>${t.exitTime.slice(0,16)}<br/><b>${cur}${t.exitPrice.toFixed(2)}</b></td>
      <td>${t.exitReason}</td>
      <td class="${t.pnl >= 0 ? 'pos-green' : 'neg-red'}">${t.pnl >= 0 ? '+' : ''}${cur}${t.pnl.toFixed(2)}${feeTxt}</td>
      <td class="${t.rMult >= 0 ? 'pos-green' : 'neg-red'}">${t.rMult >= 0 ? '+' : ''}${t.rMult}R</td>
    </tr>
  `;
  }).join('');
}

window.focusTrade = function(entryIdx) {
  const total = state.result.bars.length;
  const targetRight = Math.min(total, entryIdx + Math.floor(state.viewCount / 2));
  state.viewEndOffset = Math.max(0, total - targetRight);
  state.highlightBarIdx = entryIdx;
  drawCharts();
};

function drawCharts() {
  const bars = state.result.bars;
  if (!bars.length) return;
  const cur = state.result.currency || (state.market === 'sge_cny' ? '¥' : '$');
  const isJicunMode = document.getElementById('p_mode').value === 'jicunjin_1d';

  const kCanvas = document.getElementById('klineCanvas');
  const dpr = window.devicePixelRatio || 1;
  const rectW = kCanvas.clientWidth;
  const rectH = 420;
  kCanvas.width = rectW * dpr;
  kCanvas.height = rectH * dpr;
  const ctx = kCanvas.getContext('2d');
  ctx.scale(dpr, dpr);

  const endIdx = Math.max(30, bars.length - state.viewEndOffset);
  const startIdx = Math.max(0, endIdx - state.viewCount);
  const view = bars.slice(startIdx, endIdx);

  const padL = 12, padR = 70, padT = 18, padB = 26;
  const plotW = rectW - padL - padR;
  const plotH = rectH - padT - padB;

  let minP = Infinity, maxP = -Infinity;
  view.forEach(b => {
    // 积存金模式忽略极端单笔错价长下影线，避免压扁整段 K 线视图
    const lo = isJicunMode ? Math.min(b.open, b.close) : b.low;
    const hi = isJicunMode ? Math.max(b.open, b.close) : b.high;
    if (lo < minP) minP = lo;
    if (hi > maxP) maxP = hi;
    if (b.ema_fast && b.ema_fast < minP) minP = b.ema_fast;
    if (b.ema_fast && b.ema_fast > maxP) maxP = b.ema_fast;
    if (b.ema_slow && b.ema_slow < minP) minP = b.ema_slow;
    if (b.ema_slow && b.ema_slow > maxP) maxP = b.ema_slow;
    if (!isJicunMode && b.activeSl && b.activeSl < minP) minP = b.activeSl;
    if (!isJicunMode && b.activeSl && b.activeSl > maxP) maxP = b.activeSl;
  });
  const padP = (maxP - minP) * 0.08 || 5;
  minP -= padP; maxP += padP;

  const yOf = p => padT + (1 - (p - minP) / (maxP - minP)) * plotH;
  const stepX = plotW / view.length;
  const xOf = i => padL + (i + 0.5) * stepX;

  ctx.clearRect(0, 0, rectW, rectH);

  // 网格与右侧价格刻度
  ctx.strokeStyle = '#1b2636';
  ctx.lineWidth = 1;
  ctx.fillStyle = '#7f91a8';
  ctx.font = '11px ui-monospace, monospace';
  for (let g = 0; g <= 5; g++) {
    const py = padT + (plotH / 5) * g;
    const pVal = maxP - ((maxP - minP) / 5) * g;
    ctx.beginPath(); ctx.moveTo(padL, py); ctx.lineTo(rectW - padR, py); ctx.stroke();
    ctx.fillText(cur + pVal.toFixed(1), rectW - padR + 6, py + 4);
  }

  // 高亮选中交易列
  if (state.highlightBarIdx >= startIdx && state.highlightBarIdx < endIdx) {
    const hx = xOf(state.highlightBarIdx - startIdx);
    ctx.fillStyle = 'rgba(245, 184, 65, 0.14)';
    ctx.fillRect(hx - stepX * 1.5, padT, stepX * 3, plotH);
  }

  // 蜡烛图 (支持国内红涨绿跌 / 国际绿涨红跌一键切换)
  const upCol = state.cnColor ? '#ef4444' : '#10b981';
  const dnCol = state.cnColor ? '#10b981' : '#ef4444';
  const bodyW = Math.max(1.5, Math.min(11, stepX * 0.68));
  view.forEach((b, idx) => {
    const cx = xOf(idx);
    const isUp = b.close >= b.open;
    ctx.strokeStyle = isUp ? upCol : dnCol;
    ctx.fillStyle = isUp ? upCol : dnCol;
    ctx.beginPath();
    ctx.moveTo(cx, Math.max(padT, yOf(b.high)));
    ctx.lineTo(cx, Math.min(rectH - padB, yOf(b.low)));
    ctx.stroke();
    const yO = yOf(b.open), yC = yOf(b.close);
    const top = Math.min(yO, yC);
    const h = Math.max(1.5, Math.abs(yC - yO));
    ctx.fillRect(cx - bodyW / 2, top, bodyW, h);
  });

  // 均线绘制
  function drawLine(field, color, width, dash = []) {
    ctx.strokeStyle = color; ctx.lineWidth = width; ctx.setLineDash(dash);
    ctx.beginPath();
    let started = false;
    view.forEach((b, idx) => {
      const v = b[field];
      if (v === null || v === undefined) { started = false; return; }
      const x = xOf(idx), y = yOf(v);
      if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
    });
    ctx.stroke();
    ctx.setLineDash([]);
  }
  if (isJicunMode) {
    drawLine('ema_dca', '#2dd4bf', 1.2, [3, 3]);
  }
  drawLine('ema_fast', '#60a5fa', 1.6);
  drawLine('ema_slow', '#c084fc', 2.0);
  if (!isJicunMode) {
    drawLine('activeSl', '#f59e0b', 1.4, [4, 3]);
  }

  // 买卖点、0费定投提示与平仓具体价格标签绘制
  function drawTagPill(x, y, text, bg, fg) {
    ctx.font = 'bold 10px ui-monospace, sans-serif';
    const tw = ctx.measureText(text).width + 8;
    const th = 15;
    const rx = Math.max(padL + 2, Math.min(rectW - padR - tw - 2, x - tw / 2));
    const ry = Math.max(padT + 1, Math.min(rectH - padB - th - 1, y));
    ctx.fillStyle = bg;
    ctx.beginPath();
    ctx.roundRect(rx, ry, tw, th, 3);
    ctx.fill();
    ctx.fillStyle = fg;
    ctx.fillText(text, rx + 4, ry + 11);
  }

  view.forEach((b, idx) => {
    const cx = xOf(idx);
    if (isJicunMode && b.dcaHint && !b.entryMarker) {
      const py = Math.min(rectH - padB - 6, yOf(Math.min(b.open, b.close)) + 10);
      ctx.fillStyle = 'rgba(52,211,153,0.92)';
      ctx.beginPath();
      ctx.arc(cx, py, 3.2, 0, Math.PI * 2);
      ctx.fill();
    }
    if (b.entryMarker) {
      const isLong = b.entryMarker.dir === 1;
      const anchor = isLong ? Math.min(b.open, b.close) : Math.max(b.open, b.close);
      const py = isLong ? Math.min(rectH - padB - 18, yOf(anchor) + 12) : Math.max(padT + 18, yOf(anchor) - 12);
      ctx.fillStyle = isLong ? '#10b981' : '#ef4444';
      ctx.beginPath();
      if (isLong) {
        ctx.moveTo(cx, py - 8); ctx.lineTo(cx - 5.5, py + 1); ctx.lineTo(cx + 5.5, py + 1);
      } else {
        ctx.moveTo(cx, py + 8); ctx.lineTo(cx - 5.5, py - 1); ctx.lineTo(cx + 5.5, py - 1);
      }
      ctx.closePath(); ctx.fill();
      const lbl = (isLong ? '买' : '空') + cur + b.entryMarker.price.toFixed(1);
      drawTagPill(cx, isLong ? py + 3 : py - 18, lbl, isLong ? 'rgba(16,185,129,0.9)' : 'rgba(239,68,68,0.9)', '#fff');
    }
    if (b.exitMarker) {
      const py = yOf(b.exitMarker.price);
      const isWin = b.exitMarker.pnl >= 0;
      ctx.strokeStyle = isWin ? '#fbbf24' : '#94a3b8';
      ctx.lineWidth = 2.2;
      ctx.beginPath();
      ctx.arc(cx, py, 4.5, 0, Math.PI * 2);
      ctx.stroke();
      drawTagPill(cx, py - 21, '平' + cur + b.exitMarker.price.toFixed(1), isWin ? 'rgba(245,184,65,0.88)' : 'rgba(100,116,139,0.88)', '#0b1018');
    }
  });

  // 右侧Y轴高亮显示：当前最新价 与 防守线/止损线
  const lastViewBar = view[view.length - 1];
  if (state.viewEndOffset === 0 && lastViewBar) {
    const curY = yOf(lastViewBar.close);
    ctx.fillStyle = '#3b82f6';
    ctx.fillRect(rectW - padR + 2, curY - 8, padR - 4, 16);
    ctx.fillStyle = '#fff';
    ctx.font = 'bold 10px ui-monospace, monospace';
    ctx.fillText(cur + lastViewBar.close.toFixed(1), rectW - padR + 5, curY + 3.5);

    if (isJicunMode && lastViewBar.ema_slow) {
      const defY = yOf(lastViewBar.ema_slow);
      ctx.fillStyle = '#c084fc';
      ctx.fillRect(rectW - padR + 2, defY - 8, padR - 4, 16);
      ctx.fillStyle = '#111';
      ctx.fillText('防' + cur + lastViewBar.ema_slow.toFixed(1), rectW - padR + 4, defY + 3.5);
    } else if (lastViewBar.activeSl) {
      const slY = yOf(lastViewBar.activeSl);
      ctx.fillStyle = '#f59e0b';
      ctx.fillRect(rectW - padR + 2, slY - 8, padR - 4, 16);
      ctx.fillStyle = '#111';
      ctx.fillText('止' + cur + lastViewBar.activeSl.toFixed(1), rectW - padR + 4, slY + 3.5);
    }
  }

  // 时间轴刻度
  ctx.fillStyle = '#7f91a8'; ctx.font = '11px ui-monospace, monospace';
  const tickStep = Math.max(1, Math.floor(view.length / 6));
  for (let i = 0; i < view.length; i += tickStep) {
    const lbl = (state.tf === '1d' || state.market === 'sge_cny') ? view[i].datetime.slice(0, 10) : view[i].datetime.slice(5, 16);
    ctx.fillText(lbl, xOf(i) - 28, rectH - 7);
  }

  // 十字光标
  if (state.hoverIdx >= 0 && state.hoverIdx < view.length) {
    const hb = view[state.hoverIdx];
    const hx = xOf(state.hoverIdx);
    ctx.strokeStyle = 'rgba(255,255,255,0.28)';
    ctx.setLineDash([3, 3]);
    ctx.beginPath(); ctx.moveTo(hx, padT); ctx.lineTo(hx, rectH - padB); ctx.stroke();
    ctx.setLineDash([]);

    let sigTxt = '';
    if (hb.entryMarker) sigTxt = ` | ★ ${hb.entryMarker.tag}: ${hb.entryMarker.reason}`;
    else if (hb.exitMarker) sigTxt = ` | ● 平仓(${hb.exitMarker.reason}): ${hb.exitMarker.pnl >= 0 ? '+' : ''}${cur}${hb.exitMarker.pnl}`;
    else if (isJicunMode && hb.dcaHint) sigTxt = ` | 💚 0费回踩定投提示 (回踩EMA定投区)`;
    document.getElementById('hoverInfo').innerHTML =
      `<b>${hb.datetime}</b> O:${cur}${hb.open} H:${cur}${hb.high} L:${cur}${hb.low} C:<b>${cur}${hb.close}</b> | EMA快:${hb.ema_fast ? cur+hb.ema_fast.toFixed(1) : '-'} 慢:${hb.ema_slow ? cur+hb.ema_slow.toFixed(1) : '-'} | ATR:${hb.atr ? hb.atr.toFixed(1) : '-'} RSI:${hb.rsi ? hb.rsi.toFixed(1) : '-'}${sigTxt}`;
  }

  // 绘制下方资金净值曲线
  const eCanvas = document.getElementById('equityCanvas');
  const eH = 120;
  eCanvas.width = rectW * dpr; eCanvas.height = eH * dpr;
  const ectx = eCanvas.getContext('2d');
  ectx.scale(dpr, dpr);
  ectx.clearRect(0, 0, rectW, eH);

  let minE = Infinity, maxE = -Infinity;
  bars.forEach(b => { if (b.equity < minE) minE = b.equity; if (b.equity > maxE) maxE = b.equity; });
  const padE = (maxE - minE) * 0.1 || 50;
  minE -= padE; maxE += padE;
  const eyOf = v => 14 + (1 - (v - minE) / (maxE - minE)) * (eH - 28);
  const exOf = i => padL + (i / Math.max(1, bars.length - 1)) * plotW;

  ectx.strokeStyle = '#1f2c3d';
  ectx.beginPath(); ectx.moveTo(padL, eyOf(10000)); ectx.lineTo(rectW - padR, eyOf(10000)); ectx.stroke();

  ectx.strokeStyle = '#f5b841'; ectx.lineWidth = 1.8;
  ectx.beginPath();
  bars.forEach((b, i) => {
    const x = exOf(i), y = eyOf(b.equity);
    if (i === 0) ectx.moveTo(x, y); else ectx.lineTo(x, y);
  });
  ectx.stroke();
  ectx.fillStyle = '#8b9bb0'; ectx.font = '11px sans-serif';
  ectx.fillText(`全样本模拟资金净值曲线 (基准 ${cur}10,000)`, padL + 4, 14);
  ectx.fillText(cur + bars[bars.length - 1].equity.toFixed(0), rectW - padR + 6, eyOf(bars[bars.length - 1].equity) + 4);
}

// K线鼠标交互：悬停 + 滚轮缩放
const kCanvasEl = document.getElementById('klineCanvas');
kCanvasEl.addEventListener('mousemove', e => {
  const rect = kCanvasEl.getBoundingClientRect();
  const padL = 12, padR = 66;
  const plotW = rect.width - padL - padR;
  const bars = state.result.bars;
  const endIdx = Math.max(30, bars.length - state.viewEndOffset);
  const startIdx = Math.max(0, endIdx - state.viewCount);
  const count = endIdx - startIdx;
  const idx = Math.floor(((e.clientX - rect.left - padL) / plotW) * count);
  state.hoverIdx = Math.max(0, Math.min(count - 1, idx));
  drawCharts();
});
kCanvasEl.addEventListener('wheel', e => {
  e.preventDefault();
  const maxView = (state.market === 'sge_cny' || state.tf === '1d') ? 2500 : 600;
  const step = state.viewCount > 500 ? 80 : 25;
  const delta = e.deltaY > 0 ? step : -step;
  state.viewCount = Math.max(45, Math.min(maxView, state.viewCount + delta));
  drawCharts();
}, { passive: false });

// 绑定参数控件
['p_mode','p_emaFast','p_emaSlow','p_alloc','p_dcaEma','p_buf','p_buyFee','p_sellFee','p_dc','p_er','p_sl','p_be','p_trail','p_tp','p_risk','p_session','p_mtf','p_long','p_short'].forEach(id => {
  document.getElementById(id).addEventListener('input', recompute);
});
function applyMonitorConfigToUI(monTf, mc) {
  if (monTf) {
    state.tf = monTf;
    document.querySelectorAll('#tfButtons button[data-tf]').forEach(b => {
      b.classList.toggle('active', b.dataset.tf === monTf);
    });
  }
  if (!mc) return;
  document.getElementById('p_mode').value = mc.mode || 'trend_breakout';
  document.getElementById('p_emaFast').value = mc.ema_fast ?? 34;
  document.getElementById('p_emaSlow').value = mc.ema_slow ?? 120;
  document.getElementById('p_dc').value = mc.donchian_period ?? 20;
  document.getElementById('p_er').value = mc.er_min ?? 0.22;
  document.getElementById('p_sl').value = mc.sl_atr_mult ?? 3.0;
  document.getElementById('p_be').value = mc.breakeven_trigger_atr ?? 1.6;
  document.getElementById('p_trail').value = mc.trailing_atr_mult ?? 2.0;
  document.getElementById('p_tp').value = mc.tp_atr_mult ?? 0.0;
  document.getElementById('p_risk').value = mc.risk_per_trade_pct ?? 1.0;
  document.getElementById('p_session').checked = !!mc.session_filter;
  document.getElementById('p_mtf').checked = !!mc.mtf_filter;
  document.getElementById('p_long').checked = mc.allow_long !== false;
  document.getElementById('p_short').checked = !!mc.allow_short;
}

async function syncDefaultsFromServer() {
  if (!IS_HTTP_LIVE) return false;
  try {
    const r = await fetch('/api/config', { cache: 'no-store' });
    const d = await r.json();
    if (d && d.config) {
      applyMonitorConfigToUI(d.tf || '4h', d.config);
      return true;
    }
  } catch (e) {}
  return false;
}

document.getElementById('resetParamsBtn').addEventListener('click', async () => {
  if (state.market === 'sge_cny') {
    document.getElementById('p_alloc').value = 100;
    await switchMarketPreset('sge_cny');
    return;
  }
  const synced = await syncDefaultsFromServer();
  if (!synced) {
    applyMonitorConfigToUI('4h', {
      mode: 'trend_breakout', ema_fast: 34, ema_slow: 120, donchian_period: 20, er_min: 0.22,
      sl_atr_mult: 3.0, breakeven_trigger_atr: 1.6, trailing_atr_mult: 2.0, tp_atr_mult: 0.0,
      risk_per_trade_pct: 1.0, session_filter: false, mtf_filter: false, allow_long: true, allow_short: false
    });
  }
  state.viewEndOffset = 0;
  state.highlightBarIdx = -1;
  recompute();
});

document.querySelectorAll('#tfButtons button[data-tf]').forEach(btn => {
  btn.addEventListener('click', () => {
    if (btn.disabled) return;
    document.querySelectorAll('#tfButtons button[data-tf]').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    state.tf = btn.dataset.tf;
    state.viewEndOffset = 0;
    state.highlightBarIdx = -1;
    document.getElementById('p_session').checked = (state.tf === '15m' || state.tf === '1h');
    recompute();
  });
});

document.getElementById('colorToggleBtn').addEventListener('click', () => {
  state.cnColor = !state.cnColor;
  document.getElementById('colorToggleBtn').textContent = state.cnColor ? '红涨绿跌' : '绿涨红跌';
  drawCharts();
});

// ================= 本地手工模拟跟单观察本（按市场自动隔离） =================
const PAPER_KEY = 'gold_quant_paper_book_v1';
function loadPaper() {
  try { return JSON.parse(localStorage.getItem(PAPER_KEY)) || []; } catch { return []; }
}
function savePaper(list) { localStorage.setItem(PAPER_KEY, JSON.stringify(list)); }

function addPaperOrder(side) {
  const bars = state.result.bars;
  const isCny = state.market === 'sge_cny';
  const lastPrice = bars.length ? bars[bars.length - 1].close : 0;
  const pVal = parseFloat(document.getElementById('simPrice').value) || lastPrice;
  const slVal = parseFloat(document.getElementById('simSl').value) || 0;
  const defaultQty = isCny ? 10 : 0.5;
  const ozVal = parseFloat(document.getElementById('simOz').value) || defaultQty;
  const note = document.getElementById('simNote').value || (isCny ? '积存金手工记录' : `${state.tf}手工模拟`);
  const list = loadPaper();
  list.unshift({
    id: Date.now(), market: state.market, side, entryPrice: +pVal.toFixed(2), sl: slVal || null, oz: ozVal,
    note, closed: false, exitPrice: null, pnl: 0
  });
  savePaper(list);
  document.getElementById('simNote').value = '';
  renderPaperBook();
}

window.closePaperOrder = function(id) {
  const bars = state.result.bars;
  const lastPrice = bars.length ? bars[bars.length - 1].close : 0;
  const list = loadPaper().map(item => {
    if (item.id === id && !item.closed) {
      const mult = item.side === 'LONG' ? 1 : -1;
      const pnl = +((lastPrice - item.entryPrice) * mult * item.oz).toFixed(2);
      return Object.assign({}, item, { closed: true, exitPrice: lastPrice, pnl });
    }
    return item;
  });
  savePaper(list);
  renderPaperBook();
};

function renderPaperBook() {
  const allList = loadPaper();
  const list = allList.filter(item => (item.market || 'xau_usd') === state.market);
  const bars = state.result.bars;
  const isCny = state.market === 'sge_cny';
  const cur = state.result.currency || (isCny ? '¥' : '$');
  const unit = state.result.unit || (isCny ? '克' : '盎司');
  const lastPrice = bars.length ? bars[bars.length - 1].close : 0;
  const badge = document.getElementById('paperCountBadge');
  if (badge) badge.textContent = list.length ? `(${list.length}条)` : '';

  let totalRealized = 0, totalFloating = 0;
  const rows = list.map(item => {
    const mult = item.side === 'LONG' ? 1 : -1;
    const pnl = item.closed ? item.pnl : +((lastPrice - item.entryPrice) * mult * item.oz).toFixed(2);
    if (item.closed) totalRealized += pnl; else totalFloating += pnl;
    return `
      <tr>
        <td><span class="tag ${item.side === 'LONG' ? 'tag-long' : 'tag-short'}">${item.side === 'LONG' ? (isCny ? '买入' : '做多') : '做空'}</span></td>
        <td>${cur}${item.entryPrice.toFixed(2)}</td>
        <td>${item.sl ? cur + item.sl : '-'}</td>
        <td>${item.oz} ${unit}</td>
        <td class="${pnl >= 0 ? 'pos-green' : 'neg-red'}">${pnl >= 0 ? '+' : ''}${cur}${pnl.toFixed(2)} ${item.closed ? '(已平@'+cur+item.exitPrice+')' : '(浮动)'}</td>
        <td>${item.note}</td>
        <td>${item.closed ? '已结清' : `<button onclick="closePaperOrder(${item.id})">按现价平仓</button>`}</td>
      </tr>
    `;
  }).join('');
  document.getElementById('paperSummary').innerHTML =
    `参考最新价 <b>${cur}${lastPrice.toFixed(2)}/${unit}</b> ｜ 已实现盈亏: <b class="${totalRealized>=0?'pos-green':'neg-red'}">${totalRealized>=0?'+':''}${cur}${totalRealized.toFixed(2)}</b> ｜ 持仓浮盈: <b class="${totalFloating>=0?'pos-green':'neg-red'}">${totalFloating>=0?'+':''}${cur}${totalFloating.toFixed(2)}</b>`;
  document.getElementById('paperTbody').innerHTML = rows || `<tr><td colspan="7" style="color:var(--muted);text-align:center;">暂无${isCny ? '积存金' : '伦敦金'}手工模拟单</td></tr>`;
}

document.getElementById('simBuyBtn').addEventListener('click', () => addPaperOrder('LONG'));
document.getElementById('simShortBtn').addEventListener('click', () => addPaperOrder('SHORT'));
document.getElementById('clearPaperBtn').addEventListener('click', () => {
  const remain = loadPaper().filter(item => (item.market || 'xau_usd') !== state.market);
  savePaper(remain);
  renderPaperBook();
});
window.addEventListener('resize', drawCharts);

// ================= 实时服务自动刷新模块 (3分钟热更新) =================
if (IS_HTTP_LIVE) {
  const btn = document.getElementById('liveRefreshBtn');
  const cdEl = document.getElementById('liveCountdown');
  btn.style.display = 'inline-block';

  const REFRESH_SEC = 3 * 60;
  let remain = REFRESH_SEC;

  async function pullLiveData(forceRemote) {
    btn.disabled = true;
    btn.textContent = '刷新中...';
    try {
      if (forceRemote) {
        await fetch('/api/refresh', { cache: 'no-store' });
      }
      await recompute();
      await fetchMacro(false);
      remain = REFRESH_SEC;
    } catch (err) {
      document.getElementById('statusDot').className = 'status-dot warn';
      document.getElementById('statusText').textContent = '刷新失败';
    } finally {
      btn.disabled = false;
      btn.textContent = '↻ 刷新';
    }
  }

  btn.addEventListener('click', () => pullLiveData(true));
  setInterval(() => {
    remain -= 1;
    if (remain <= 0) {
      remain = REFRESH_SEC;
      pullLiveData(false);
    }
    const mm = String(Math.floor(remain / 60)).padStart(2, '0');
    const ss = String(remain % 60).padStart(2, '0');
    cdEl.textContent = `${mm}:${ss}`;
  }, 1000);
} else {
  document.getElementById('statusDot').className = 'status-dot warn';
  document.getElementById('statusText').textContent = '离线快照';
  uiState.offlineNotice = '⚠️ <b>当前为离线静态快照</b>（JS近似计算）；建议运行 <code>python3 live_server.py</code> 访问 http://127.0.0.1:8765 使用统一 Python 引擎';
  updateAlertBanner();
}

// ================= 宏观因子与财经日历 Tab 模块 =================
let MACRO_DATA = null;
let CAL_FILTER = 'upcoming_all';

function setActiveSideNav(id) {
  ['tabBtnTrade', 'tabBtnMacro', 'navBtnTrades', 'navBtnPaper'].forEach(k => {
    const el = document.getElementById(k);
    if (el) el.classList.toggle('active', k === id);
  });
}

window.switchMainTab = function(tab) {
  const isTrade = tab === 'trade';
  document.getElementById('tabTrade').style.display = isTrade ? 'block' : 'none';
  document.getElementById('tabMacro').style.display = isTrade ? 'none' : 'block';
  setActiveSideNav(isTrade ? 'tabBtnTrade' : 'tabBtnMacro');
  if (isTrade) {
    setTimeout(drawCharts, 30);
  } else if (MACRO_DATA) {
    renderMacroView();
  } else if (IS_HTTP_LIVE) {
    fetchMacro(false);
  }
};

window.navigateSection = function(sec) {
  if (sec === 'macro') {
    switchMainTab('macro');
    window.scrollTo({ top: 0, behavior: 'smooth' });
  } else if (sec === 'trade') {
    switchMainTab('trade');
    window.scrollTo({ top: 0, behavior: 'smooth' });
  } else if (sec === 'trades' || sec === 'paper') {
    switchMainTab('trade');
    switchBottomTab(sec);
    setActiveSideNav(sec === 'trades' ? 'navBtnTrades' : 'navBtnPaper');
    setTimeout(() => {
      const anchor = document.getElementById('bottomPanelAnchor');
      if (anchor) anchor.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }, 40);
  }
};

window.setCalFilter = function(mode, btn) {
  CAL_FILTER = mode;
  document.querySelectorAll('#calFilterBtns button').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  renderMacroCalendar();
};

function fmtCountdown(deltaSec) {
  if (deltaSec < -3600) {
    const hrs = Math.round(Math.abs(deltaSec) / 3600);
    return hrs >= 24 ? `${Math.round(hrs / 24)}天前已公布` : `${hrs}小时前已公布`;
  }
  if (deltaSec <= 0) {
    return `🔴 刚公布 ${Math.abs(Math.round(deltaSec / 60))}分钟`;
  }
  const mins = Math.floor(deltaSec / 60);
  if (mins < 60) return `⏳ ${mins}分钟后`;
  const hrs = Math.floor(mins / 60);
  const remM = mins % 60;
  if (hrs < 24) return `⏳ ${hrs}小时${remM}分后`;
  const days = Math.floor(hrs / 24);
  const remH = hrs % 24;
  return `${days}天${remH}小时后`;
}

function buildSparklineSvg(pts, color) {
  if (!pts || pts.length < 2) return '<div style="height:40px;font-size:11px;color:var(--muted);">暂无曲线</div>';
  const vals = pts.map(p => p.value);
  const minV = Math.min(...vals), maxV = Math.max(...vals);
  const span = (maxV - minV) || 1;
  const w = 220, h = 42, pad = 3;
  const coords = vals.map((v, i) => {
    const x = pad + (i / (vals.length - 1)) * (w - pad * 2);
    const y = pad + (1 - (v - minV) / span) * (h - pad * 2);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(' ');
  const ma20 = vals.slice(-20).reduce((a, b) => a + b, 0) / Math.min(20, vals.length);
  const maY = (pad + (1 - (ma20 - minV) / span) * (h - pad * 2)).toFixed(1);
  return `<svg viewBox="0 0 ${w} ${h}" style="width:100%;height:42px;display:block;margin-top:4px;">
    <line x1="0" y1="${maY}" x2="${w}" y2="${maY}" stroke="#475569" stroke-dasharray="3,3" stroke-width="1"/>
    <polyline fill="none" stroke="${color}" stroke-width="1.8" points="${coords}"/>
  </svg>`;
}

function renderMacroView() {
  if (!MACRO_DATA) return;
  const { overall, factors, risk, news_gate_enabled, updated_at } = MACRO_DATA;
  const chip = document.getElementById('macroChip');
  const chipTxt = document.getElementById('macroChipText');
  const badge = document.getElementById('macroTabBadge');

  // 1. 子栏右侧极简宏观风向标签 + 核弹禁开仓自动浮出红色告警条
  const dxy = (factors || []).find(f => f.id === 'DXY');
  const us10 = (factors || []).find(f => f.id === 'US10Y');
  const fBits = [
    dxy && dxy.latest !== null ? `DXY ${dxy.latest}${dxy.gold_bias === 'tailwind' ? '🟢' : dxy.gold_bias === 'headwind' ? '🔴' : '🟡'}` : '',
    us10 && us10.latest !== null ? `10Y ${us10.latest}%${us10.gold_bias === 'tailwind' ? '🟢' : us10.gold_bias === 'headwind' ? '🔴' : '🟡'}` : '',
  ].filter(Boolean).join(' · ');

  if (chip && chipTxt) {
    chip.style.display = 'inline-flex';
    chip.classList.remove('warn', 'danger');
    if (risk && risk.block_new_entry && news_gate_enabled) {
      chip.classList.add('danger');
      chipTxt.innerHTML = `🔴 核弹禁开仓中 · ${fBits} →`;
      uiState.macroBlockNotice = `🔴 <b>方案 A 核弹数据保护窗已激活</b>：${risk.block_reason}`;
      badge.style.display = 'inline-block';
      badge.textContent = '保护中';
    } else if (risk && risk.next_tier1 && risk.next_tier1.delta_sec <= 24 * 3600) {
      chip.classList.add('warn');
      chipTxt.innerHTML = `⚠️ ${risk.next_tier1.title} ${fmtCountdown(risk.next_tier1.delta_sec)} · ${fBits} →`;
      uiState.macroBlockNotice = null;
      badge.style.display = 'inline-block';
      const mins = Math.max(1, Math.floor(risk.next_tier1.delta_sec / 60));
      badge.textContent = mins < 60 ? `${mins}m` : `${Math.floor(mins / 60)}h${mins % 60}m`;
    } else {
      const nextHint = (risk && risk.next_tier1) ? `🛡️ 下次核弹 ${risk.next_tier1.datetime.slice(5,10)}` : '🛡️ 近期无核弹';
      chipTxt.innerHTML = `${nextHint} · ${fBits} →`;
      uiState.macroBlockNotice = null;
      badge.style.display = 'none';
    }
    updateAlertBanner();
  }

  // 2. Tab 2 方案A风控状态卡
  const toggleEl = document.getElementById('newsGateToggle');
  if (toggleEl) toggleEl.checked = !!news_gate_enabled;
  const gateBanner = document.getElementById('macroGateBanner');
  if (gateBanner) {
    if (!news_gate_enabled) {
      gateBanner.innerHTML = `<span style="color:#fbbf24;">🟡 方案 A 新闻保护当前已手动关闭（后台策略按纯技术面运行 · 更新于 ${updated_at}）</span>`;
    } else if (risk && risk.block_new_entry) {
      gateBanner.innerHTML = `<span style="color:#f87171;">🔴 保护窗激活：${risk.block_reason}（更新于 ${updated_at}）</span>`;
    } else {
      const nt = risk && risk.next_tier1 ? ` ｜ 下次核弹数据：${risk.next_tier1.title}（${risk.next_tier1.datetime}，${fmtCountdown(risk.next_tier1.delta_sec)}）` : '';
      gateBanner.innerHTML = `<span style="color:#34d399;">🟢 方案 A 保护运行中 · 当前允许正常开仓</span><span style="color:var(--muted);font-weight:400;font-size:12px;">${nt}</span>`;
    }
  }

  // 3. Tab 2 宏观四象限卡片
  const cardsEl = document.getElementById('macroCardsGrid');
  if (cardsEl && factors) {
    const factorCards = factors.map(f => {
      const cColor = f.gold_bias === 'tailwind' ? '#10b981' : (f.gold_bias === 'headwind' ? '#ef4444' : '#f5b841');
      const d1 = f.chg_1d !== null ? `${f.chg_1d >= 0 ? '+' : ''}${f.chg_1d}${f.unit}` : '-';
      const d5 = f.chg_5d !== null ? `${f.chg_5d >= 0 ? '+' : ''}${f.chg_5d}${f.unit}` : '-';
      return `
        <div class="macro-card">
          <div class="mc-title"><span>${f.label}</span><span>${f.latest_date || ''}</span></div>
          <div class="mc-val" style="color:${cColor};">${f.latest !== null ? f.latest + f.unit : '-'}</div>
          <div style="font-size:12px;font-weight:600;">${f.gold_bias_cn}</div>
          <div class="mc-sub">
            1日: ${d1} ｜ 5日: ${d5} ｜ MA20: ${f.ma20 !== null ? f.ma20 + f.unit : '-'}<br/>
            与黄金20日相关性: <b style="color:var(--text);">${f.corr_note}</b>
          </div>
          ${buildSparklineSvg(f.sparkline, cColor)}
        </div>
      `;
    }).join('');

    const ovColor = overall.bias === 'tailwind' ? '#10b981' : (overall.bias === 'headwind' ? '#ef4444' : '#f5b841');
    const overallCard = `
      <div class="macro-card" style="border-color:${ovColor}66;">
        <div class="mc-title"><span>综合宏观风向评级</span><span>仅观测辅助</span></div>
        <div class="mc-val" style="font-size:18px;color:${ovColor};margin-top:4px;">${overall.label}</div>
        <div class="mc-sub" style="margin-top:6px;">
          • 综合分值：<b>${overall.score >= 0 ? '+' : ''}${overall.score} / 3</b>（三因子相对MA20共振）<br/>
          • 使用建议：作为4H信号顺逆风参考，不硬改底层策略；若与黄金20日相关性转正（避险主导），以价格趋势为准。
        </div>
      </div>
    `;
    cardsEl.innerHTML = factorCards + overallCard;
  }

  renderMacroCalendar();
}

function renderMacroCalendar() {
  if (!MACRO_DATA) return;
  const tbody = document.getElementById('macroCalTbody');
  if (!tbody) return;
  const nowSec = Math.floor(Date.now() / 1000);
  let evs = (MACRO_DATA.events || []).slice();

  if (CAL_FILTER === 'upcoming_all') {
    evs = evs.filter(e => e.event_ts >= nowSec - 3600);
  } else if (CAL_FILTER === 'tier1_only') {
    evs = evs.filter(e => e.tier === 1);
  }
  // 历史归档模式按时间倒序方便先看最近，待公布模式按时间正序先看即将发生的
  if (CAL_FILTER === 'all_with_hist') {
    evs.sort((a, b) => b.event_ts - a.event_ts);
  } else {
    evs.sort((a, b) => a.event_ts - b.event_ts);
  }

  if (!evs.length) {
    tbody.innerHTML = '<tr><td colspan="8" style="text-align:center;color:var(--muted);">当前筛选条件下暂无事件</td></tr>';
    return;
  }

  tbody.innerHTML = evs.map(e => {
    const delta = e.event_ts - nowSec;
    const inWin = e.tier === 1 && delta >= -3600 && delta <= 7200;
    const isPast = delta < -3600;
    const trCls = inWin ? 'cal-row-active' : (isPast ? 'cal-row-past' : '');
    const tierBadge = e.tier === 1
      ? '<span class="tier-badge-1">🔴 核弹级</span>'
      : '<span class="tier-badge-2">🟠 高影响</span>';
    const unit = e.unit || '';
    const actTxt = e.actual ? `<b>${e.actual}${unit}</b>` : '<span style="color:var(--muted);">待公布</span>';
    const fcTxt = e.forecast ? `${e.forecast}${unit}` : '-';
    const prevTxt = e.previous ? `${e.previous}${unit}` : '-';
    const srcTxt = e.source === 'wscn' ? '华尔街见闻' : 'ForexFactory';
    return `
      <tr class="${trCls}">
        <td style="font-family:ui-monospace,monospace;">${e.datetime}</td>
        <td>${inWin ? '<b style="color:#f87171;">🛡️ 保护窗内</b>' : fmtCountdown(delta)}</td>
        <td>${tierBadge}</td>
        <td><b>${e.title}</b></td>
        <td>${actTxt}</td>
        <td>${fcTxt}</td>
        <td>${prevTxt}</td>
        <td style="color:var(--muted);font-size:11px;">${srcTxt}</td>
      </tr>
    `;
  }).join('');
}

async function fetchMacro(forceRemote) {
  if (!IS_HTTP_LIVE) return;
  const btn = document.getElementById('macroRefreshBtn');
  if (btn && forceRemote) { btn.disabled = true; btn.textContent = '刷新中...'; }
  try {
    const r = await fetch(forceRemote ? '/api/macro/refresh' : '/api/macro', { cache: 'no-store' });
    const d = await r.json();
    if (d && d.factors) {
      MACRO_DATA = d;
      renderMacroView();
    }
  } catch (e) {
    const chip = document.getElementById('macroChip');
    const st = document.getElementById('macroChipText');
    if (chip && st) { chip.style.display = 'inline-flex'; st.textContent = `🟡 宏观日历暂不可用`; }
  } finally {
    if (btn && forceRemote) { btn.disabled = false; btn.textContent = '立即刷新宏观与日历'; }
  }
}

document.getElementById('macroRefreshBtn').addEventListener('click', () => fetchMacro(true));
document.getElementById('newsGateToggle').addEventListener('change', async (ev) => {
  if (!IS_HTTP_LIVE) return;
  try {
    const r = await fetch('/api/macro/toggle', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: ev.target.checked })
    });
    const d = await r.json();
    if (d && d.factors) {
      MACRO_DATA = d;
      renderMacroView();
    }
  } catch (e) {}
});

(async () => {
  await syncDefaultsFromServer();
  await recompute();
  await fetchMacro(false);
})();
</script>
</body>
</html>
"""


def build(refresh: bool = False) -> Path:
    datasets = {}
    for iv in ("15m", "1h", "4h", "1d"):
        if refresh:
            bars = get_gold_klines(iv, force_refresh=True, limit_latest=1500)
        else:
            bars = query_bars(DEFAULT_LIVE_SOURCE[iv], iv, limit_latest=1500)
            if not bars:
                bars = get_gold_klines(iv, force_refresh=True, limit_latest=1500)
        datasets[iv] = bars

    sge_bars = get_gold_klines("1d", force_refresh=refresh, source="sge_au9999")
    if sge_bars:
        datasets["sge_1d"] = sge_bars

    html = HTML_TEMPLATE.replace("__DATASETS_JSON__", json.dumps(datasets, ensure_ascii=False))
    OUT_HTML.write_text(html, encoding="utf-8")
    return OUT_HTML


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true", help="联网拉取最新国际金价并重新生成看板")
    args = parser.parse_args()
    out = build(refresh=args.refresh)
    print(f"已生成交互式看板: {out}")
