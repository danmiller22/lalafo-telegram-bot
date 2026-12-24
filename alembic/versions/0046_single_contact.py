"""Bind previously approved single purchases to their current contact."""
from hashlib import sha256
import re

from alembic import op
import sqlalchemy as sa

revision = "0046_single_contact"
down_revision = "0045_ad_payment_notifications"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if "single_phone_digest" not in {c["name"] for c in sa.inspect(bind).get_columns("payment_requests")}:
        op.add_column("payment_requests", sa.Column("single_phone_digest", sa.String(64), nullable=True))
    rows = bind.execute(sa.text("""
        SELECT p.id, a.phone FROM payment_requests p JOIN apartments a ON p.apartment_id=a.id
        WHERE p.status='approved' AND p.plan='single_contact' AND p.single_phone_digest IS NULL
    """)).all()
    for request_id, phone in rows:
        digits = re.sub(r"\D", "", phone or "")
        if len(digits) == 10 and digits.startswith("0"):
            digits = digits[1:]
        if len(digits) == 9:
            digits = "996" + digits
        if len(digits) == 12 and digits.startswith("996"):
            bind.execute(sa.text("UPDATE payment_requests SET single_phone_digest=:digest WHERE id=:id"),
                         {"digest": sha256(("+" + digits).encode()).hexdigest(), "id": request_id})


def downgrade():
    op.drop_column("payment_requests", "single_phone_digest")
