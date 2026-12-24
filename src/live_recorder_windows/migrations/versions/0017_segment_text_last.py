"""segments の大きな本文の列を行末へ移し、状態の集計が文字起こし本文のページを読まないようにする。"""

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

_LAST = ("ass_published_snapshot_json", "ass_attempt_snapshot_json", "transcript_json")


def upgrade():
    # 新規DBは 0001 の create_all で現行の並びができている（外部キー検査は呼び出し側が止めている）。
    names = [column["name"] for column in sa.inspect(op.get_bind()).get_columns("segments")]
    ordered = [name for name in names if name not in _LAST] + list(_LAST)
    if names != ordered:
        with op.batch_alter_table("segments", recreate="always", partial_reordering=[tuple(ordered)]):
            pass
