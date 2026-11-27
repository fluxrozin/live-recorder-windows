import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    # 0001 creates tables from the current metadata, so a fresh database may already have the column.
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("sessions")}
    if "mode" not in columns:
        op.add_column("sessions", sa.Column("mode", sa.String, nullable=False, server_default="instant"))
