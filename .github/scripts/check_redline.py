#!/usr/bin/env python3
"""数据红线扫描（B13 / 数据红线不可协商）。

红线（见 .gitignore 头部与 db/migrations/README.md §7）：
  1. 受控文件中不得出现真实配方 / 实测数据 / 原始谱图 / 模型权重；
  2. 不得出现密钥与凭据文件；
  3. 迁移脚本中不得夹带凭据赋值字面量。

只做只读扫描，**不修改、不删除**任何文件。退出码 0 = 干净；1 = 有违例。
零第三方依赖（仅标准库）。
"""
from __future__ import annotations

import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]

# 数据 / 权重类扩展名（与 .gitignore 保持一致）
DATA_EXT = {
    ".xlsx", ".xls", ".xlsm", ".csv", ".tsv", ".parquet", ".feather",
    ".db", ".sqlite", ".sqlite3", ".h5", ".hdf5", ".cdf", ".dx", ".jdx",
    ".raw", ".dpt", ".pt", ".pth", ".onnx", ".pkl", ".pickle", ".joblib",
    ".bin", ".safetensors", ".ckpt",
}
# 允许入库的脱敏示例白名单（.gitignore 中有对应 ! 例外）
ALLOW_PREFIX = ("examples/",)

SECRET_NAME = re.compile(
    r"(^|/)(secret|credential|password)[^/]*$|\.(pem|key|p12|pfx)$", re.IGNORECASE)
ALLOW_SECRET_SUFFIX = (".example",)

# 迁移脚本中疑似凭据赋值
CRED_ASSIGN = re.compile(
    r"(api[_-]?key|secret[_-]?key|password|passwd|token)\s*[:=]\s*['\"]", re.IGNORECASE)


def tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
    return [ln for ln in out.stdout.splitlines() if ln.strip()]


def main() -> int:
    files = tracked_files()
    violations: list[str] = []

    for path in files:
        p = pathlib.PurePosixPath(path)
        if p.suffix.lower() in DATA_EXT and not path.startswith(ALLOW_PREFIX):
            violations.append(f"[数据/权重] {path}")
        if SECRET_NAME.search(path) and not path.endswith(ALLOW_SECRET_SUFFIX):
            violations.append(f"[密钥文件] {path}")

    for path in files:
        if not path.startswith("db/migrations/") or not path.endswith(".sql"):
            continue
        text = (ROOT / path).read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            # 注释行不算（文档里说明「不得写入密钥」是允许的）
            if line.lstrip().startswith("--"):
                continue
            if CRED_ASSIGN.search(line):
                violations.append(f"[迁移夹带凭据] {path}:{lineno}: {line.strip()}")

    print(f"扫描受控文件 {len(files)} 个")
    if violations:
        print("\n数据红线违例：", file=sys.stderr)
        for v in violations:
            print(f"  {v}", file=sys.stderr)
        return 1

    print("数据红线扫描通过：无真实数据 / 密钥 / 模型权重入库")
    return 0


if __name__ == "__main__":
    sys.exit(main())
