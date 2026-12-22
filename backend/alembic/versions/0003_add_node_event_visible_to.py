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
    # Hide existing events of nodes that are drafts now. Compare as text: 0002 may
    # have added the enum value in this same transaction, where PG forbids using it.
    op.execute(
        "UPDATE node_events SET visible_to = nodes.created_by FROM nodes "
        "WHERE node_events.node_id = CAST(nodes.id AS VARCHAR) "
        "AND CAST(nodes.status AS VARCHAR) = 'draft'"
    )
    # Creation events used to store the literal 'None', so match them by name.
    op.execute(
        "UPDATE node_events SET visible_to = nodes.created_by, "
        "node_id = CAST(nodes.id AS VARCHAR) FROM nodes "
        "WHERE node_events.node_id = 'None' "
        "AND node_events.node_name = nodes.name "
        "AND CAST(nodes.status AS VARCHAR) = 'draft'"
    )
    op.execute("UPDATE node_events SET node_id = NULL WHERE node_id = 'None'")


def downgrade() -> None:
    op.drop_column("node_events", "visible_to")
