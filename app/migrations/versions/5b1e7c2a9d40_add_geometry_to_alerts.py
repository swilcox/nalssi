"""add geometry to alerts

Stores the GeoJSON polygon NOAA attaches to storm-based warnings so the radar
viewer can draw the warned area over the loop. Zone-based alerts carry no
geometry and leave the column null.

Existing rows stay null; the next collection cycle fills in any alert that is
still active.

Revision ID: 5b1e7c2a9d40
Revises: 08089b289a7a
Create Date: 2026-12-18 10:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = '5b1e7c2a9d40'
down_revision: Union[str, Sequence[str], None] = '08089b289a7a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'alerts',
        sa.Column(
            'geometry',
            sa.Text(),
            nullable=True,
            comment='GeoJSON of the warned area; null for zone-based alerts',
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('alerts') as batch_op:
        batch_op.drop_column('geometry')
