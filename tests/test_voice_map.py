"""声のサンプル分布図（配信者パネル）。合成の埋め込みと一時DBだけを使い、実データ・実音声には触れない。"""

from __future__ import annotations

import hashlib
import random

import numpy as np
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows import voice_profiles
from live_recorder_windows.database import speaker_profile_samples
from live_recorder_windows.voice_profiles import (
    BIAS_SHARE,
    MAP_MIN,
    MAP_SOURCES,
    RARE_K,
    RARE_MIN,
    sample_distribution,
)
from test_voice_profiles import _voice_env

DIM = 64


def _own(rng: random.Random, spread: float = 0.35) -> np.ndarray:
    vector = np.zeros(DIM, dtype=np.float32)
    vector[0] = 1.0
    for index in range(1, DIM):
        vector[index] = rng.gauss(0, spread / 8)
    return vector / np.linalg.norm(vector)


def _other(rng: random.Random) -> np.ndarray:
    vector = np.zeros(DIM, dtype=np.float32)
    vector[1] = 1.0
    for index in range(2, DIM):
        vector[index] = rng.gauss(0, 0.05)
    return vector / np.linalg.norm(vector)


def _make(count: int, *, sessions: int = 2, seed: int = 1, outliers: tuple[int, ...] = (), current: bool = True):
    rng = random.Random(seed)
    samples, vectors = [], {}
    for index in range(count):
        sample_id = f"s{index:03d}"
        samples.append({
            "id": sample_id, "session_id": f"rec{index % sessions}", "cue": index + 1, "speech_ms": 2000 + 100 * index,
            "current": current, "recorded_at": f"2026-12-0{1 + index % sessions}T10:00:00+00:00",
            "platform": "twitcasting", "account": "streamer-a",
        })
        vectors[sample_id] = _other(rng) if index in outliers else _own(rng)
    return samples, vectors


def _by_id(result):
    return {point["id"]: point for point in result["points"]}


def test_layout_is_deterministic_and_independent_of_sample_order():
    samples, vectors = _make(14, sessions=3, seed=5)
    first = sample_distribution(samples, vectors)
    again = sample_distribution(samples, vectors)
    assert first == again
    shuffled = list(samples)
    random.Random(9).shuffle(shuffled)
    other = sample_distribution(shuffled, vectors)
    for sample_id, point in _by_id(first).items():
        moved = _by_id(other)[sample_id]
        assert (moved["x"], moved["y"]) == pytest.approx((point["x"], point["y"]), abs=0.2)
        assert moved["rare"] == point["rare"] and moved["color"] == point["color"]
    # すべて viewBox の内側に収まり、中心は図の中央
    for point in first["points"]:
        assert 0 < point["x"] < first["width"] and 0 < point["y"] < first["height"]
    assert first["center"] == {"x": first["width"] / 2, "y": first["height"] / 2}


def test_layout_sign_is_fixed_by_the_largest_component():
    samples, vectors = _make(10, seed=3)
    flipped = {key: -value for key, value in vectors.items()}  # 符号を反転した入力でも同じ配置
    base, mirrored = sample_distribution(samples, vectors), sample_distribution(samples, flipped)
    for sample_id, point in _by_id(base).items():
        assert (_by_id(mirrored)[sample_id]["x"], _by_id(mirrored)[sample_id]["y"]) == pytest.approx(
            (point["x"], point["y"]), abs=0.2,
        )


def test_rare_flags_only_the_dissimilar_sample_by_a_relative_rule():
    samples, vectors = _make(16, seed=2, outliers=(7,))
    result = sample_distribution(samples, vectors)
    flagged = [point["id"] for point in result["points"] if point["rare"]]
    assert flagged == ["s007"] and result["rare"] == 1 and result["rare_judged"]
    points = _by_id(result)
    assert points["s007"]["loo_sim"] < min(p["loo_sim"] for sid, p in points.items() if sid != "s007")
    # 絶対の下限ではなく相対規則：全体の類似が低くても、ばらつきの範囲なら「珍しい声」にしない
    wide, wide_vectors = _make(16, seed=4)
    wide_vectors = {key: _own(random.Random(i), spread=0.8) for i, key in enumerate(wide_vectors)}
    wide_result = sample_distribution(wide, wide_vectors)
    assert max(p["loo_sim"] for p in wide_result["points"]) < 0.9 and min(p["loo_sim"] for p in points.values()) < 0.2
    assert wide_result["rare"] == 0
    assert RARE_K > 0


def test_rare_needs_enough_samples_and_ignores_two_dimensional_distance():
    samples, vectors = _make(RARE_MIN - 1, seed=2, outliers=(1,))
    result = sample_distribution(samples, vectors)
    assert result["state"] == "ok" and not result["rare_judged"] and result["rare"] == 0
    # leave-one-out は全体の重心から本人を除いて測る（自分を含めた重心より低く出る）
    full, full_vectors = _make(12, seed=8, outliers=(3,))
    out = _by_id(sample_distribution(full, full_vectors))
    assert out["s003"]["loo_sim"] < out["s003"]["center_sim"]


def test_source_shares_color_order_and_bias_warning():
    samples, vectors = _make(10, sessions=2, seed=6)
    for sample in samples[:5]:  # 6件:4件 = rec0 が 60% を占める
        sample["session_id"] = "rec0"
    samples[5]["session_id"] = "rec0"
    for sample in samples[6:]:
        sample["session_id"] = "rec1"
    result = sample_distribution(samples, vectors)
    first, second = result["sources"]
    assert (first["session_id"], first["count"], first["pct"], first["color"]) == ("rec0", 6, 60, 0)
    assert (second["session_id"], second["count"], second["pct"], second["color"]) == ("rec1", 4, 40, 1)
    assert result["bias"] == "dominant" and result["top_pct"] == 60
    assert sum(source["share"] for source in result["sources"]) == pytest.approx(1.0)
    # ちょうど50%は警告しない
    for sample in samples[5:6]:
        sample["session_id"] = "rec1"
    even = sample_distribution(samples[:], vectors)
    assert [source["count"] for source in even["sources"]] == [5, 5] and even["bias"] is None
    assert BIAS_SHARE == 0.5


def test_single_recording_is_called_out_and_extra_sources_are_grouped():
    samples, vectors = _make(10, sessions=1, seed=7)
    assert sample_distribution(samples, vectors)["bias"] == "single"
    many, many_vectors = _make(MAP_SOURCES + 3, sessions=MAP_SOURCES + 3, seed=7)
    result = sample_distribution(many, many_vectors)
    assert len(result["sources"]) == MAP_SOURCES
    assert result["other"]["recordings"] == 3 and result["other"]["count"] == 3
    assert [p["color"] for p in result["points"] if p["session_id"] not in {s["session_id"] for s in result["sources"]}] == [None] * 3
    assert result["bias"] is None


def test_too_few_current_samples_draw_nothing_and_stale_ones_stay_out():
    samples, vectors = _make(MAP_MIN - 1, seed=1)
    result = sample_distribution(samples, vectors)
    assert result["state"] == "few" and result["points"] == [] and result["sources"] == []
    none, none_vectors = _make(5, seed=1, current=False)
    stale = sample_distribution(none, none_vectors)
    assert stale["state"] == "none" and stale["stale"] == 5 and stale["current"] == 0
    # 旧モデルは点にせず件数だけ（特徴量が無くても落ちない）
    mixed, mixed_vectors = _make(8, seed=1)
    for sample in mixed[:3]:
        sample["current"] = False
        mixed_vectors.pop(sample["id"])
    result = sample_distribution(mixed, mixed_vectors)
    assert result["current"] == 5 and result["stale"] == 3 and len(result["points"]) == 5


def test_result_carries_no_feature_values():
    samples, vectors = _make(12, seed=1)
    text = repr(sample_distribution(samples, vectors))
    assert "embedding" not in text and "vector" not in text


def test_identical_vectors_do_not_break_the_layout():
    samples, _ = _make(6, seed=1)
    same = np.ones(DIM, dtype=np.float32)
    result = sample_distribution(samples, {sample["id"]: same for sample in samples})
    assert result["state"] == "ok" and result["rare"] == 0
    assert {(p["x"], p["y"]) for p in result["points"]} == {(result["width"] / 2, result["height"] / 2)}


# ---------------------------------------------------------------- パネルの描画

@pytest.fixture
def env(tmp_path, monkeypatch):
    yield from _voice_env(tmp_path, monkeypatch, 18263)


def _insert(engine, profile_id, vectors_sessions, *, model=None, version=None, first=0):
    with engine.begin() as connection:
        for index, (vector, session) in enumerate(vectors_sessions, start=first):
            blob = np.asarray(vector, dtype="<f4").tobytes()
            connection.execute(speaker_profile_samples.insert().values(
                id=f"{index:032x}", profile_id=profile_id, embedding=blob,
                embedding_sha256=hashlib.sha256(blob).hexdigest(),
                model_sha256=model or voice_profiles.MODEL_SHA256,
                feature_version=version or voice_profiles.FEATURE_VERSION,
                source_streamer_id=None, source_session_id=session, source_segment_id=f"{index:032x}",
                source_segment_no=1, source_cue=index + 1, source_start_ms=index * 4000,
                source_end_ms=index * 4000 + 3000, source_transcript_generation="0-0",
                effective_speech_ms=2500, overlap_ratio=0.0, verified_at="2026-12-10T00:00:00+00:00",
            ))


def test_panel_draws_map_badges_band_and_notes_without_features(env):
    service, engine, streamer_id, _generation, _worker = env
    profile_id = service.voices.create("配信者A", streamer_id)
    rng = random.Random(11)
    rows = [(_own(rng), "a" * 32 if index < 7 else "c" * 32) for index in range(12)]
    rows[4] = (_other(rng), "a" * 32)
    _insert(engine, profile_id, rows)
    _insert(engine, profile_id, [(_own(rng), "d" * 32)], model="old-model", first=100)
    client = TestClient(service.app, base_url="http://127.0.0.1:18263")
    for url in (f"/streamers/profiles/{profile_id}", f"/partials/streamers/profiles/{profile_id}/panel"):
        text = client.get(url).text
        assert "声のサンプルの分布" in text and "照合に使える 12件" in text and "12 / 10件" not in text
        # 旧モデルの件数は声のプロファイルの行だけに出し、分布図のバッジには重ねない（2026-12-16）
        assert text.count("旧モデル 1件") == 1 and "偏り：1本の録画が58%" in text and "珍しい声 1件" in text
        assert text.count('class="vm-pt ') == 12 and text.count("is-rare") == 1
        assert 'class="vm-ring"' in text
        # 旧モデルは状態の下の1行（印・「図と照合には使いません」・取り直す）で示し、図の注記の行は置かない（2026-12-15）
        assert "図と照合には使いません" in text and ">取り直す<" in text and "旧モデルの1件は図にありません" not in text
        # 画面からは限界の説明を外した（設計文書に残す）：説明文の枠と注記の段落は出さない
        assert "混ざっていないことは保証しません" not in text and "位置は声の似かたを平面に近づけた近似" not in text
        assert "取り違えや他人の声の判定ではありません" not in text and "旧モデルのサンプルは図に含めません" not in text
        assert 'role="img" aria-label="' in text and "中心との類似" in text and "珍しい声（ほかのサンプルの重心との類似" in text
        assert "他人の声" not in text.replace("取り違えや他人の声の判定ではありません", "")
        # 取り違えの警告に見せない：図のカードに赤系のクラスや「要確認」を出さない
        card = text.split('class="card voice-map"')[1].split("</section>")[0]
        assert "要確認" not in card and "pill err" not in card and "vm-review" not in card and "vm-dia" not in card
        assert "pill neutral" in card and "vm-rare-note" not in card
        # 凡例の「珍しい声」に、印が消える条件をツールチップとアクセス可能な説明の両方で付ける
        assert text.count("似た発話を登録すると印は消えます。") == 2
        assert 'title="似た発話を登録すると印は消えます。"' in card and 'class="sr-only">。似た発話を登録すると印は消えます。' in card
        assert "embedding" not in text


def test_panel_for_few_or_stale_samples_and_without_samples(env):
    service, engine, streamer_id, _generation, _worker = env
    profile_id = service.voices.create("配信者A", streamer_id)
    client = TestClient(service.app, base_url="http://127.0.0.1:18263")
    empty = client.get(f"/partials/streamers/profiles/{profile_id}/panel").text
    assert "声のサンプルの分布" not in empty  # サンプルが無いときは区画を出さない
    rng = random.Random(3)
    _insert(engine, profile_id, [(_own(rng), "a" * 32), (_own(rng), "a" * 32)])
    few = client.get(f"/partials/streamers/profiles/{profile_id}/panel").text
    assert "（いま2件）" in few and "<svg class=\"vm-svg\"" not in few
    one = f"/partials/streamers/profiles/{profile_id}/panel"
    _insert(engine, profile_id, [(_own(rng), "a" * 32) for _ in range(6)][:0])
    with engine.begin() as connection:
        connection.execute(sa.update(speaker_profile_samples).values(model_sha256="old"))
    stale = client.get(one).text
    assert "珍しい声" not in stale  # 印が0件のときはバッジも説明も出さない
    assert stale.count("旧モデル 2件") == 1 and "照合に使える 0 / 10件" in stale


def test_panel_hides_the_rare_mark_when_there_is_none(env):
    service, engine, streamer_id, _generation, _worker = env
    profile_id = service.voices.create("配信者A", streamer_id)
    rng = random.Random(5)
    _insert(engine, profile_id, [(_own(rng), "a" * 32 if index % 2 else "c" * 32) for index in range(10)])
    client = TestClient(service.app, base_url="http://127.0.0.1:18263")
    text = client.get(f"/partials/streamers/profiles/{profile_id}/panel").text
    card = text.split('class="card voice-map"')[1].split("</section>")[0]
    assert 'class="vm-pt ' in card and "珍しい声" not in card and "要確認" not in card and "is-rare" not in card
    assert "pill neutral" not in card and "vm-ring" not in card
    assert "偏り" not in card and "ほかの録画の発話も登録すると偏りが減ります" not in card  # 5件ずつで偏りなし

def _card(client, profile_id) -> str:
    text = client.get(f"/partials/streamers/profiles/{profile_id}/panel").text
    return text.split('class="card voice-map"')[1].split("</section>")[0]


def test_usable_badge_depends_on_count_and_stale_samples(env):
    service, engine, streamer_id, _generation, _worker = env
    profile_id = service.voices.create("配信者A", streamer_id)
    rng = random.Random(7)
    client = TestClient(service.app, base_url="http://127.0.0.1:18263")
    sessions = ["a" * 32, "c" * 32]
    # 10件未満：不足を示す「n / 10件」
    _insert(engine, profile_id, [(_own(rng), sessions[i % 2]) for i in range(9)])
    card = _card(client, profile_id)
    assert "照合に使える 9 / 10件" in card and "旧モデル" not in card
    # 10件以上で旧モデルなし：統計の件数と重なるのでバッジを出さない
    _insert(engine, profile_id, [(_own(rng), sessions[0])], first=9)
    card = _card(client, profile_id)
    assert "照合に使える" not in card and "旧モデルの" not in card
    # 10件以上で旧モデルあり：「n件」（/ 10なし）のバッジ。旧モデルの件数は声のプロファイルの行が示すので、
    # 分布図にはバッジも注記の行も置かない（2026-12-16）
    _insert(engine, profile_id, [(_own(rng), sessions[1]) for _ in range(2)], model="old-model", first=100)
    card = _card(client, profile_id)
    assert "照合に使える 10件" in card and "/ 10件" not in card
    assert "旧モデル" not in card and "旧モデルの2件は図にありません" not in card
    assert client.get(f"/partials/streamers/profiles/{profile_id}/panel").text.count("旧モデル 2件") == 1
    # 偏りが出ると、短い1行だけを控えめな体裁で出す（旧い長文と警告色の枠は出さない）
    _insert(engine, profile_id, [(_own(rng), sessions[0]) for _ in range(6)], first=200)
    card = _card(client, profile_id)
    assert "偏り：1本の録画が" in card and '<p class="sub muted">ほかの録画の発話も登録すると偏りが減ります</p>' in card
    for gone in ("vm-warn", "録画条件に強く引っ張られます", "声のパターンを広く覆えます", "同じ録画の中では声が似やすく"):
        assert gone not in card
    # 削除した説明・注記は出さない
    for gone in ("位置は声の似かたを平面に近づけた近似", "保証しません", "旧モデルのサンプルは図に含めません", "vm-note", "vm-rare-note"):
        assert gone not in card
