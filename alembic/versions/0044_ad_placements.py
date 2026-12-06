"""Store advertising Mini App drafts alongside the existing XPAY requests."""
from alembic import op
import sqlalchemy as sa

revision = "0044_ad_placements"
down_revision = "0043_revenue_funnel"
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("ad_placements"):
        return
    op.create_table(
        "ad_placements",
        sa.Column("draft_key", sa.String(64), primary_key=True),
        sa.Column("wanted_ad_id", sa.Integer(), sa.ForeignKey("wanted_ads.id", ondelete="CASCADE"), unique=True, nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("seller_type", sa.String(16)),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("photos", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("ad_placements")
