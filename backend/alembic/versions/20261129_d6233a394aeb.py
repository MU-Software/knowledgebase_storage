"""openai provider kind and provider reasoning effort

Revision ID: d6233a394aeb
Revises: 0cf426e9d93c
Create Date: 2026-11-29 22:05:00.000000+09:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d6233a394aeb"
down_revision: str | None = "0cf426e9d93c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("providerkind", "llm_provider", type_="check")
    op.create_check_constraint("providerkind", "llm_provider", "kind IN ('llama', 'anthropic', 'openai')")
    op.add_column("llm_provider", sa.Column("effort", sa.String(), server_default="", nullable=False))
    op.alter_column("llm_provider", "effort", server_default=None)


def downgrade() -> None:
    op.drop_column("llm_provider", "effort")
    op.execute("DELETE FROM llm_provider WHERE kind = 'openai'")
    op.drop_constraint("providerkind", "llm_provider", type_="check")
    op.create_check_constraint("providerkind", "llm_provider", "kind IN ('llama', 'anthropic')")
