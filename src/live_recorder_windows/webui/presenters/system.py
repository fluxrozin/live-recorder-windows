"""システム（UI§11.6）：上に4つの使用量、取得の健全性と字幕の処理、下に保守（保存先・照合・移行・バックアップ・構成）。
値は web.py の読取（system_model・backup_model・capacity・診断）のまま。ここは画面の並びに合わせて束ねるだけにする。"""

from __future__ import annotations

import asyncio

from ...web import health_services

RECONCILE_STATE = {"running": "実行中", "completed": "完了", "partial": "一部のみ確認", "failed": "失敗", "cancelled": "取消済み"}
MIGRATION_STATE = {"running": "実行中", "completed": "完了", "cancelled": "中止", "failed": "失敗"}
UNCONFIRMED = {"changed": "処理中・照合中に変更", "offline": "ドライブ未接続", "source_unknown": "字幕の元データを確認できません", "unknown": "読取・所有情報を確認できません"}
ISSUES = {"outside_root": "管理範囲外", "missing": "不在", "identity_mismatch": "実体が不一致", "size_mismatch": "サイズが不一致",
          "content_mismatch": "SRTの内容がDBと不一致", "orphan_temp": "残存する一時ファイル", "unregistered": "未登録ファイル"}
RETENTION_HELD = {"disk_usage_unavailable": "保存先の容量を確認できないため保留しています",
                  "capacity_not_released": "削除可能なアーカイブだけでは容量不足を解消できません",
                  "restore_pending": "未完了の復元処理があるため保留しています"}
DIAG = {"ok": "正常", "partial": "一部要確認", "unavailable": "確認できません", "target_mismatch": "対象が一致しません"}


def meters(web, resources, capacity) -> list[dict]:
    """CPU・GPU（メモリを添える）・メモリ・保存先の空きの4つ。GPU を使わない設定では GPU を出さない。"""
    gauges = {g.key: g for g in resources.gauges}
    out = []

    def gauge(key, label, value, unit="%", note="", over=False, mark=None):
        out.append({"key": key, "label": label, "value": value, "unit": unit, "note": note, "over": over, "mark": mark})

    cpu = gauges.get("cpu")
    gauge("cpu", "CPU", cpu.percent if cpu else None)
    gpu, vram = gauges.get("gpu"), gauges.get("gpu-memory")
    if gpu:
        note = f"{web.size(vram.used)} / {web.size(vram.total)}" if vram and vram.used is not None else ""
        gauge("gpu", "GPU", gpu.percent, note=note, over=bool(gpu.over_mark or (vram and vram.over_mark)), mark=gpu.mark)
    ram = gauges.get("ram")
    gauge("ram", "メモリ", ram.percent if ram else None, note=f"{web.size(ram.used)} / {web.size(ram.total)}" if ram and ram.used is not None else "")
    free, floor = capacity["free"], capacity["min_free"] * 1073741824
    free_pct = None if not capacity["managed"] and free is None else (None if free is None else max(0, 100 - (capacity["percent"] or 0)))
    out.append({"key": "disk", "label": "保存先の空き", "value": web.size(free) if free is not None else None, "unit": "",
                "note": f"最低 {capacity['min_free']} GiB", "over": free is not None and free < floor, "mark": None, "bar": free_pct})
    for m in out:
        m.setdefault("bar", m["value"] if isinstance(m["value"], int) else None)
    return out


async def overview(web) -> dict:
    service = web.service
    diag, resources, summary = await asyncio.gather(
        web.diagnostic_snapshot(), asyncio.to_thread(web._resource_sample), web.dashboard_diagnostics(),
    )
    sys = await asyncio.to_thread(web.system_model)
    capacity = await asyncio.to_thread(web.capacity)
    backup = await asyncio.to_thread(web.backup_model)
    migration_pending = await asyncio.to_thread(service.migrator.pending)
    ext_models = [m for m in sys["models"] if m.get("purpose") == "extended_ass"]
    return {
        "sys": sys, "cap": capacity, "summary": summary, "diag": diag,
        "meters": meters(web, resources, capacity),
        "health": health_services(sys["health"], sys["monitor"]),
        "failures": list(web.recorder.failures),
        "reconcile": service.reconciler.latest(), "migration": service.migrator.latest(), "migration_pending": migration_pending,
        "backup": backup, "port": web.settings["server"]["web_port"],
        "ext_ready": sum(1 for m in ext_models if m.get("state") == "ready"), "ext_total": len(ext_models),
        "labels": {"reconcile": RECONCILE_STATE, "migration": MIGRATION_STATE, "unconfirmed": UNCONFIRMED, "issues": ISSUES,
                   "retention": RETENTION_HELD, "diag": DIAG},
    }


async def meters_only(web) -> list[dict]:
    resources = await asyncio.to_thread(web._resource_sample)
    return meters(web, resources, await asyncio.to_thread(web.capacity))
