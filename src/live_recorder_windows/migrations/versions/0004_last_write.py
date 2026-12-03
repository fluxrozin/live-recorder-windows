import sqlalchemy as sa
from alembic import op

from live_recorder_windows.database import metadata

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    for table in metadata.sorted_tables:
        if table.name not in existing_tables:
            table.create(bind)
            continue
        existing_cols = {col["name"] for col in inspector.get_columns(table.name)}
        for col in table.columns:
            if col.name not in existing_cols:
                copied = col.copy()
                copied.unique = False
                op.add_column(table.name, copied)
