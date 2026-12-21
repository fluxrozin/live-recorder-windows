"""正本文書に制御文字（誤ったエスケープ等）が混入していないこと。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_canonical_documents_have_no_control_characters():
    files = [*(ROOT / "docs").glob("*.md"), *(ROOT / "prompts").glob("*.md"), ROOT / "AGENTS.md"]
    assert files
    bad = {}
    for path in files:
        data = path.read_bytes()
        count = sum(1 for byte in data if (byte < 32 and byte not in (9, 10, 13)) or byte == 127)
        if count:
            bad[path.name] = count
    assert bad == {}, bad