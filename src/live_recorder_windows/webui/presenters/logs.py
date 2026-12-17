"""ログ（UI§11.6 ログ・§11.4 録画のログ。I-4：右に選んだ行の詳細）。読取と検証（不正なら 422）は web._logs_model のまま。"""

from __future__ import annotations

import re

LEVEL_LABEL = {"CRITICAL": "重大", "ERROR": "エラー", "WARNING": "警告", "INFO": "情報", "DEBUG": "デバッグ"}
LEVEL_TONE = {"CRITICAL": "err", "ERROR": "err", "WARNING": "warn"}
SESSION_IN_TEXT = re.compile(r"(?<![0-9a-f])([0-9a-f]{32})(?![0-9a-f])")


async def model(web, request, session: str | None = None) -> dict:
    m = await web._logs_model(request, session=session)
    for e in m["entries"]:
        e["tone"] = LEVEL_TONE.get(e["level"], "idle")
        e["level_label"] = LEVEL_LABEL.get(e["level"], e["level"])
        found = None if m["session"] else SESSION_IN_TEXT.search(e.get("message") or "")
        e["sid"] = found.group(1) if found else ""
    m["params"] = {"origin": m["origin"], "level": m["level"], "q": m["q"], "source": m["source"],
                   "date_from": m["date_from"], "date_to": m["date_to"]}
    m["level_tabs"] = [("", "すべて")] + [(lv, LEVEL_LABEL.get(lv, lv)) for lv in reversed(m["levels"]) if lv != "CRITICAL"]
    m["filtered"] = any(m["params"].values())
    m["extra"] = (1 if m["source"] else 0) + (1 if m["date_from"] or m["date_to"] else 0)
    return m
