"""document_id global uniqueness + download_document_tasks association

Revision ID: 002
Revises: 001
Create Date: 2026-08-25
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "002"
down_revision: Union[str, None] = "001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1) 关联表（先不挂 FK，等正文去重后再加）
    op.create_table(
        "download_document_tasks",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("task_id", sa.UUID(), nullable=False),
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("collected_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_download_document_tasks_task_id", "download_document_tasks", ["task_id"])
    op.create_index("ix_download_document_tasks_document_id", "download_document_tasks", ["document_id"])
    op.create_index(
        "ix_download_document_tasks_task_document",
        "download_document_tasks",
        ["task_id", "document_id"],
        unique=True,
    )

    # 2) 从旧行灌入关联（同一 task+document 只留一条）
    op.execute(
        """
        INSERT INTO download_document_tasks (task_id, document_id, collected_at)
        SELECT DISTINCT ON (task_id, document_id)
            task_id, document_id, collected_at
        FROM download_documents
        ORDER BY task_id, document_id, id DESC
        """
    )

    # 3) 正文按 document_id 保留相关性更高 / 更新的一行
    op.execute(
        """
        CREATE TEMP TABLE _doc_winners AS
        SELECT DISTINCT ON (document_id) id
        FROM download_documents
        ORDER BY
            document_id,
            NULLIF(raw_payload->>'relevance_score', '')::float DESC NULLS LAST,
            NULLIF(raw_payload->>'relevance_rank', '')::int ASC NULLS LAST,
            id DESC
        """
    )
    op.execute(
        """
        DELETE FROM download_documents d
        WHERE NOT EXISTS (SELECT 1 FROM _doc_winners w WHERE w.id = d.id)
        """
    )

    # 4) 去掉 task 维度唯一约束与 task_id 列，改为 document_id 全局唯一
    op.drop_index("ix_download_documents_task_document", table_name="download_documents")
    op.drop_index("ix_download_documents_task_id", table_name="download_documents")
    op.drop_column("download_documents", "task_id")
    op.create_index("ix_download_documents_document_id", "download_documents", ["document_id"], unique=True)

    # 5) 关联表 FK
    op.create_foreign_key(
        "fk_download_document_tasks_document_id",
        "download_document_tasks",
        "download_documents",
        ["document_id"],
        ["document_id"],
        ondelete="CASCADE",
    )

    # 6) 按关联回写各任务 items_count（真实挂载篇数）
    op.execute(
        """
        UPDATE download_tasks t
        SET items_count = COALESCE((
            SELECT count(*) FROM download_document_tasks dt WHERE dt.task_id = t.id
        ), 0)
        """
    )


def downgrade() -> None:
    # 降级：把关联摊回带 task_id 的多行（正文复制）
    op.add_column("download_documents", sa.Column("task_id", sa.UUID(), nullable=True))
    op.execute(
        """
        INSERT INTO download_documents (
            task_id, document_id, published_at, url, title, content, source,
            author_name, language, country, sentiment, reach, match_keywords,
            raw_payload, collected_at
        )
        SELECT
            dt.task_id, d.document_id, d.published_at, d.url, d.title, d.content, d.source,
            d.author_name, d.language, d.country, d.sentiment, d.reach, d.match_keywords,
            d.raw_payload, dt.collected_at
        FROM download_document_tasks dt
        JOIN download_documents d ON d.document_id = dt.document_id
        WHERE NOT EXISTS (
            SELECT 1 FROM download_documents x
            WHERE x.document_id = d.document_id AND x.task_id = dt.task_id
        )
        """
    )
    op.execute("DELETE FROM download_documents WHERE task_id IS NULL")
    op.alter_column("download_documents", "task_id", nullable=False)
    op.drop_constraint("fk_download_document_tasks_document_id", "download_document_tasks", type_="foreignkey")
    op.drop_index("ix_download_documents_document_id", table_name="download_documents")
    op.create_index("ix_download_documents_task_id", "download_documents", ["task_id"])
    op.create_index(
        "ix_download_documents_task_document",
        "download_documents",
        ["task_id", "document_id"],
        unique=True,
    )
    op.drop_table("download_document_tasks")
