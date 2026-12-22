"""既存の外部コメントから字幕末尾の投稿者表記を分離する。"""

import sqlalchemy as sa
from alembic import op

from live_recorder_windows.comment_srt import EXTERNAL_RAW_AUTHOR, external_comment_fields

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    select = sa.text("""
        SELECT id, body FROM comments
        WHERE id > :last AND author = :raw AND author_id IS NULL AND author_name IS NULL
          AND is_anonymous = 0 AND anonymous_number IS NULL
          AND EXISTS (SELECT 1 FROM sessions WHERE sessions.id = comments.session_id AND origin = 'external')
        ORDER BY id LIMIT 1000
    """)
    update = sa.text("""
        UPDATE comments SET body = :body, author = :author, author_id = :author_id,
            author_name = :author_name, is_anonymous = :is_anonymous, anonymous_number = :anonymous_number
        WHERE id = :id
    """)
    last = 0
    while rows := conn.execute(select, {"last": last, "raw": EXTERNAL_RAW_AUTHOR}).all():
        changes = []
        for row in rows:
            fields = external_comment_fields(row.body)
            if fields["author_id"] or fields["is_anonymous"]:
                changes.append({"id": row.id, **fields})
        if changes:
            conn.execute(update, changes)
        last = rows[-1].id
