"""Unify standard ASS and extended ASS columns into a single ASS artifact per segment."""

import json

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

_OLD_EXTENDED_COLUMNS = (
    "extended_ass_path",
    "extended_ass_volume_id",
    "extended_ass_file_id",
    "extended_ass_published_kind",
    "extended_ass_published_at",
    "extended_ass_published_snapshot_json",
    "extended_ass_needs_regen",
    "extended_ass_state",
    "extended_ass_attempt_id",
    "extended_ass_error",
    "extended_ass_duration_ms",
    "extended_ass_attempt_snapshot_json",
    "extended_ass_allow_partial_overwrite",
    "extended_ass_updated_at",
)


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = {column["name"] for column in inspector.get_columns("segments")}

    new_columns = (
        sa.Column("ass_kind", sa.String),
        sa.Column("ass_published_snapshot_json", sa.Text),
        sa.Column("ass_attempt_kind", sa.String),
        sa.Column("ass_attempt_id", sa.String),
        sa.Column("ass_duration_ms", sa.Integer),
        sa.Column("ass_attempt_snapshot_json", sa.Text),
        sa.Column("ass_allow_partial_overwrite", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    for column in new_columns:
        if column.name not in existing:
            op.add_column("segments", column)

    if "extended_ass_path" in existing:
        # 列を上書き・削除する前に、旧標準ASS（`_normal.ass` 等）の所有情報を残す。ファイルはここでは動かさず、
        # 起動後の字幕照合が所有・世代を確かめて片付ける（media_ops.settle_legacy_ass）。
        leftovers = bind.execute(sa.text("""
            SELECT id, ass_path, ass_volume_id, ass_file_id FROM segments
            WHERE ass_path IS NOT NULL AND ass_volume_id IS NOT NULL AND ass_file_id IS NOT NULL
              AND ((extended_ass_path IS NOT NULL AND extended_ass_path != ass_path)
                   OR EXISTS (SELECT 1 FROM app_state WHERE key = 'ass_layout:' || segments.id))
        """)).all()
        for segment_id, path, volume_id, file_id in leftovers:
            bind.execute(
                sa.text("INSERT OR REPLACE INTO app_state(key, value) VALUES (:k, :v)"),
                {"k": f"ass_legacy:{segment_id}", "v": json.dumps([path, volume_id, file_id])},
            )

        # 公開済み拡張ASSがある区間は、拡張ASSを単一ASS成果物へ昇格する
        bind.execute(sa.text("""
            UPDATE segments SET
                ass_kind = 'extended',
                ass_path = extended_ass_path,
                ass_volume_id = extended_ass_volume_id,
                ass_file_id = extended_ass_file_id,
                ass_partial = CASE WHEN extended_ass_published_kind = 'partial' THEN 1 ELSE 0 END,
                ass_omitted_comments = 0,
                ass_last_good_path = extended_ass_path,
                ass_last_good_at = extended_ass_published_at,
                ass_published_snapshot_json = extended_ass_published_snapshot_json,
                ass_needs_regen = COALESCE(extended_ass_needs_regen, 0),
                ass_state = CASE
                    WHEN extended_ass_state IS NOT NULL AND extended_ass_state != 'none' THEN extended_ass_state
                    WHEN extended_ass_published_kind = 'partial' THEN 'partial'
                    ELSE 'completed'
                END,
                ass_attempt_kind = 'extended',
                ass_attempt_id = extended_ass_attempt_id,
                ass_error = extended_ass_error,
                ass_duration_ms = extended_ass_duration_ms,
                ass_attempt_snapshot_json = extended_ass_attempt_snapshot_json,
                ass_allow_partial_overwrite = COALESCE(extended_ass_allow_partial_overwrite, 0),
                ass_updated_at = COALESCE(extended_ass_updated_at, extended_ass_published_at, ass_updated_at)
            WHERE extended_ass_path IS NOT NULL
        """))

        # 拡張ASS未公開だが標準ASSがある区間は ass_kind='standard'
        bind.execute(sa.text("""
            UPDATE segments SET
                ass_kind = 'standard'
            WHERE extended_ass_path IS NULL AND ass_path IS NOT NULL
        """))

        # 拡張ASS未公開だが拡張ASSの試行状態が残っている区間は試行情報を引き継ぐ
        bind.execute(sa.text("""
            UPDATE segments SET
                ass_attempt_kind = 'extended',
                ass_state = extended_ass_state,
                ass_attempt_id = extended_ass_attempt_id,
                ass_error = extended_ass_error,
                ass_duration_ms = extended_ass_duration_ms,
                ass_attempt_snapshot_json = extended_ass_attempt_snapshot_json,
                ass_allow_partial_overwrite = COALESCE(extended_ass_allow_partial_overwrite, 0),
                ass_updated_at = COALESCE(extended_ass_updated_at, ass_updated_at)
            WHERE extended_ass_path IS NULL
              AND extended_ass_state IS NOT NULL
              AND extended_ass_state != 'none'
        """))

        bind.execute(sa.text("""
            UPDATE segments SET
                ass_attempt_kind = 'standard'
            WHERE ass_attempt_kind IS NULL AND ass_state IS NOT NULL
        """))

        indexes = {idx["name"] for idx in inspector.get_indexes("segments")}
        if "ix_segments_extended_ass_path" in indexes:
            op.drop_index("ix_segments_extended_ass_path", table_name="segments")

        for col_name in _OLD_EXTENDED_COLUMNS:
            if col_name in existing:
                op.drop_column("segments", col_name)

    # 名前の入れ替え記録（ass_layout:）は、起動後に整え直すまで残す。extended_ass の置換記録は ass へ寄せる
    rows = bind.execute(
        sa.text("SELECT key, value FROM app_state WHERE key LIKE :pat"),
        {"pat": "subtitle_replace:%:extended_ass"},
    ).all()
    for key, value in rows:
        new_key = key[: -len(":extended_ass")] + ":ass"
        exists = bind.execute(sa.text("SELECT 1 FROM app_state WHERE key = :k"), {"k": new_key}).first()
        if not exists:
            bind.execute(sa.text("UPDATE app_state SET key = :new_k WHERE key = :old_k"), {"new_k": new_key, "old_k": key})
        else:
            bind.execute(sa.text("DELETE FROM app_state WHERE key = :old_k"), {"old_k": key})
