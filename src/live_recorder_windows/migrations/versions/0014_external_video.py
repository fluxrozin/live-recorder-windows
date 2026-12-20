"""Allow externally imported videos: origin, direct profile, and NOT NULL relaxations."""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

_SESSION_COLUMNS = (
    ("origin", sa.Column("origin", sa.String, nullable=False, server_default="recording")),
    ("storage_mode", sa.Column("storage_mode", sa.String)),
    ("speaker_profile_id", sa.Column(
        "speaker_profile_id", sa.String, sa.ForeignKey("speaker_profiles.id", ondelete="SET NULL", name="fk_sessions_speaker_profile_id"),
    )),
    ("started_at_known", sa.Column("started_at_known", sa.Boolean, nullable=False, server_default=sa.true())),
    ("source_path", sa.Column("source_path", sa.String)),
    ("external_title", sa.Column("external_title", sa.String)),
)


def _nullable(inspector, table: str, column: str) -> bool:
    return next(item["nullable"] for item in inspector.get_columns(table) if item["name"] == column)


def upgrade():
    # 新規DBは 0001 の create_all で現行の形ができているため、足りないものだけを直す（外部キー検査は呼び出し側が止めている）。
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    present = {column["name"] for column in inspector.get_columns("sessions")}
    relax_broadcast = not _nullable(inspector, "sessions", "broadcast_id")
    if relax_broadcast or any(name not in present for name, _ in _SESSION_COLUMNS):
        with op.batch_alter_table("sessions", recreate="always") as batch:
            for name, column in _SESSION_COLUMNS:
                if name not in present:
                    batch.add_column(column)
            if relax_broadcast:
                batch.alter_column("broadcast_id", existing_type=sa.Integer, nullable=True)
    if not any(index["name"] == "ix_sessions_origin" for index in sa.inspect(bind).get_indexes("sessions")):
        op.create_index("ix_sessions_origin", "sessions", ["origin"])
    if not _nullable(sa.inspect(bind), "segments", "temporary_path"):
        with op.batch_alter_table("segments", recreate="always") as batch:
            batch.alter_column("temporary_path", existing_type=sa.String, nullable=True)
