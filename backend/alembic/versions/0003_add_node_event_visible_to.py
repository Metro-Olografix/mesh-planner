"""Add visible_to to node_events so draft activity stays private

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-22
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0003"
down_revision: Union[str, None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("node_events", sa.Column("visible_to", sa.String(), nullable=True))
    # Backfill. '' quarantines an event: no user has an empty subject. Statuses are
    # compared as text because 0002 may have added the 'draft' enum value in this
    # same transaction, where PG forbids using it.

    # Nodes that are drafts now: private to the creator. Events of other existing
    # nodes stay public (NULL).
    op.execute(
        "UPDATE node_events SET visible_to = nodes.created_by FROM nodes "
        "WHERE node_events.node_id = CAST(nodes.id AS VARCHAR) "
        "AND CAST(nodes.status AS VARCHAR) = 'draft'"
    )
    # Deleted nodes: they may have been drafts, which can no longer be known.
    op.execute(
        "UPDATE node_events SET visible_to = '' "
        "WHERE node_id IS DISTINCT FROM 'None' AND NOT EXISTS ("
        "SELECT 1 FROM nodes WHERE CAST(nodes.id AS VARCHAR) = node_events.node_id)"
    )
    # Creation events used to store the literal 'None'. A name does not identify a
    # node, so never derive an owner from it: keep the event public only if the name
    # belongs to shared nodes alone.
    op.execute(
        "UPDATE node_events SET visible_to = '' WHERE node_id = 'None' AND ("
        "NOT EXISTS (SELECT 1 FROM nodes WHERE nodes.name = node_events.node_name) "
        "OR EXISTS (SELECT 1 FROM nodes WHERE nodes.name = node_events.node_name "
        "AND CAST(nodes.status AS VARCHAR) = 'draft'))"
    )
    op.execute("UPDATE node_events SET node_id = NULL WHERE node_id = 'None'")


def downgrade() -> None:
    op.drop_column("node_events", "visible_to")
