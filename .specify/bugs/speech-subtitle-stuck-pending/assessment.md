# Bug Assessment: 音声字幕が「待機中」のまま開始されない問題および CUDA 推論時の `cublas64_12.dll` 読込失敗

- **Slug**: speech-subtitle-stuck-pending
- **Created**: 2026-11-27
- **Source**: pasted text (with loopback URLs — auto-refused per URL Trust Policy)
- **Verdict**: valid
- **Severity**: high

## URL Trust Policy Record

| Verbatim URL | Parsed Host | Policy Branch |
|--------------|-------------|---------------|
| `http://127.0.0.1:8082/recordings/e4faa80a718545a39ea33ed4243232f5` | `127.0.0.1` | `auto-refused: loopback host 127.0.0.1` |
| `http://127.0.0.1:8082/recordings/6ae913f139684cfab0678a1cd78dd2fd` | `127.0.0.1` | `auto-refused: loopback host 127.0.0.1` |
| `http://127.0.0.1:8082/recordings/151fad4168c2414a8238ada72ee53ce0` | `127.0.0.1` | `auto-refused: loopback host 127.0.0.1` |
| `http://127.0.0.1:8082/recordings/43be5dfa41dd4db198fb1409b24734b1` | `127.0.0.1` | `auto-refused: loopback host 127.0.0.1` |

## Report (verbatim or summarized)

> 音声字幕が「待機中」のまま処理が始まらない。
>
> - `配信者C` s1（TikTok · 11/27 14:52:00 · 00:02:12）: 音声SRT `待機中` / 統合ASS `待機中` / モデル・デバイス `— / —`
> - `配信者D` s1（ツイキャス · 11/27 12:19:36 · 00:08:11）: 音声SRT `✕失敗 FAILED: transcription error: Library cublas64_12.dll is not found or cannot be loaded` / 統合ASS `部分結果：音声(failed)なし` / `large-v3 / cuda`
> - `配信者E` s1・`配信者A` s1: 音声SRT `保留 モデル large-v3 が未取得です`（モデル取得前の履歴）

## Symptom

1. 確定済み録画区間（`配信者C` s1）の音声SRT・統合ASSが「待機中（`pending`）」のまま長時間経過しても処理が開始されず、画面から「音声再生成」で再投入することもできない。
2. また、実際に CUDA 推論が開始された区間（`配信者D` s1）では、`nvidia-cublas-cu12` が `.venv` 内に導入済みであるにもかかわらず `FAILED: transcription error: Library cublas64_12.dll is not found or cannot be loaded` で失敗する。

## Reproduction

1. **CUDA `cublas64_12.dll` 読込失敗（ローカルで確定再現済み）**:
   1. `.venv\Scripts\python.exe -I` で `live_recorder_windows.speech_worker._register_cuda_dlls()` を実行する（`nvidia/cublas/bin/cublas64_12.dll` は存在し `os.add_dll_directory()` で登録される）。
   2. 続けて Win32 `LoadLibraryW("cublas64_12.dll")`（`ctranslate2` が内部で使用する標準 DLL 検索）を呼ぶと、`None`（Win32 error `126: ERROR_MOD_NOT_FOUND`）で失敗する。
   3. 同じディレクトリを `os.environ["PATH"]` の先頭へ追加した直後に `LoadLibraryW("cublas64_12.dll")` を呼ぶと正常にロードされる。
2. **「待機中（`pending`）」滞留**:
   1. 録画区間が `finalize_segment_media()` で `state="valid", speech_state="pending", ass_state="pending"` に確定する。
   2. セッション未収束（`sessions.ended_at IS NULL`）のまま滞留しているか、キュー投入漏れ／`_worker()` での無音例外握り潰し等により DB 上 `speech_state="pending"` のまま `SubtitlePipeline._queued` に存在しない状態になる。
   3. この状態になると、`recover_pending()` は起動時 1 回しか走らないため自動再開されず、UI の「音声再生成」も `request_speech_regen()` が `speech_state in {"pending", "running"}` を一律拒否（409）するため手動でも開始できない。

- [NEEDS CLARIFICATION: `配信者C` のセッション `e4faa80a718545a39ea33ed4243232f5` が録画履歴画面で「終了済み（`ended_at` あり）」になっているか、それとも録画中・収束待ちのまま残っているか]

## Suspected Code Paths

- `src/live_recorder_windows/subtitles.py:295-315` — `SubtitlePipeline._worker()` が `except Exception: pass` で例外を無音で握り潰しており、例外発生時はログも残らず `self._queued` から削除されて `speech_state="pending"` のまま取り残される。また `self._queue.get()` を無限ブロックしており、起動後に発生した未投入 `pending`（収束済みセッション）を再検出する仕組みがない。
- `src/live_recorder_windows/subtitles.py:650-661` — `request_speech_regen()` が `seg.speech_state in {"pending", "running"}` を一律で `RuntimeError("この区間はすでに待機中または処理中です")` として拒否するため、キューから漏れた孤立 `pending` 区間を利用者が「音声再生成」で起動できない。
- `src/live_recorder_windows/subtitles.py:663-675` — `retry_failed_speech()` も `speech_state.in_(["failed", "blocked"])` のみ対象とし、キュー未投入の孤立 `pending` を再投入しない。
- `src/live_recorder_windows/subtitles.py:376-384, 686-702` — `list_segments()` は `sessions.ended_at` を見ずに `state == "valid"` の区間を「待機中」として `/speech` に表示する一方、`run_speech_for_segment()` は `sess.ended_at is None` の場合に何もせず `pending` を返してキューから破棄する。
- `src/live_recorder_windows/speech_worker.py:14-30` — `_register_cuda_dlls()` が Windows の `os.add_dll_directory()` のみを呼び、`os.environ["PATH"]` へ `nvidia/{cublas,cudnn,cuda_nvrtc}/bin` を追加していない。隔離子プロセスは `child_environment()`（`.venv` を含まない `PATH`）で起動されるため、`ctranslate2` の Win32 `LoadLibraryA("cublas64_12.dll")` が Error 126 で失敗する。

## Root Cause Hypothesis

本事象は以下の 2 つの独立した不具合によるものである（confidence: high）。

1. **「待機中」滞留と手動回復不能（confidence: high）**: `SubtitlePipeline` は起動時 1 回の `recover_pending()` と `on_converged` コールバックのみに依存しており、`_worker()` の例外を `except Exception: pass` で無音破棄するうえ、キュー未投入で DB 上だけ `speech_state="pending"` に残った区間を定期再検出しない。さらに `request_speech_regen()` が `self._queued` や実行中状態を確認せず DB の `speech_state == "pending"` だけで拒否するため、一度キューから漏れた `pending` 区間は再起動しない限り永久に「待機中」のまま動かせない。
2. **CUDA `cublas64_12.dll` 読込失敗（confidence: high — ローカル実機で再現確認済み）**: `speech_worker.py` の `_register_cuda_dlls()` が `os.add_dll_directory()` のみを使用しているため、`ctranslate2` が内部で呼ぶ標準 Win32 `LoadLibrary` が `.venv\Lib\site-packages\nvidia\cublas\bin\cublas64_12.dll` を見つけられず Error 126 で失敗する。`PATH` への先頭追加で即座にロード可能になることをローカルで実証済み。

## Proposed Remediation

**Preferred**: 以下の 2 領域を最小限の変更で修正する。

1. **`SubtitlePipeline` の孤立 `pending` 自動回復・ログ可視化・手動再投入許容（`src/live_recorder_windows/subtitles.py`）**:
   - `_worker()` で `except Exception:` を無音破棄せず `logger.exception("subtitle pipeline worker error kind=%s seg_id=%s", kind, seg_id)` を出力する。
   - `_worker()` の `self._queue.get(timeout=5.0)` でタイムアウト時に `self.recover_pending()` を呼ぶ（ただし `running` を誤って二重投入しないよう、現在実行中の `self._active` は除外し、収束済みセッション `sessions.ended_at IS NOT NULL` の未キュー `pending` のみを自動投入する。起動時の `recover_pending()` は従来通り `pending`/`running` を復旧する）。
   - `request_speech_regen(seg_id)` で `seg.speech_state == "pending"` であっても `("speech", seg_id)` が `self._queued` に無く実行中でもない場合（かつセッション収束済みの場合）は、拒否せずそのままキューへ投入して開始できるようにする（セッション未収束なら「録画セッションの収束待ちのため開始できません」等の明確な理由を返す）。
2. **Windows CUDA DLL の `PATH` 登録追加（`src/live_recorder_windows/speech_worker.py`）**:
   - `_register_cuda_dlls()` で検出した `nvidia/{cublas,cudnn,cuda_nvrtc}/{bin,lib}` ディレクトリを、既存の `os.add_dll_directory()` に加えて `os.environ["PATH"]` の先頭へ重複なく追加する。これにより隔離子プロセス内の `ctranslate2` が `cublas64_12.dll` / `cudnn64_9.dll` / `nvrtc64_120_0.dll` を確実にロードできるようにする。

**Alternatives**:
- `subtitles.py` の子プロセス起動時（`child_environment()`）に親プロセス側で `PATH` へ `nvidia/*/bin` を混ぜる案もあるが、`speech_worker.py` 内で閉じる方が `child_environment()` の最小環境分離を保てるため Preferred 案が優れる。

**Files likely to change**:
- `src/live_recorder_windows/subtitles.py`
- `src/live_recorder_windows/speech_worker.py`
- `tests/test_m5_daily.py` / `tests/test_review_fixes.py`

**Tests to add or update**:
- 収束済みセッションの区間が DB 上 `speech_state="pending"` かつキュー未投入のとき、`SubtitlePipeline` のワーカーループが自動検出して処理すること、および `request_speech_regen()` が孤立 `pending` を拒否せず再投入できることの単体テスト。
- `_worker()` で例外が発生してもワーカーが停止せずログ出力されることの確認テスト。
- Windows 環境で `_register_cuda_dlls()` が `os.environ["PATH"]` に `nvidia/cublas/bin` を追加し、`LoadLibraryW("cublas64_12.dll")` が成功することの検証テスト。

## Risks & Considerations

- **二重実行防止**: `_worker()` の定期 `recover_pending()` 呼び出しで、現在実行中のセグメント（`speech_state="running"` かつワーカーが処理中）を再投入しないよう、起動時復旧（`include_running=True`）と稼働中スイープ（`include_running=False`）を明確に分けること。
- **未収束セッション保護**: `sessions.ended_at IS NULL`（録画継続中）の区間に対して音声推論や ASS 生成を先行実行しない制約（要求§7.8）は維持する。
- **CUDA 環境依存**: `nvidia-cublas-cu12` / `nvidia-cudnn-cu12` は `pyproject.toml` に固定済みだが、`PATH` 追加時は既存の `PATH` を壊さず重複排除して先頭追加する。

## Open Questions

- [NEEDS CLARIFICATION: `配信者C` の録画セッション（`e4faa80a718545a39ea33ed4243232f5`）は録画履歴一覧に「確定済み」として表示されているか、それともダッシュボードの録画中に残っているか？]
