"""business spaces, team chat events, people

- brand_spaces gains kind ('brand' | 'business'), name and parent_id, so one table holds
  every memory space and brands can later sit under a business.
- raw_inputs gains occurred_at (when it happened at the source) and meta (sender, chat, role).
- team_events: one row per bot event id, for idempotent retries.
- people: who is on a business's team, with valid_from / valid_to.

Revision ID: b0003
Revises: b0002
Create Date: 2026-12-27
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "b0003"
down_revision = "b0002"
branch_labels = None
depends_on = None

S = "brain"


def _ts(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.add_column("brand_spaces", sa.Column("kind", sa.String(16), nullable=False,
                                            server_default="brand"), schema=S)
    op.add_column("brand_spaces", sa.Column("name", sa.String(255)), schema=S)
    op.add_column("brand_spaces", sa.Column(
        "parent_id", sa.String(64), sa.ForeignKey(f"{S}.brand_spaces.brand_id")), schema=S)

    op.add_column("raw_inputs", _ts("occurred_at", nullable=True), schema=S)
    op.add_column("raw_inputs", sa.Column("meta", JSONB), schema=S)
    op.create_index("ix_raw_inputs_brand_occurred", "raw_inputs", ["brand_id", "occurred_at"],
                    schema=S)

    op.create_table(
        "team_events",
        sa.Column("id", sa.String(255), primary_key=True),
        sa.Column("space_id", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("command", sa.String(16)),
        sa.Column("status", sa.String(16), nullable=False),  # processing | done
        sa.Column("response_status", sa.Integer),
        sa.Column("response", JSONB),
        _ts("created_at"),
        _ts("updated_at"),
        schema=S,
    )
    op.create_index("ix_team_events_space", "team_events", ["space_id", "created_at"], schema=S)

    op.create_table(
        "people",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("space_id", sa.String(64), sa.ForeignKey(f"{S}.brand_spaces.brand_id"),
                  nullable=False),
        # phone in E.164, or "wa:<userId>" when WhatsApp hides the number
        sa.Column("person_key", sa.String(255), nullable=False),
        sa.Column("phone", sa.String(32)),
        sa.Column("wa_user_id", sa.String(255)),
        sa.Column("name", sa.String(255)),
        sa.Column("role", sa.String(16), nullable=False),
        _ts("valid_from"),
        _ts("valid_to", nullable=True),
        _ts("updated_at"),
        sa.UniqueConstraint("space_id", "person_key", name="uq_people_space_key"),
        schema=S,
    )


def downgrade() -> None:
    op.drop_table("people", schema=S)
    op.drop_table("team_events", schema=S)
    op.drop_index("ix_raw_inputs_brand_occurred", "raw_inputs", schema=S)
    op.drop_column("raw_inputs", "meta", schema=S)
    op.drop_column("raw_inputs", "occurred_at", schema=S)
    op.drop_column("brand_spaces", "parent_id", schema=S)
    op.drop_column("brand_spaces", "name", schema=S)
    op.drop_column("brand_spaces", "kind", schema=S)
