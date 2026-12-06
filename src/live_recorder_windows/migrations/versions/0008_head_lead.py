"""Add the measured recording head burst (head_lead_ms) to segments."""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    existing = {column["name"] for column in sa.inspect(bind).get_columns("segments")}
    if "head_lead_ms" not in existing:
        op.add_column("segments", sa.Column("head_lead_ms", sa.Integer))
