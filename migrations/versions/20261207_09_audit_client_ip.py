"""audit_log.client_ip — record the client address on every audit row

Revision ID: 20261207_09
Revises: 20260906_08
Create Date: 2026-12-07

Additive nullable column: rows written before this migration keep NULL, and
audits raised outside an HTTP request (batch scripts, seed data) continue to
insert NULL. The value is resolved by ``web/api_v1.py::_client_ip``, which is
the same trust boundary used for rate limiting (``web/client_ip.py``):
Cloudflare's ``CF-Connecting-IP`` is honoured only for loopback peers with the
operator opt-in, and ``X-Forwarded-For`` is ignored entirely.

``client_ip`` is personal data: it exists for security investigation only and
the audit table is already append-only with staff-only read access.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261207_09"
down_revision = "20260906_08"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("audit_log", sa.Column("client_ip", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("audit_log", "client_ip")
