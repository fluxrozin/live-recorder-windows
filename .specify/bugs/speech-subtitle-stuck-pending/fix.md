# Bug Fix: 音声字幕の孤立「待機中」自動回復・手動再投入許容および Windows CUDA DLL の `PATH` 登録

- **Slug**: speech-subtitle-stuck-pending
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

収束済みセッションの確定区間が DB 上 `speech_state="pending"` のままキュー未投入となって「待機中」で滞留し、「音声再生成」からも開始できなかった問題を解消した。あわせて、Windows 環境の `speech_worker.py` で `ctranslate2` が `cublas64_12.dll` を解決できるよう `nvidia/{cublas,cudnn,cuda_nvrtc}/bin` を `os.environ["PATH"]` の先頭へ追加した。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `src/live_recorder_windows/subtitles.py` | modified | `_worker()` の `except Exception: pass` を `logger.exception` へ変更し、`queue.get(timeout=5.0)` タイムアウト時に `recover_pending(include_running=False)` で収束済みセッションの孤立 `pending` を自動投入（`speech_state == "running"` 中の ASS 先行投入も抑止）。`request_speech_regen()` でキュー未投入の孤立 `pending` の再投入を許可し、`retry_failed_speech()` も孤立 `pending` を回収するよう修正 |
| `src/live_recorder_windows/speech_worker.py` | modified | `_register_cuda_dlls()` で検出した `nvidia/{cublas,cudnn,cuda_nvrtc}/{bin,lib}` を `os.add_dll_directory()` に加えて `os.environ["PATH"]` の先頭へ重複なく追加し、Win32 `LoadLibraryA/W` で `cublas64_12.dll` 等を確実にロード可能にした |
| `tests/test_m5_daily.py` | added test | `test_speech_stranded_pending_recovery_and_cuda_dll_path` を追加 |

## Diff Highlights

- `src/live_recorder_windows/speech_worker.py` (`_register_cuda_dlls`):
  - `os.add_dll_directory()` のみでは `ctranslate2` の `LoadLibraryA("cublas64_12.dll")` が Error 126 で失敗するため、検出ディレクトリを `os.environ["PATH"]` 先頭へ追加。
- `src/live_recorder_windows/subtitles.py` (`_worker`, `recover_pending`, `request_speech_regen`):
  - `_worker()` が 5 秒間隔で収束済みセッションの孤立 `pending` を自動検出し、例外は `logger.exception` へ出力。
  - `request_speech_regen()` はセッション未収束時は明示エラー、実行中・キュー投入済み時は 409、キュー未投入の孤立 `pending` はそのまま再投入を受理。

## Tests Added or Updated

- `tests/test_m5_daily.py::test_speech_stranded_pending_recovery_and_cuda_dll_path` — Windows 環境で `_register_cuda_dlls()` 後に `PATH` へ `nvidia/cublas/bin` が追加され `LoadLibraryW("cublas64_12.dll")` が成功すること、未収束セッションの `request_speech_regen` 拒否、孤立 `pending` の `request_speech_regen` 受理＋重複拒否、および `recover_pending(include_running=False)` が `running` 区間の音声・ASS を二重投入せず孤立 `pending` のみ再投入することを検証。

## Local Verification

- Commands run:
  - `.venv\Scripts\pytest.exe tests/test_m5_daily.py tests/test_review_fixes.py -v && .venv\Scripts\ruff.exe check src tests` → `15 passed in 9.19s` / `All checks passed!`
- Manual checks: `.venv\Scripts\python.exe -I` で修正前は `LoadLibraryW("cublas64_12.dll")` が Error 126 で失敗し、修正後は成功することを確認。

## Deviations from Assessment

- 実機再起動後の検証で `配信者C` の自動起動および CUDA 推論（`large-v3 / cuda`, 9 秒）が成功した直後、Windows 既定の `cp932` エンコーディングで `speech_worker.py` が `sys.stdout.write(json.dumps(..., ensure_ascii=False))` を出力したため親側 `out.decode("utf-8")` で `'utf-8' codec can't decode byte 0x96` エラーが発生した。これを解消するため、`speech_worker.py` で `sys.stdout.buffer.write(...encode("utf-8"))` による明示的 UTF-8 バイナリ出力と `sys.stderr.reconfigure(encoding="utf-8", errors="replace")` を行い、`subtitles.py` の子プロセス起動にも `-X utf8` を追加し、`test_speech_stranded_pending_recovery_and_cuda_dll_path` へ日本語 UTF-8 サブプロセス往復テストを追加した。

## Follow-ups

- バックエンドを再起動後、`/speech` 画面で `配信者C`（待機中）および `配信者D`（失敗 → 音声再生成）が CUDA で正常に文字起こし・ASS 生成されることを確認する。
- `/speckit-bug-test slug=speech-subtitle-stuck-pending` を実行して検証レポートを作成する。
