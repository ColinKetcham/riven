"""Add subtitle_format field to SubtitleEntry

Revision ID: c3f8a2b91d45
Revises: b1345f835923
Create Date: 2026-04-12 19:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "c3f8a2b91d45"
down_revision: Union[str, None] = "b1345f835923"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("SubtitleEntry", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "subtitle_format",
                sa.String(),
                nullable=False,
                server_default="srt",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("SubtitleEntry", schema=None) as batch_op:
        batch_op.drop_column("subtitle_format")
