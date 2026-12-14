"""Record successful video and SRT saves separately from processing attempts."""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    # 旧版の取得終了・処理更新時刻から保存成功時刻は復元できない。
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("segments")}
    for name in ("video_saved_at", "srt_saved_at", "speech_srt_saved_at"):
        if name not in columns:
            op.add_column("segments", sa.Column(name, sa.String))
