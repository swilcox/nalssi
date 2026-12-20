"""add zone shapes and alert affected zones

Zone-based NWS alerts (watches, advisories, most winter and heat products)
carry no polygon of their own; they name the zones they cover. Those zone keys
are now kept on each alert, and the zone boundaries are cached in a table of
their own so the radar viewer can outline the alert.

Revision ID: 9e3f6a1c4b27
Revises: 5b1e7c2a9d40
Create Date: 2026-12-19 10:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = '9e3f6a1c4b27'
down_revision: Union[str, Sequence[str], None] = '5b1e7c2a9d40'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'alerts',
        sa.Column(
            'affected_zones',
            sa.Text(),
            nullable=True,
            comment='JSON array of NWS zone keys, e.g. ["forecast/MNZ060"]',
        ),
    )
    op.create_table(
        'zone_shapes',
        sa.Column(
            'zone_key',
            sa.String(length=32),
            nullable=False,
            comment='Zone "type/ID", e.g. forecast/MNZ060',
        ),
        sa.Column(
            'geometry',
            sa.Text(),
            nullable=True,
            comment='GeoJSON boundary; null if the zone has none',
        ),
        sa.Column('fetched_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('zone_key'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('zone_shapes')
    with op.batch_alter_table('alerts') as batch_op:
        batch_op.drop_column('affected_zones')
