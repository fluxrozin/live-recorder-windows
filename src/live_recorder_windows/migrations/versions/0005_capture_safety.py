"""Reserve unique segment numbers and preserve capture publication identity."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    duplicate = bind.exec_driver_sql(
        "SELECT 1 FROM segments GROUP BY session_id, segment_no HAVING count(*) > 1 LIMIT 1"
    ).scalar()
    if duplicate:
        raise ValueError("同じセッション内に重複した区間番号があるためDBの更新を保留しました")
    inspector = sa.inspect(bind)
    for name, columns in (
        ("sessions", ("naming_directory", "naming_stem", "filename_disambiguator")),
        ("segments", ("raw_volume_id", "raw_file_id")),
    ):
        existing = {column["name"] for column in inspector.get_columns(name)}
        for column in columns:
            if column not in existing:
                op.add_column(name, sa.Column(column, sa.String))
    if not any(index["name"] == "uq_segments_session_no" for index in inspector.get_indexes("segments")):
        op.create_index("uq_segments_session_no", "segments", ["session_id", "segment_no"], unique=True)

    bind.exec_driver_sql("""
        UPDATE broadcasts SET auto_suppressed_reason = 'manual_stop',
            auto_suppressed_at = COALESCE(auto_suppressed_at, (
                SELECT MAX(COALESCE(ended_at, started_at))
                FROM sessions WHERE broadcast_id = broadcasts.id AND manual_stop = 1
            ))
        WHERE EXISTS (SELECT 1 FROM sessions WHERE broadcast_id = broadcasts.id AND manual_stop = 1)
    """)
    bind.exec_driver_sql("""
        UPDATE broadcasts SET auto_suppressed_reason = 'ended_unconfirmed'
        WHERE auto_suppressed_reason = 'converged'
          AND EXISTS (SELECT 1 FROM sessions WHERE broadcast_id = broadcasts.id
                      AND mode = 'auto' AND ended_unconfirmed = 1)
    """)
    bind.exec_driver_sql("""
        UPDATE broadcasts SET auto_suppressed_at = NULL, auto_suppressed_reason = NULL
        WHERE auto_suppressed_reason = 'converged' AND platform_ended_at IS NULL
          AND EXISTS (SELECT 1 FROM sessions WHERE broadcast_id = broadcasts.id AND mode = 'instant' AND ended_at IS NOT NULL)
          AND NOT EXISTS (SELECT 1 FROM sessions WHERE broadcast_id = broadcasts.id AND mode = 'auto')
    """)
    bind.exec_driver_sql("""
        UPDATE broadcasts SET auto_suppressed_at = NULL, auto_suppressed_reason = NULL
        WHERE auto_suppressed_reason = 'converged' AND platform_ended_at IS NULL
          AND (SELECT end_reason FROM sessions WHERE broadcast_id = broadcasts.id AND mode = 'auto'
               ORDER BY ended_at DESC, id DESC LIMIT 1) IN ('shutdown', 'restricted', 'config_disabled', 'capacity_wait')
          AND NOT EXISTS (SELECT 1 FROM sessions WHERE broadcast_id = broadcasts.id AND mode = 'auto'
                          AND ended_at IS NOT NULL AND
                          (end_reason IS NULL OR end_reason NOT IN ('shutdown', 'restricted', 'config_disabled', 'capacity_wait')))
    """)
