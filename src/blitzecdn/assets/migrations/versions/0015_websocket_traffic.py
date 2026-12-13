"""Track completed WebSocket sessions and directional traffic.

Revision ID: 0015_websocket_traffic
Revises: 0014_deployment_previous_release
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015_websocket_traffic"
down_revision = "0014_deployment_previous_release"
branch_labels = None
depends_on = None

COUNTERS = (
    "websocket_sessions",
    "websocket_upstream_bytes",
    "websocket_downstream_bytes",
)


def upgrade() -> None:
    for name in COUNTERS:
        op.add_column(
            "traffic_hours",
            sa.Column(name, sa.Integer(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    for name in reversed(COUNTERS):
        op.drop_column("traffic_hours", name)
