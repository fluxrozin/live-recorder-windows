"""Record the last confirmed LIVE observation of each broadcast (capture-spec 終了判定の最終LIVE確認)."""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    existing = {column["name"] for column in sa.inspect(bind).get_columns("broadcasts")}
    if "last_seen_live_at" not in existing:
        op.add_column("broadcasts", sa.Column("last_seen_live_at", sa.String))
