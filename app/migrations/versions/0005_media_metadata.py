"""Media assets: optional JSON metadata (chassis row info for photo/event binding)."""

from alembic import op

revision = "0005_media_metadata"
down_revision = "0004_alert_type"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE media_assets ADD COLUMN IF NOT EXISTS metadata JSONB")


def downgrade():
    raise RuntimeError("Media metadata is part of evidence records; downgrade using a backup")
