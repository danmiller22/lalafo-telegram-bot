from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    false,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Apartment(Base):
    __tablename__ = "apartments"
    __table_args__ = (
        Index(
            "ix_apartment_inventory_fresh",
            "active",
            "publication_status",
            "rooms",
            "last_seen_at",
        ),
        Index(
            "ix_apartment_published_day",
            "publication_status",
            "published_at",
            "seller_type",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    lalafo_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    source_description: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    price: Mapped[int] = mapped_column(Integer, nullable=False)
    rooms: Mapped[str] = mapped_column(String(16), nullable=False)
    district: Mapped[str | None] = mapped_column(String(255))
    city: Mapped[str] = mapped_column(String(100), nullable=False)
    deposit: Mapped[int | None] = mapped_column(Integer)
    no_subletting: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    owner_listing: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    seller_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unknown"
    )
    discovery_priority: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    photo_urls: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    telegram_chat_id: Mapped[int | None] = mapped_column(BigInteger)
    keyboard_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    phone_source_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    availability_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unknown"
    )
    availability_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    availability_reason: Mapped[str | None] = mapped_column(String(64))
    publication_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="discovered"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    payments: Mapped[list["PaymentRequest"]] = relationship(back_populates="apartment")


class TermsConsent(Base):
    __tablename__ = "terms_consents"

    telegram_user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    accepted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    accepted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class ApartmentSearchProfile(Base):
    __tablename__ = "apartment_search_profiles"

    telegram_user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    rooms: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    seller_types: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    districts: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    all_districts: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    max_budget: Mapped[int] = mapped_column(Integer, nullable=False)
    include_current_offers: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    notifications_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="telegram")
    notifications_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class ApartmentMatchDelivery(Base):
    __tablename__ = "apartment_match_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "telegram_user_id", "apartment_id", name="uq_match_user_apartment"
        ),
        Index("ix_match_delivery_due", "status", "next_attempt_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    apartment_id: Mapped[int] = mapped_column(
        ForeignKey("apartments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="notification")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    apartment: Mapped[Apartment] = relationship()


class CustomerFunnelEvent(Base):
    __tablename__ = "customer_funnel_events"
    __table_args__ = (
        Index("ix_funnel_event_name_created", "event_name", "created_at"),
        Index("ix_funnel_user_created", "telegram_user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_name: Mapped[str] = mapped_column(String(40), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="telegram")
    apartment_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class SavedApartment(Base):
    __tablename__ = "saved_apartments"
    __table_args__ = (
        UniqueConstraint(
            "telegram_user_id", "apartment_id", name="uq_saved_user_apartment"
        ),
        Index("ix_saved_user_created", "telegram_user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    apartment_id: Mapped[int] = mapped_column(
        ForeignKey("apartments.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    apartment: Mapped[Apartment] = relationship()


class ApartmentInventoryQueue(Base):
    """A durable, one-time publication reservation for an apartment."""

    __tablename__ = "apartment_inventory_queue"
    __table_args__ = (
        UniqueConstraint("apartment_id", name="uq_inventory_apartment"),
        Index("ix_inventory_due", "status", "scheduled_at"),
        Index("ix_inventory_window", "window_key", "sequence"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    apartment_id: Mapped[int] = mapped_column(
        ForeignKey("apartments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_key: Mapped[str] = mapped_column(String(64), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    apartment: Mapped[Apartment] = relationship()


class RequestedCardPromotion(Base):
    """Explicitly requested cards that may bypass the ordinary 48-hour cooldown."""

    __tablename__ = "requested_card_promotions"
    apartment_id: Mapped[int] = mapped_column(ForeignKey("apartments.id", ondelete="CASCADE"), primary_key=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class RequestedCardPublication(Base):
    """Acknowledged messages, including the initial send, never send attempts."""

    __tablename__ = "requested_card_publications"
    __table_args__ = (
        UniqueConstraint("telegram_chat_id", "telegram_message_id", name="uq_requested_card_receipt"),
        Index("ix_requested_card_publication_day", "published_at", "apartment_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    apartment_id: Mapped[int] = mapped_column(ForeignKey("apartments.id", ondelete="CASCADE"), nullable=False, index=True)
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    telegram_message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    seller_type: Mapped[str] = mapped_column(String(16), nullable=False)
    district: Mapped[str | None] = mapped_column(String(255))
    price: Mapped[int] = mapped_column(Integer, nullable=False)


class ApartmentDiscoveryRun(Base):
    """Lease and outcome for one 00:00/12:00 Bishkek discovery period."""

    __tablename__ = "apartment_discovery_runs"

    period_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="running")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    discovered_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    queued_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class ApartmentPublicationSchedule(Base):
    """Single shared clock and lease for the hourly apartment publisher."""

    __tablename__ = "apartment_publication_schedule"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="idle"
    )
    lease_token: Mapped[str | None] = mapped_column(String(64), unique=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_published_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class PaymentRequest(Base):
    __tablename__ = "payment_requests"
    __table_args__ = (
        UniqueConstraint("telegram_user_id", "apartment_id", name="uq_payment_access"),
        Index("ix_payment_status_created", "status", "created_at"),
        Index("ix_payment_provider_id", "provider_payment_id", unique=True),
        Index("ix_payment_claim_due", "status", "payment_claimed_at"),
        Index(
            "ix_payment_reminder_due",
            "status",
            "payment_reminder_sent_at",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    apartment_id: Mapped[int] = mapped_column(
        ForeignKey("apartments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    username: Mapped[str | None] = mapped_column(String(64))
    first_name: Mapped[str | None] = mapped_column(String(255))
    plan: Mapped[str] = mapped_column(String(16), nullable=False, default="lifetime")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    single_phone_digest: Mapped[str | None] = mapped_column(String(64))
    receipt_file_id: Mapped[str | None] = mapped_column(String(255))
    receipt_file_type: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[int | None] = mapped_column(BigInteger)
    access_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejected_by: Mapped[int | None] = mapped_column(BigInteger)
    admin_message_id: Mapped[int | None] = mapped_column(BigInteger)
    provider_payment_id: Mapped[str | None] = mapped_column(String(64))
    provider_payment_url: Mapped[str | None] = mapped_column(Text)
    provider_expected_amount: Mapped[int | None] = mapped_column(Integer)
    provider_status: Mapped[str | None] = mapped_column(String(32))
    payment_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    admin_notification_token: Mapped[str | None] = mapped_column(String(64))
    admin_notification_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_admin_message_id: Mapped[int | None] = mapped_column(BigInteger)
    provider_admin_notification_token: Mapped[str | None] = mapped_column(String(64))
    provider_admin_notification_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payment_reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payment_reminder_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    apartment: Mapped[Apartment] = relationship(back_populates="payments")


class PaymentHistory(Base):
    """Immutable ledger of verified payments, independent of checkout cleanup."""

    __tablename__ = "payment_history"
    __table_args__ = (
        Index("ix_payment_history_user_paid", "telegram_user_id", "paid_at"),
        Index("ix_payment_history_provider_id", "provider_payment_id", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    payment_request_id: Mapped[int] = mapped_column(Integer, nullable=False)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    username: Mapped[str | None] = mapped_column(String(64))
    first_name: Mapped[str | None] = mapped_column(String(255))
    apartment_id: Mapped[int] = mapped_column(Integer, nullable=False)
    plan: Mapped[str] = mapped_column(String(16), nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    provider_payment_id: Mapped[str] = mapped_column(String(64), nullable=False)
    paid_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    access_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SupportTicket(Base):
    __tablename__ = "support_tickets"
    __table_args__ = (
        Index("ix_support_ticket_status_created", "status", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    username: Mapped[str | None] = mapped_column(String(64))
    first_name: Mapped[str | None] = mapped_column(String(255))
    question: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    admin_message_id: Mapped[int | None] = mapped_column(BigInteger)
    answer: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    answered_by: Mapped[int | None] = mapped_column(BigInteger)


class WantedAd(Base):
    __tablename__ = "wanted_ads"
    __table_args__ = (Index("ix_wanted_ads_status_created", "status", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    username: Mapped[str | None] = mapped_column(String(64))
    first_name: Mapped[str | None] = mapped_column(String(255))
    rooms: Mapped[str] = mapped_column(String(32), nullable=False)
    district: Mapped[str] = mapped_column(String(255), nullable=False)
    budget: Mapped[int] = mapped_column(Integer, nullable=False)
    move_in: Mapped[str] = mapped_column(String(100), nullable=False)
    tenants: Mapped[str] = mapped_column(String(255), nullable=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False)
    contact: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="awaiting_payment"
    )
    admin_message_id: Mapped[int | None] = mapped_column(BigInteger)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[int | None] = mapped_column(BigInteger)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejected_by: Mapped[int | None] = mapped_column(BigInteger)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WantedPayment(Base):
    __tablename__ = "wanted_payments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    wanted_ad_id: Mapped[int] = mapped_column(ForeignKey("wanted_ads.id"), nullable=False, index=True)
    provider_payment_id: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="created")
    payment_url: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    admin_notification_status: Mapped[str | None] = mapped_column(String(16))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class XPayConfig(Base):
    __tablename__ = "xpay_config"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    encrypted_credentials: Mapped[str] = mapped_column(Text, nullable=False)


class XPayAttempt(Base):
    __tablename__ = "xpay_attempts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    request_id: Mapped[int | None] = mapped_column(ForeignKey("payment_requests.id"), index=True)
    wanted_ad_id: Mapped[int | None] = mapped_column(ForeignKey("wanted_ads.id"), index=True)
    provider_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    payment_url: Mapped[str | None] = mapped_column(Text)
    expected_amount: Mapped[int] = mapped_column(Integer, nullable=False)
    checkout_plan: Mapped[str | None] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="creating")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DailyFeaturedPublication(Base):
    __tablename__ = "daily_featured_publications"
    __table_args__ = (
        UniqueConstraint("business_date", "slot", name="uq_featured_business_slot"),
        UniqueConstraint("managed_lalafo_ad_id", name="uq_featured_managed_ad"),
        Index("ix_featured_business_date", "business_date"),
        Index("ix_featured_campaign_status", "campaign_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    business_date: Mapped[date] = mapped_column(Date, nullable=False)
    slot: Mapped[int] = mapped_column(Integer, nullable=False)
    source_apartment_id: Mapped[int | None] = mapped_column(
        ForeignKey("apartments.id"), nullable=True, index=True
    )
    source_lalafo_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    managed_lalafo_temp_id: Mapped[int | None] = mapped_column(BigInteger)
    managed_lalafo_ad_id: Mapped[int | None] = mapped_column(BigInteger)
    managed_lalafo_ad_url: Mapped[str | None] = mapped_column(Text)
    campaign_id: Mapped[str | None] = mapped_column(String(100))
    campaign_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="not_started"
    )
    campaign_daily_budget: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    managed_lalafo_uploaded_photos: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    lalafo_publication_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="reserved"
    )
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    telegram_chat_id: Mapped[int | None] = mapped_column(BigInteger)
    last_telegram_repeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    new_ad_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expiring_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deactivated_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class FeaturedCandidate(Base):
    __tablename__ = "featured_candidates"
    __table_args__ = (
        UniqueConstraint("business_date", "source_lalafo_id", name="uq_featured_candidate_source"),
        Index("ix_featured_candidate_date_status", "business_date", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    business_date: Mapped[date] = mapped_column(Date, nullable=False)
    source_apartment_id: Mapped[int | None] = mapped_column(
        ForeignKey("apartments.id"), nullable=True, index=True
    )
    source_lalafo_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    source_payload: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="suggested")
    selected_slot: Mapped[int | None] = mapped_column(Integer)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class FeaturedReviewState(Base):
    __tablename__ = "featured_review_state"

    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    last_update_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class LalafoAutoReplyJob(Base):
    __tablename__ = "lalafo_auto_reply_jobs"
    __table_args__ = (
        UniqueConstraint("ack", name="uq_lalafo_auto_reply_job_ack"),
        Index(
            "ix_lalafo_auto_reply_jobs_ready",
            "status",
            "next_attempt_at",
            "source",
            "inbound_time",
        ),
        Index(
            "ix_lalafo_auto_reply_jobs_chat_order",
            "chat_key",
            "inbound_time",
            "created_at",
            "inbound_key",
        ),
    )

    inbound_key: Mapped[str] = mapped_column(String(600), primary_key=True)
    chat_key: Mapped[str] = mapped_column(String(512), nullable=False)
    inbound_id: Mapped[str] = mapped_column(String(255), nullable=False)
    inbound_time: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ack: Mapped[str] = mapped_column(String(36), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    needs_reconcile: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    first_attempt_at: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class LalafoAutoReplyCursor(Base):
    __tablename__ = "lalafo_auto_reply_cursors"

    chat_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    message_id: Mapped[str] = mapped_column(String(255), nullable=False)
    message_time: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class LalafoAutoReplyMeta(Base):
    __tablename__ = "lalafo_auto_reply_meta"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class PersonalMatchReservation(Base):
    __tablename__ = "personal_match_reservations"
    __table_args__ = (UniqueConstraint("delivery_id", name="uq_personal_delivery"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    payment_history_id: Mapped[int] = mapped_column(
        ForeignKey("payment_history.id"), nullable=False, index=True
    )
    delivery_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class RentalFeedState(Base):
    """Durable daily market snapshot and deduplicated feed-monitor state."""
    __tablename__ = "rental_feed_state"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class CustomerAcquisition(Base):
    __tablename__ = 'customer_acquisitions'
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    apartment_id: Mapped[int | None] = mapped_column(Integer)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class RevenueEvent(Base):
    __tablename__ = 'revenue_events'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    event_name: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    apartment_id: Mapped[int | None] = mapped_column(Integer)
    request_id: Mapped[int | None] = mapped_column(Integer)
    plan: Mapped[str | None] = mapped_column(String(32))
    reason: Mapped[str | None] = mapped_column(String(64))
    amount: Mapped[int | None] = mapped_column(Integer)
    dedupe_key: Mapped[str | None] = mapped_column(String(128), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)


class AccessDelivery(Base):
    __tablename__ = 'access_deliveries'
    request_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default='pending')
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(64))


class AdPlacement(Base):
    """Immutable data of a placement started in the advertising Mini App."""

    __tablename__ = "ad_placements"
    draft_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    wanted_ad_id: Mapped[int] = mapped_column(ForeignKey("wanted_ads.id", ondelete="CASCADE"), unique=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    seller_type: Mapped[str | None] = mapped_column(String(16))
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    photos: Mapped[list] = mapped_column(JSON, nullable=False)
