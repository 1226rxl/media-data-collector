"""download_task_stats + keyword_document_stats caches

Revision ID: 004
Revises: 003
Create Date: 2026-09-15
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "004"
down_revision: Union[str, None] = "003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "download_task_stats",
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "by_media_type",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["task_id"], ["download_tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("task_id"),
    )
    op.create_table(
        "keyword_document_stats",
        sa.Column("keyword_id", sa.String(length=128), nullable=False),
        sa.Column("union_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "by_media_type",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("largest_task_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("display_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("display_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="ready"),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("keyword_id"),
    )
    op.create_index(
        "ix_keyword_document_stats_status",
        "keyword_document_stats",
        ["status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_keyword_document_stats_status", table_name="keyword_document_stats")
    op.drop_table("keyword_document_stats")
    op.drop_table("download_task_stats")
