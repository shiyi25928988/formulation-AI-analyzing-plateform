#!/usr/bin/env python3
"""十二套件 CI 运行器（B13 / 保留项 3）。

为什么需要它：十二套件中 canary 与 contracts **必须**在各自目录内运行（依赖
相对导入），其余七个须在仓库根用 discover。人工照抄命令容易漏目录差异，
本脚本把「目录差异 + 数量统计 + 失败汇总」固化为唯一入口。

用法：
    python .github/scripts/run_suites.py            # 全部
    python .github/scripts/run_suites.py skeleton   # 指定套件
    python .github/scripts/run_suites.py --expect 424   # 断言总数（防测试被静默删掉）

退出码：0 = 全通过；1 = 有套件失败或总数不符。
零第三方依赖（仅标准库）。
"""
from __future__ import annotations

import argparse
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]

# (名称, unittest 参数, 运行目录相对路径或 None=仓库根)
SUITES: tuple[tuple[str, list[str], str | None], ...] = (
    ("lifecycle", ["discover", "-s", "lifecycle"], None),
    ("skeleton", ["discover", "-s", "skeleton"], None),
    ("features", ["discover", "-s", "features"], None),
    ("ingest", ["discover", "-s", "ingest"], None),
    ("datahub", ["discover", "-s", "datahub"], None),
    ("experiment", ["discover", "-s", "experiment"], None),
    ("prediction", ["discover", "-s", "prediction"], None),
    ("optimization", ["discover", "-s", "optimization"], None),
    ("active_learning", ["discover", "-s", "active_learning"], None),
    ("replay", ["discover", "-s", "tests/replay"], None),
    ("canary", ["test_canary"], "canary"),
    ("contracts", ["test_contracts"], "packages/contracts/tools"),
    ("web", ["discover", "-s", "web"], None),
)

_RAN = re.compile(r"^Ran (\d+) test", re.MULTILINE)


def run_suite(name: str, args: list[str], cwd_rel: str | None) -> tuple[bool, int, str]:
    cwd = ROOT / cwd_rel if cwd_rel else ROOT
    cmd = [sys.executable, "-m", "unittest", *args, "-q"]
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    # unittest 把统计写到 stderr
    blob = proc.stderr or proc.stdout or ""
    match = _RAN.search(blob)
    count = int(match.group(1)) if match else 0
    tail = [ln for ln in blob.strip().splitlines() if ln.strip()]
    summary = tail[-1] if tail else "(no output)"
    return proc.returncode == 0, count, summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="*", help="只跑指定套件（默认全部）")
    parser.add_argument("--expect", type=int, default=None,
                        help="断言八套件测试总数，防止测试被静默删减")
    opts = parser.parse_args()

    wanted = set(opts.names)
    unknown = wanted - {s[0] for s in SUITES}
    if unknown:
        print(f"未知套件：{sorted(unknown)}", file=sys.stderr)
        return 1

    total = 0
    failed: list[str] = []
    print(f"{'suite':<10} {'n':>4}  status  detail")
    print("-" * 60)
    for name, args, cwd_rel in SUITES:
        if wanted and name not in wanted:
            continue
        ok, count, summary = run_suite(name, args, cwd_rel)
        total += count
        status = "OK  " if ok else "FAIL"
        print(f"{name:<10} {count:>4}  {status}   {summary}")
        if not ok:
            failed.append(name)

    print("-" * 60)
    print(f"{'TOTAL':<10} {total:>4}")

    if failed:
        print(f"\n失败套件：{failed}", file=sys.stderr)
        return 1

    if opts.expect is not None and not wanted and total != opts.expect:
        print(f"\n测试总数不符：期望 {opts.expect}，实际 {total}"
              f"（若为有意增减，请同步更新 CI 与 HANDOFF-TODO 基线）",
              file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
