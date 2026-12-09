"""Store transcripts separately from optional subtitle exports."""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    columns = {column["name"] for column in sa.inspect(bind).get_columns("segments")}
    for name, kind in (
        ("transcript_json", sa.Text),
        ("transcript_generation", sa.String),
        ("speech_export_state", sa.String),
    ):
        if name not in columns:
            op.add_column("segments", sa.Column(name, kind))
    bind.execute(sa.text("""
        UPDATE segments SET speech_state = 'needs_transcription'
        WHERE transcript_json IS NULL AND (speech_path IS NOT NULL OR speech_state = 'completed')
    """))
    bind.execute(sa.text("""
        UPDATE segments SET srt_state = 'unexported'
        WHERE srt_path IS NULL AND (srt_state IS NULL OR srt_state IN ('pending', 'running'))
    """))
