#!/usr/bin/env python3
"""
个人模拟交易账本 CLI 工具 (paper_trade.py)
用于在观察行情与策略买卖点时，手动或按策略信号记录你的模拟开仓、平仓与复盘笔记。

用法示例：
  python3 paper_trade.py status
  python3 paper_trade.py open LONG 2650.5 --sl 2625.0 --tp 2710.0 --oz 0.4 --note "1H回踩EMA34企稳做多"
  python3 paper_trade.py close 1 2688.0 --note "达到移动止盈位"
  python3 paper_trade.py reset
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Dict, Any

from data_feed import get_gold_klines

LEDGER_PATH = Path(__file__).parent / "data" / "paper_ledger.json"


def load_ledger() -> Dict[str, Any]:
    if LEDGER_PATH.exists():
        return json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
    default = {
        "initial_capital": 10000.0,
        "cash_balance": 10000.0,
        "open_positions": [],
        "closed_trades": [],
        "next_id": 1,
    }
    save_ledger(default)
    return default


def save_ledger(data: Dict[str, Any]) -> None:
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    LEDGER_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def get_latest_gold_price() -> float:
    bars = get_gold_klines("1h", force_refresh=False)
    return bars[-1]["close"]


def cmd_status(_args: argparse.Namespace) -> None:
    ledger = load_ledger()
    try:
        curr_price = get_latest_gold_price()
    except Exception:
        curr_price = 0.0

    unrealized_total = 0.0
    print("=" * 68)
    print(f"  国际黄金模拟交易账本 | 当前参考金价: ${curr_price:.2f}/盎司")
    print("=" * 68)
    print(f"初始本金: ${ledger['initial_capital']:.2f}  |  已实现净值: ${ledger['cash_balance']:.2f}")

    if ledger["open_positions"]:
        print("\n【当前持仓】")
        for p in ledger["open_positions"]:
            mult = 1 if p["side"] == "LONG" else -1
            upnl = (curr_price - p["entry_price"]) * mult * p["ounces"] if curr_price > 0 else 0.0
            unrealized_total += upnl
            print(
                f"  #{p['id']} [{p['side']}] 入场:${p['entry_price']:.2f} | 仓位:{p['ounces']}盎司 | "
                f"止损:${p['sl']} | 止盈:${p['tp']} | 浮盈:${upnl:+.2f} | 备注:{p['note']}"
            )
    else:
        print("\n【当前持仓】空仓")

    total_eq = ledger["cash_balance"] + unrealized_total
    ret_pct = (total_eq - ledger["initial_capital"]) / ledger["initial_capital"] * 100.0
    print(f"\n动态总净值: ${total_eq:.2f} ({ret_pct:+.2f}%) | 历史已平仓笔数: {len(ledger['closed_trades'])}")

    if ledger["closed_trades"]:
        print("\n【最近 5 笔平仓记录】")
        for t in ledger["closed_trades"][-5:]:
            print(
                f"  #{t['id']} [{t['side']}] ${t['entry_price']:.2f} -> ${t['exit_price']:.2f} "
                f"({t['ounces']}oz) | 盈亏: ${t['pnl_usd']:+.2f} | 复盘: {t['exit_note']}"
            )
    print("=" * 68)


def cmd_open(args: argparse.Namespace) -> None:
    ledger = load_ledger()
    side = args.side.upper()
    if side not in ("LONG", "SHORT"):
        raise SystemExit("方向必须是 LONG 或 SHORT")

    entry_price = args.price if args.price > 0 else get_latest_gold_price()
    sl = args.sl
    oz = args.oz
    if oz <= 0:
        if sl and abs(entry_price - sl) > 0:
            risk_usd = ledger["cash_balance"] * 0.01
            oz = round(risk_usd / abs(entry_price - sl), 3)
        else:
            oz = 0.2

    pos = {
        "id": ledger["next_id"],
        "side": side,
        "entry_time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "entry_price": round(entry_price, 2),
        "sl": sl,
        "tp": args.tp,
        "ounces": oz,
        "note": args.note or "",
    }
    ledger["next_id"] += 1
    ledger["open_positions"].append(pos)
    save_ledger(ledger)
    print(f"已记录模拟开仓 #{pos['id']}: {side} @ ${pos['entry_price']:.2f}, 数量 {oz} 盎司, 止损={sl}, 止盈={args.tp}")


def cmd_close(args: argparse.Namespace) -> None:
    ledger = load_ledger()
    target = None
    remaining = []
    for p in ledger["open_positions"]:
        if p["id"] == args.id:
            target = p
        else:
            remaining.append(p)
    if target is None:
        raise SystemExit(f"未找到持仓 ID #{args.id}")

    exit_price = args.price if args.price > 0 else get_latest_gold_price()
    mult = 1 if target["side"] == "LONG" else -1
    pnl = round((exit_price - target["entry_price"]) * mult * target["ounces"], 2)
    ledger["cash_balance"] = round(ledger["cash_balance"] + pnl, 2)
    ledger["open_positions"] = remaining
    closed = dict(target)
    closed.update({
        "exit_time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "exit_price": round(exit_price, 2),
        "pnl_usd": pnl,
        "exit_note": args.note or "",
    })
    ledger["closed_trades"].append(closed)
    save_ledger(ledger)
    print(f"已模拟平仓 #{target['id']}: 平仓价 ${exit_price:.2f} | 本笔盈亏: ${pnl:+.2f} | 最新账户余额: ${ledger['cash_balance']:.2f}")


def cmd_reset(_args: argparse.Namespace) -> None:
    if LEDGER_PATH.exists():
        LEDGER_PATH.unlink()
    load_ledger()
    print("模拟账户已重置为初始 $10,000.00")


def main() -> None:
    parser = argparse.ArgumentParser(description="国际黄金模拟交易账本")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="查看当前模拟持仓与净值")

    p_open = sub.add_parser("open", help="新增模拟开仓")
    p_open.add_argument("side", choices=["LONG", "SHORT", "long", "short"], help="做多 LONG 或 做空 SHORT")
    p_open.add_argument("price", type=float, nargs="?", default=0.0, help="入场价格 (传0或不传则取最新金价)")
    p_open.add_argument("--sl", type=float, default=None, help="止损价")
    p_open.add_argument("--tp", type=float, default=None, help="止盈价")
    p_open.add_argument("--oz", type=float, default=0.0, help="盎司数量 (不传则按1%%本金风险自动计算)")
    p_open.add_argument("--note", type=str, default="", help="开仓理由备注")

    p_close = sub.add_parser("close", help="模拟平仓")
    p_close.add_argument("id", type=int, help="持仓单号 ID")
    p_close.add_argument("price", type=float, nargs="?", default=0.0, help="平仓价格 (传0则取最新金价)")
    p_close.add_argument("--note", type=str, default="", help="平仓复盘备注")

    sub.add_parser("reset", help="重置模拟账本")

    args = parser.parse_args()
    if args.cmd == "status":
        cmd_status(args)
    elif args.cmd == "open":
        cmd_open(args)
    elif args.cmd == "close":
        cmd_close(args)
    elif args.cmd == "reset":
        cmd_reset(args)


if __name__ == "__main__":
    main()
