"""Store in-file PTS discontinuity shifts and per-segment toggle."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = {column["name"] for column in inspector.get_columns("segments")}
    if "timeline_shifts_json" not in existing:
        op.add_column("segments", sa.Column("timeline_shifts_json", sa.Text))
    if "timeline_shift_enabled" not in existing:
        op.add_column(
            "segments",
            sa.Column("timeline_shift_enabled", sa.Boolean, nullable=False, server_default=sa.true()),
        )
