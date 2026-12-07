"""Track private administrator notifications for XPAY ad payments."""
from alembic import op
import sqlalchemy as sa

revision = "0045_ad_payment_notifications"
down_revision = "0044_ad_placements"
branch_labels = None
depends_on = None


def upgrade():
    table = "wanted_payments"
    column = "admin_notification_status"
    if column not in {entry["name"] for entry in sa.inspect(op.get_bind()).get_columns(table)}:
        op.add_column(table, sa.Column(column, sa.String(16), nullable=True))


def downgrade():
    op.drop_column("wanted_payments", "admin_notification_status")
