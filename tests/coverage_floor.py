"""計測後に、各ソースファイルの行と分岐が 80% 以上であることを確認する。"""

from __future__ import annotations

from pathlib import Path

import coverage

FLOOR = 80.0


def module_percents() -> list[tuple[str, float]]:
    measured = coverage.Coverage()
    measured.load()
    rows = []
    for filename in sorted(measured.get_data().measured_files()):
        normalized = filename.replace("\\", "/")
        if "site-packages" in normalized or "live_recorder_windows" not in normalized:
            continue
        percent = measured._analyze(filename).numbers.pc_covered
        rows.append((Path(filename).name, percent))
    if not rows:
        raise RuntimeError("カバレッジデータがありません")
    return rows


def assert_module_floor(floor: float = FLOOR) -> None:
    short = [(name, percent) for name, percent in module_percents() if percent < floor]
    if short:
        detail = ", ".join(f"{name} {percent:.1f}%" for name, percent in short)
        raise SystemExit(f"カバレッジが {floor:.0f}% 未満のファイルがあります: {detail}")
