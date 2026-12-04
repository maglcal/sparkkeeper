"""分析 diag_requests_obscura.json：提取 subtle 轨迹与错误。"""
import json
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "local-test/obscura-shots/diag_requests_obscura.json"
d = json.load(open(path, encoding="utf-8"))
traces = [m for m in d["console"] if "subtle-trace" in m]
print("=== subtle 调用轨迹（%d 条）===" % len(traces))
for t in traces:
    print("  ", t[:170])
errs = [m for m in d["console"] if "[error]" in m or "REJECTED" in m]
print("=== 错误（%d 条）===" % len(errs))
for e in errs[:12]:
    print("  ", e[:180])

import re
pat = re.compile(r"qrcode|challenge|get_sec_ts|ticket_guard|check_qr|register|device", re.I)
seen = set()
print("=== 护照/风控端点 ===")
for r in d["requests"]:
    u = r["url"].split("?")[0]
    if pat.search(u) and u not in seen:
        seen.add(u)
        print("  ", r.get("status", "---"), u[:140])
