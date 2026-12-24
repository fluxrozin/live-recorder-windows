import logging
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from .files import checked_local_path

logger = logging.getLogger(__name__)

SCHEMA_REVISION = "0017"
KNOWN_PRIOR_REVISIONS = {"0001", "0002", "0003", "0004", "0005", "0006", "0007", "0008", "0009", "0010", "0011", "0012", "0013", "0014", "0015", "0016"}

# 外部動画（利用者が取り込んだ過去の動画）の由来と保存方式。
EXTERNAL_ORIGIN = "external"
EXTERNAL_PLATFORMS = ("twitcasting", "tiktok", "instagram")
STORAGE_MANAGED = "managed"
STORAGE_REFERENCE = "reference"

metadata = sa.MetaData()

app_state = sa.Table(
    "app_state", metadata,
    sa.Column("key", sa.String, primary_key=True),
    sa.Column("value", sa.String, nullable=False),
)

# 配信者（サービス横断の人物単位）と、人が確認した本人の声の特徴量。音声は保存しない（拡張ASS仕様）。
speaker_profiles = sa.Table(
    "speaker_profiles", metadata,
    sa.Column("id", sa.String, primary_key=True),
    sa.Column("name", sa.String, nullable=False),
    sa.Column("version", sa.Integer, nullable=False, server_default="1"),
    sa.Column("created_at", sa.String, nullable=False),
    sa.Column("updated_at", sa.String, nullable=False),
)

speaker_profile_samples = sa.Table(
    "speaker_profile_samples", metadata,
    sa.Column("id", sa.String, primary_key=True),
    sa.Column("profile_id", sa.ForeignKey("speaker_profiles.id", ondelete="CASCADE"), nullable=False),
    sa.Column("embedding", sa.LargeBinary, nullable=False),
    sa.Column("embedding_sha256", sa.String, nullable=False),
    sa.Column("model_sha256", sa.String, nullable=False),
    sa.Column("feature_version", sa.String, nullable=False),
    # 出典は外部キーなしの参照。録画を削除・移行してもサンプルは残り、出典なしになる。
    sa.Column("source_streamer_id", sa.Integer),
    sa.Column("source_session_id", sa.String, nullable=False),
    sa.Column("source_segment_id", sa.String, nullable=False),
    sa.Column("source_segment_no", sa.Integer, nullable=False),
    sa.Column("source_cue", sa.Integer, nullable=False),
    sa.Column("source_start_ms", sa.Integer, nullable=False),
    sa.Column("source_end_ms", sa.Integer, nullable=False),
    sa.Column("source_transcript_generation", sa.String, nullable=False),
    sa.Column("effective_speech_ms", sa.Integer, nullable=False),
    sa.Column("overlap_ratio", sa.Float, nullable=False),
    sa.Column("verified_at", sa.String, nullable=False),
    sa.Index("ix_speaker_profile_samples_profile", "profile_id"),
)

streamers = sa.Table(
    "streamers", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("platform", sa.String, nullable=False),
    sa.Column("normalized_id", sa.String, nullable=False),
    sa.Column("display_name", sa.String, nullable=False),
    sa.Column("search_key", sa.String, nullable=False),
    sa.Column("monitoring_enabled", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("recording_enabled", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("registered", sa.Boolean, nullable=False, server_default=sa.true()),
    sa.Column("archived_at", sa.String),
    sa.Column("sort_order", sa.Integer),
    # 利用者が明示的に結び付けた配信者（サービス横断）。IDや名前の一致では自動で結び付けない。
    sa.Column("speaker_profile_id", sa.ForeignKey("speaker_profiles.id", ondelete="SET NULL")),
    sa.Column("monitor_state", sa.String, nullable=False, server_default="DISABLED"),
    sa.Column("last_checked_at", sa.String),
    sa.Column("last_live_at", sa.String),
    sa.Column("last_recorded_at", sa.String),
    sa.Column("consecutive_failures", sa.Integer, nullable=False, server_default="0"),
    sa.Column("last_error", sa.String),
    sa.Column("created_at", sa.String, nullable=False),
    sa.Column("updated_at", sa.String, nullable=False),
    sa.UniqueConstraint("platform", "normalized_id"),
    sa.Index(
        "uq_streamers_active_sort_order",
        "sort_order",
        unique=True,
        sqlite_where=sa.text("registered = 1 AND archived_at IS NULL AND sort_order IS NOT NULL"),
    ),
)

broadcasts = sa.Table(
    "broadcasts", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("platform", sa.String, nullable=False),
    sa.Column("external_id", sa.String, nullable=False),
    sa.Column("account", sa.String, nullable=False),
    sa.Column("streamer_id", sa.ForeignKey("streamers.id")),
    sa.Column("room_id", sa.String),
    sa.Column("title", sa.String, nullable=False, server_default=""),
    sa.Column("platform_started_at", sa.String),
    sa.Column("platform_ended_at", sa.String),
    sa.Column("last_seen_live_at", sa.String),
    sa.Column("auto_suppressed_at", sa.String),
    sa.Column("auto_suppressed_reason", sa.String),
    sa.UniqueConstraint("platform", "external_id"),
)

sessions = sa.Table(
    "sessions", metadata,
    sa.Column("id", sa.String, primary_key=True),
    # 外部動画（origin='external'）は録画ではないため放送を持たない。
    sa.Column("broadcast_id", sa.ForeignKey("broadcasts.id")),
    sa.Column("started_at", sa.String, nullable=False),
    sa.Column("ended_at", sa.String),
    sa.Column("recording_state", sa.String, nullable=False),
    sa.Column("comment_state", sa.String, nullable=False),
    sa.Column("mode", sa.String, nullable=False, server_default="instant"),
    sa.Column("end_reason", sa.String),
    sa.Column("ended_unconfirmed", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("manual_stop", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("comment_cursor", sa.String),
    sa.Column("comment_received", sa.Integer, nullable=False, server_default="0"),
    sa.Column("comment_saved", sa.Integer, nullable=False, server_default="0"),
    sa.Column("comment_duplicates", sa.Integer, nullable=False, server_default="0"),
    sa.Column("comment_dropped", sa.Integer, nullable=False, server_default="0"),
    sa.Column("comment_failed", sa.Integer, nullable=False, server_default="0"),
    sa.Column("comment_reconnects", sa.Integer, nullable=False, server_default="0"),
    sa.Column("comment_last_received_at", sa.String),
    sa.Column("comment_end_reason", sa.String),
    sa.Column("recording_reconnects", sa.Integer, nullable=False, server_default="0"),
    sa.Column("converged_at", sa.String),
    sa.Column("naming_directory", sa.String),
    sa.Column("naming_stem", sa.String),
    sa.Column("filename_disambiguator", sa.String),
    # 由来。'recording'＝通常録画、'external'＝取り込んだ外部動画。
    sa.Column("origin", sa.String, nullable=False, server_default="recording"),
    # 外部動画の保存方式。'managed'＝録画先へ複製した管理コピー、'reference'＝原本を参照（NTFSローカルのみ）。
    sa.Column("storage_mode", sa.String),
    # 外部動画で利用者が直接指定した配信者プロファイル。架空のアカウント（streamers行）は作らない。
    sa.Column("speaker_profile_id", sa.ForeignKey("speaker_profiles.id", ondelete="SET NULL")),
    # 外部動画の配信日時が確かか。偽のとき started_at は取り込み時刻で、更新日時を配信日時として扱わない。
    sa.Column("started_at_known", sa.Boolean, nullable=False, server_default=sa.true()),
    sa.Column("source_path", sa.String),
    sa.Column("external_title", sa.String),
    sa.Column("external_metadata", sa.JSON),
    sa.Index("ix_sessions_origin", "origin"),
)

# 録画の一覧・詳細で、外部動画（放送を持たない）も同じ列として読むための式。外部動画のサービスは 'external'。
SESSION_PLATFORM = sa.func.coalesce(broadcasts.c.platform, EXTERNAL_ORIGIN).label("platform")
SESSION_ACCOUNT = sa.func.coalesce(broadcasts.c.account, "").label("account")
SESSION_TITLE = sa.func.coalesce(broadcasts.c.title, sessions.c.external_title, "").label("title")


def source_platform():
    """元の配信サービス。外部動画は指定した値（未指定は 'unknown'）。録画一覧・検索・字幕の絞り込みと常連の集計で共用する。"""
    return sa.case(
        (sessions.c.origin == EXTERNAL_ORIGIN, sa.func.coalesce(sessions.c.external_metadata["platform"].as_string(), "unknown")),
        else_=broadcasts.c.platform,
    )


segments = sa.Table(
    "segments", metadata,
    sa.Column("id", sa.String, primary_key=True),
    sa.Column("session_id", sa.ForeignKey("sessions.id"), nullable=False),
    sa.Column("state", sa.String, nullable=False),
    sa.Column("temporary_path", sa.String, unique=True),
    sa.Column("candidate_path", sa.String, unique=True),
    sa.Column("path", sa.String, unique=True),
    sa.Column("volume_id", sa.String),
    sa.Column("file_id", sa.String),
    sa.Column("duration_ms", sa.Integer),
    sa.Column("started_at", sa.String),
    sa.Column("sync_method", sa.String),
    sa.Column("head_lead_ms", sa.Integer),
    sa.Column("size_bytes", sa.Integer),
    sa.Column("raw_volume_id", sa.String),
    sa.Column("raw_file_id", sa.String),
    sa.Column("raw_retained", sa.Boolean, nullable=False, server_default=sa.true()),
    sa.Column("srt_state", sa.String),
    sa.Column("srt_path", sa.String, unique=True),
    sa.Column("srt_volume_id", sa.String),
    sa.Column("srt_file_id", sa.String),
    sa.Column("segment_no", sa.Integer, nullable=False, server_default="1"),
    sa.Index("uq_segments_session_no", "session_id", "segment_no", unique=True),
    sa.Column("attempt_id", sa.String),
    sa.Column("wall_started_at", sa.String),
    sa.Column("wall_ended_at", sa.String),
    sa.Column("last_write_at", sa.String),
    sa.Column("video_saved_at", sa.String),
    sa.Column("sync_offset_ms", sa.Integer, nullable=False, server_default="0"),
    sa.Column("timeline_shifts_json", sa.Text),
    sa.Column("timeline_shift_enabled", sa.Boolean, nullable=False, server_default=sa.true()),
    sa.Column("srt_error", sa.String),
    sa.Column("srt_updated_at", sa.String),
    sa.Column("srt_saved_at", sa.String),
    sa.Column("speech_state", sa.String),
    sa.Column("transcript_generation", sa.String),
    sa.Column("speech_export_state", sa.String),
    sa.Column("speech_srt_saved_at", sa.String),
    sa.Column("speech_path", sa.String, unique=True),
    sa.Column("speech_volume_id", sa.String),
    sa.Column("speech_file_id", sa.String),
    sa.Column("speech_model", sa.String),
    sa.Column("speech_language", sa.String),
    sa.Column("speech_device", sa.String),
    sa.Column("speech_cue_count", sa.Integer),
    sa.Column("speech_duration_ms", sa.Integer),
    sa.Column("speech_error", sa.String),
    sa.Column("speech_updated_at", sa.String),
    sa.Column("speech_last_good_path", sa.String),
    sa.Column("speech_last_good_at", sa.String),
    sa.Column("ass_state", sa.String),
    sa.Column("ass_kind", sa.String),
    sa.Column("ass_path", sa.String, unique=True),
    sa.Column("ass_volume_id", sa.String),
    sa.Column("ass_file_id", sa.String),
    sa.Column("ass_partial", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("ass_omitted_comments", sa.Integer, nullable=False, server_default="0"),
    sa.Column("ass_error", sa.String),
    sa.Column("ass_updated_at", sa.String),
    sa.Column("ass_last_good_path", sa.String),
    sa.Column("ass_last_good_at", sa.String),
    sa.Column("ass_needs_regen", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("ass_attempt_kind", sa.String),
    sa.Column("ass_attempt_id", sa.String),
    sa.Column("ass_duration_ms", sa.Integer),
    sa.Column("ass_allow_partial_overwrite", sa.Boolean, nullable=False, server_default=sa.false()),
    # 大きな本文は行末に置く。SQLite は後ろの列を読むとき手前の本文のページまで辿るため、
    # 途中にあると状態の集計だけで全区間の文字起こしを読むことになる（revision 0017）。
    sa.Column("ass_published_snapshot_json", sa.Text),
    sa.Column("ass_attempt_snapshot_json", sa.Text),
    sa.Column("transcript_json", sa.Text),
)

comments = sa.Table(
    "comments", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("session_id", sa.ForeignKey("sessions.id"), nullable=False),
    sa.Column("event_id", sa.String, nullable=False),
    sa.Column("posted_at", sa.String),
    sa.Column("received_at", sa.String, nullable=False),
    sa.Column("author", sa.String, nullable=False),
    sa.Column("body", sa.Text, nullable=False),
    sa.Column("author_id", sa.String),
    sa.Column("author_name", sa.String),
    sa.Column("is_anonymous", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("anonymous_number", sa.Integer),
    sa.Column("stream_offset_ms", sa.Integer),
    sa.Column("recording_offset_ms", sa.Integer),
    sa.Column("saved_at", sa.String),
    sa.UniqueConstraint("session_id", "event_id"),
    sa.Index("ix_comments_session_time", "session_id", "posted_at", "received_at", "id"),
)

retry_budgets = sa.Table(
    "retry_budgets", metadata,
    sa.Column("owner_key", sa.String, primary_key=True),
    sa.Column("job_kind", sa.String, nullable=False),
    sa.Column("max_attempts", sa.Integer, nullable=False),
    sa.Column("initial_used", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("consumed", sa.Integer, nullable=False, server_default="0"),
    sa.Column("last_attempt_id", sa.String),
    sa.Column("suppression_reason", sa.String),
    sa.Column("next_allowed_at", sa.String),
    sa.Column("updated_at", sa.String, nullable=False),
)

collection_gaps = sa.Table(
    "collection_gaps", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("session_id", sa.ForeignKey("sessions.id"), nullable=False),
    sa.Column("job_kind", sa.String, nullable=False),
    sa.Column("gap_kind", sa.String, nullable=False),
    sa.Column("started_at", sa.String),
    sa.Column("ended_at", sa.String),
    sa.Column("reason", sa.String, nullable=False),
    sa.Column("created_at", sa.String, nullable=False),
    sa.Index("ix_collection_gaps_session", "session_id", "job_kind"),
)


def verify_existing_schema(connection: sa.Connection) -> None:
    inspector = sa.inspect(connection)
    tables = set(inspector.get_table_names())
    if tables != set(metadata.tables) | {"alembic_version"}:
        raise ValueError("既存DBのスキーマを確認できません")
    if connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all() != [SCHEMA_REVISION]:
        raise ValueError("既存DBのAlembic版を確認できません")
    for name, table in metadata.tables.items():
        if {column["name"] for column in inspector.get_columns(name)} != set(table.c.keys()):
            raise ValueError("既存DBの構造とマイグレーションが一致しません")
    check = connection.exec_driver_sql("PRAGMA quick_check").scalars().all()
    if check != ["ok"]:
        raise ValueError("既存DBの整合性を確認できません")


def _compact(connection: sa.Connection) -> None:
    """表の作り直しで空きページが多く残ったときだけ詰める（バックアップの肥大を防ぐ）。移行は確定済みで、失敗しても支障はない。"""
    free = connection.exec_driver_sql("PRAGMA freelist_count").scalar() or 0
    pages = connection.exec_driver_sql("PRAGMA page_count").scalar() or 0
    connection.commit()
    if free * 4 <= pages:
        return
    try:
        connection.exec_driver_sql("VACUUM")
    except sa.exc.OperationalError:
        logger.warning("database compaction after migration was skipped", exc_info=True)


def _upgrade_existing(engine: sa.Engine, config: Config) -> None:
    """既存DBを最新へ上げる。表の再作成（batch）が親表を落とせるよう、外部キー検査は移行中だけ止め、終了時に全件を検査する。"""
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.commit()  # トランザクション中は外部キー検査の切替が効かない
        try:
            before = len(connection.exec_driver_sql("PRAGMA foreign_key_check").all())
            connection.commit()
            with connection.begin():
                config.attributes["connection"] = connection
                command.upgrade(config, "head")
                # 移行前から壊れていた参照は対象外。移行で増えた分だけを失敗にして、確定せず戻す。
                if len(connection.exec_driver_sql("PRAGMA foreign_key_check").all()) > before:
                    raise ValueError("既存DBの移行後に外部キーの整合性を確認できません")
            _compact(connection)
        finally:
            connection.rollback()
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()


def open_database(path: Path, timeout_ms: int) -> sa.Engine:
    path = checked_local_path(path)
    existed = path.exists()
    engine = sa.create_engine(sa.URL.create("sqlite", database=str(path)))

    @sa.event.listens_for(engine, "connect")
    def configure(connection, _):
        connection.execute(f"PRAGMA busy_timeout={timeout_ms}")
        connection.execute("PRAGMA foreign_keys=ON")

    config = Config()
    config.set_main_option("script_location", str(Path(__file__).with_name("migrations")))
    try:
        if existed:
            with engine.connect() as connection:
                versions = connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all()
            if len(versions) == 1 and versions[0] in KNOWN_PRIOR_REVISIONS:
                _upgrade_existing(engine, config)
        with engine.connect() as connection:
            if existed:
                verify_existing_schema(connection)
            if connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() != "wal":
                raise ValueError("SQLite WALモードを利用できません")
        if not existed:
            with engine.begin() as connection:
                config.attributes["connection"] = connection
                command.upgrade(config, "head")
        return engine
    except BaseException:
        engine.dispose()
        raise
