"""Add cross-service streamer profiles and the user-verified voice features of the streamer."""

import sqlalchemy as sa
from alembic import op

from live_recorder_windows.database import speaker_profile_samples, speaker_profiles

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    # 新規DBは 0001 の create_all で作成済みのことがあるため、無いものだけを足す
    speaker_profiles.create(bind, checkfirst=True)
    speaker_profile_samples.create(bind, checkfirst=True)
    columns = {column["name"] for column in sa.inspect(bind).get_columns("streamers")}
    if "speaker_profile_id" not in columns:
        op.execute(
            "ALTER TABLE streamers ADD COLUMN speaker_profile_id VARCHAR "
            "REFERENCES speaker_profiles(id) ON DELETE SET NULL"
        )
