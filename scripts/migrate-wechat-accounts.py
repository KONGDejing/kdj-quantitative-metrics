#!/usr/bin/env python3
"""Run with .venv/bin/python while kdj-alert.service is stopped."""
import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.account_migration import migrate_legacy_second_receiver

parser = argparse.ArgumentParser(description="将第二个群发微信迁为独立空账号，不复制原持仓")
parser.add_argument("--apply", action="store_true", help="确认迁移并启用所有读写的账号登录")
parser.add_argument("--account-id", default="wechat2")
parser.add_argument("--name", default="微信账号2")
parser.add_argument("--symbol", help="用户已明确的单只自选股代码，不指定则空列表")
parser.add_argument("--symbol-name", default="")
args = parser.parse_args()
if not args.apply:
    parser.error("请先停止服务并备份，再使用 --apply；不会输出任何凭据")
status = subprocess.run(["systemctl", "--user", "is-active", "--quiet", "kdj-alert.service"], check=False)
if status.returncode == 0:
    parser.error("服务仍在运行；请先 systemctl --user stop kdj-alert.service")
symbols = None
if args.symbol:
    import re
    if not re.fullmatch(r"\d{6}", args.symbol):
        parser.error("股票代码须为6位数字")
    symbols = [{"code": args.symbol, "name": args.symbol_name or args.symbol}]
print(json.dumps(migrate_legacy_second_receiver(args.account_id, args.name, symbols=symbols), ensure_ascii=False, indent=2))
