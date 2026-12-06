"""Add extended ASS published artifact and latest attempt columns to segments."""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = {column["name"] for column in inspector.get_columns("segments")}
    columns = (
        sa.Column("extended_ass_path", sa.String),
        sa.Column("extended_ass_volume_id", sa.String),
        sa.Column("extended_ass_file_id", sa.String),
        sa.Column("extended_ass_published_kind", sa.String),
        sa.Column("extended_ass_published_at", sa.String),
        sa.Column("extended_ass_published_snapshot_json", sa.Text),
        sa.Column("extended_ass_needs_regen", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("extended_ass_state", sa.String, nullable=False, server_default="none"),
        sa.Column("extended_ass_attempt_id", sa.String),
        sa.Column("extended_ass_error", sa.String),
        sa.Column("extended_ass_duration_ms", sa.Integer),
        sa.Column("extended_ass_attempt_snapshot_json", sa.Text),
        sa.Column("extended_ass_allow_partial_overwrite", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("extended_ass_updated_at", sa.String),
    )
    added_path = False
    for column in columns:
        if column.name not in existing:
            op.add_column("segments", column)
            if column.name == "extended_ass_path":
                added_path = True
    if added_path:
        op.create_index("ix_segments_extended_ass_path", "segments", ["extended_ass_path"], unique=True)
