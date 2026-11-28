import sqlalchemy as sa
from alembic import op

from live_recorder_windows.database import metadata

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    # Create any newly introduced tables (safe when 0001 already created from current metadata).
    for table in metadata.sorted_tables:
        if table.name not in existing_tables:
            table.create(bind)
        else:
            existing_cols = {col["name"] for col in inspector.get_columns(table.name)}
            for col in table.columns:
                if col.name not in existing_cols:
                    copied = col.copy()
                    was_unique = bool(copied.unique)
                    copied.unique = False
                    op.add_column(table.name, copied)
                    if was_unique:
                        op.create_index(f"ix_{table.name}_{col.name}", table.name, [col.name], unique=True)
            existing_idx = {idx["name"] for idx in inspector.get_indexes(table.name)}
            for index in table.indexes:
                if index.name not in existing_idx:
                    index.create(bind)
