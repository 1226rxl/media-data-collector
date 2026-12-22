"""initial download service tables

Revision ID: 001
Revises:
Create Date: 2026-08-17
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

task_status = postgresql.ENUM(
    "pending", "running", "completed", "failed", "partial", name="download_task_status", create_type=False
)


def upgrade() -> None:
    task_status.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "download_tasks",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("caller_id", sa.String(length=64), nullable=False),
        sa.Column("external_ref", sa.String(length=128), nullable=True),
        sa.Column("requested_by", sa.String(length=128), nullable=True),
        sa.Column("status", task_status, nullable=False),
        sa.Column("search_id", sa.String(length=32), nullable=False),
        sa.Column("keyword_expression", sa.Text(), nullable=False),
        sa.Column("from_date", sa.DateTime(timezone=True), nullable=False),
        sa.Column("to_date", sa.DateTime(timezone=True), nullable=False),
        sa.Column("day_count", sa.Integer(), nullable=False),
        sa.Column("items_count", sa.Integer(), nullable=False),
        sa.Column("error_code", sa.String(length=32), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("retry_count", sa.Integer(), nullable=False),
        sa.Column("request_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_download_tasks_status_created", "download_tasks", ["status", "created_at"])
    op.create_index("ix_download_tasks_caller_created", "download_tasks", ["caller_id", "created_at"])
    op.create_index("ix_download_tasks_requested_by", "download_tasks", ["requested_by", "created_at"])
    op.create_index("ix_download_tasks_external_ref", "download_tasks", ["external_ref"])

    op.create_table(
        "download_documents",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("task_id", sa.UUID(), nullable=False),
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("content", sa.Text(), nullable=True),
        sa.Column("source", sa.String(length=256), nullable=True),
        sa.Column("author_name", sa.String(length=256), nullable=True),
        sa.Column("language", sa.String(length=16), nullable=True),
        sa.Column("country", sa.String(length=8), nullable=True),
        sa.Column("sentiment", sa.String(length=16), nullable=True),
        sa.Column("reach", sa.BigInteger(), nullable=True),
        sa.Column("match_keywords", sa.Text(), nullable=True),
        sa.Column("raw_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("collected_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_download_documents_task_id", "download_documents", ["task_id"])
    op.create_index("ix_download_documents_published_at", "download_documents", ["published_at"])
    op.create_index(
        "ix_download_documents_task_document", "download_documents", ["task_id", "document_id"], unique=True
    )

    op.create_table(
        "worker_cache",
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("cache_type", sa.String(length=32), nullable=False),
        sa.Column("search_id", sa.String(length=32), nullable=True),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_worker_cache_type", "worker_cache", ["cache_type"])


def downgrade() -> None:
    op.drop_table("worker_cache")
    op.drop_table("download_documents")
    op.drop_table("download_tasks")
    task_status.drop(op.get_bind(), checkfirst=True)
