"""Keep external recording metadata for subtitle regeneration."""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("sessions")
    if not any(column["name"] == "external_metadata" for column in columns):
        op.add_column("sessions", sa.Column("external_metadata", sa.JSON))
