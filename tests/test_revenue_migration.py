"""Revenue telemetry migrations never rewrite customer entitlements or money."""
from datetime import datetime,timedelta,timezone
import importlib.util
from pathlib import Path
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models import Base,Apartment,PaymentRequest,PaymentHistory


def test_revenue_migration_preserves_pre_change_weekly_purchase(monkeypatch):
    path=Path(__file__).parents[1]/'alembic/versions/0043_revenue_funnel.py'
    spec=importlib.util.spec_from_file_location('revenue_migration',path)
    migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
    engine=sa.create_engine('sqlite:///:memory:')
    now=datetime.now(timezone.utc)
    try:
        with engine.begin() as connection:
            Base.metadata.create_all(connection)
            monkeypatch.setattr(migration,'op',Operations(MigrationContext.configure(connection)))
            migration.downgrade()
            connection.execute(Apartment.__table__.insert().values(id=1,lalafo_id=1,source_url='https://lalafo.kg/bishkek/ads/id-1',
                phone='+996555111111',fingerprint='migration-proof',price=30000,rooms='1',city='Бишкек'))
            connection.execute(PaymentRequest.__table__.insert().values(id=1,telegram_user_id=1,apartment_id=1,
                plan='weekly_7d',status='approved',approved_at=now,access_expires_at=now+timedelta(days=7),provider_expected_amount=399))
            connection.execute(PaymentHistory.__table__.insert().values(payment_request_id=1,telegram_user_id=1,apartment_id=1,
                plan='weekly_7d',amount=399,provider_payment_id='before-499-price',paid_at=now,access_expires_at=now+timedelta(days=7)))
            before=connection.execute(sa.text('SELECT * FROM payment_history')).mappings().all()
            migration.upgrade();migration.upgrade()
            assert connection.execute(sa.text('SELECT * FROM payment_history')).mappings().all()==before
            assert connection.scalar(sa.text('SELECT provider_expected_amount FROM payment_requests'))==399
            migration.downgrade();migration.upgrade()
            assert connection.execute(sa.text('SELECT * FROM payment_history')).mappings().all()==before
    finally:engine.dispose()
