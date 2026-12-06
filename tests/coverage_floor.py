"""計測後に、各ソースファイルの行と分岐が 80% 以上であることを確認する。"""

from __future__ import annotations

from pathlib import Path

import coverage

FLOOR = 80.0
SOURCE = Path("src/live_recorder_windows")


def module_percents() -> list[tuple[str, float]]:
    measured = coverage.Coverage()
    measured.load()
    if not measured.get_data().has_arcs():
        raise RuntimeError("分岐カバレッジデータがありません")
    files = sorted(SOURCE.rglob("*.py"))
    if not files:
        raise RuntimeError("カバレッジ対象のソースファイルがありません")
    return [
        (path.relative_to(SOURCE).as_posix(), measured._analyze(str(path)).numbers.pc_covered)
        for path in files
    ]


def assert_module_floor(floor: float = FLOOR) -> None:
    short = [(name, percent) for name, percent in module_percents() if percent < floor]
    if short:
        detail = ", ".join(f"{name} {percent:.1f}%" for name, percent in short)
        raise SystemExit(f"カバレッジが {floor:.0f}% 未満のファイルがあります: {detail}")
