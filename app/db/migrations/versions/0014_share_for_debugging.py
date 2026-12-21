"""Migration 0014: let a user share one session's full traces with the developer.

sessions.share_for_debugging is false by default: the session's LangSmith traces show their
structure (nodes, timings, tokens, errors, scores) but no text (app/tracing.py). The owner turns
it on with "Share this session with the developer" on the page (PUT /sessions/{id}/sharing);
from then on its traces are full, and scripts/replay_session.py may re-run its steps.

A migration is a small script that changes the database's tables; alembic applies the ones not
applied yet (`alembic upgrade head`, run on every start of the api container).

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-21
"""
import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("share_for_debugging", sa.Boolean(), nullable=False,
                                        server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("sessions", "share_for_debugging")
