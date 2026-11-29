"""Durable acquisition, revenue events and contact-delivery receipts."""
from alembic import op
import sqlalchemy as sa
revision = '0043_revenue_funnel'
down_revision = '0042_rental_feed_state'
branch_labels = None
depends_on = None


def upgrade():
    meta=sa.MetaData()
    sa.Table('customer_acquisitions',meta,
        sa.Column('telegram_user_id',sa.BigInteger(),primary_key=True),
        sa.Column('source',sa.String(32),nullable=False),sa.Column('apartment_id',sa.Integer()),
        sa.Column('first_seen_at',sa.DateTime(timezone=True),nullable=False)).create(op.get_bind(),checkfirst=True)
    sa.Table('revenue_events',meta,
        sa.Column('id',sa.Integer(),primary_key=True),
        sa.Column('telegram_user_id',sa.BigInteger(),nullable=False,index=True),
        sa.Column('event_name',sa.String(40),nullable=False,index=True),
        sa.Column('source',sa.String(32),nullable=False),sa.Column('apartment_id',sa.Integer()),
        sa.Column('request_id',sa.Integer()),sa.Column('plan',sa.String(32)),
        sa.Column('reason',sa.String(64)),sa.Column('amount',sa.Integer()),
        sa.Column('dedupe_key',sa.String(128),unique=True),
        sa.Column('created_at',sa.DateTime(timezone=True),nullable=False,index=True)).create(op.get_bind(),checkfirst=True)
    sa.Table('access_deliveries',meta,
        sa.Column('request_id',sa.Integer(),primary_key=True),
        sa.Column('status',sa.String(24),nullable=False),
        sa.Column('updated_at',sa.DateTime(timezone=True),nullable=False),
        sa.Column('last_error',sa.String(64))).create(op.get_bind(),checkfirst=True)


def downgrade():
    for name in ('access_deliveries','revenue_events','customer_acquisitions'):
        op.drop_table(name)
