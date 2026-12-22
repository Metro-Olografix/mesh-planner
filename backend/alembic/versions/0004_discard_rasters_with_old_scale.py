"""Discard coverage rasters, whose pixels now map to dBm on a different scale

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-22
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0004"
down_revision: Union[str, None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _discard_rasters() -> None:
    # Invalidated coverage is computed again on the next request
    op.execute(
        "UPDATE coverage_cache SET invalidated = true, geotiff = NULL "
        "WHERE geotiff IS NOT NULL"
    )


def upgrade() -> None:
    _discard_rasters()


def downgrade() -> None:
    # The previous version cannot read the new scale either
    _discard_rasters()
