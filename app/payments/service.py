from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.payment_plans import SINGLE_PLAN
from app.payments.single_contact import contact_view
from app.models import Apartment, PaymentRequest
from app.listing_lifecycle import listing_expired
from app.payments.repository import ApartmentRepository, PaymentRepository, PaymentSubmission


@dataclass(frozen=True)
class ContactResult:
    status: str
    apartment: Apartment | None
    plan: str | None = None
    access_expires_at: datetime | None = None
    payment_request_id: int | None = None


class PaymentService:
    def __init__(
        self, apartments: ApartmentRepository, payments: PaymentRepository, *, admin_user_id: int
    ) -> None:
        self.apartments = apartments
        self.payments = payments
        self.admin_user_id = admin_user_id

    async def contact_status(self, user_id: int, apartment_id: int) -> ContactResult:
        apartment = await self.apartments.get(apartment_id)
        managed_source = bool(
            apartment is not None
            and await self.payments.is_active_managed_source(apartment.id)
        )
        if (
            apartment is None
            or not apartment.phone
            or apartment.availability_status == "unavailable"
            or (listing_expired(apartment) and not managed_source)
        ):
            return ContactResult("unavailable", apartment)
        weekly = await self.payments.active_weekly_access(user_id)
        if weekly is not None:
            return ContactResult(
                "approved", apartment, weekly.plan, weekly.access_expires_at,
                getattr(weekly, "payment_request_id", None) or getattr(weekly, "id", None),
            )
        personal = await self.payments.active_personal_access(user_id)
        if personal is not None:
            return ContactResult("approved", apartment, personal.plan, personal.access_expires_at)
        request = await self.payments.get_access(user_id, apartment_id)
        if request is not None:
            if request.status == "approved" and request.plan == SINGLE_PLAN:
                view = contact_view(request, apartment)
                if view is None:
                    return ContactResult("unavailable", apartment, SINGLE_PLAN)
                return ContactResult("approved", view, SINGLE_PLAN, payment_request_id=request.id)
            if request.status in {"approved", "prepared"}:
                return ContactResult("unpaid", apartment)
            return ContactResult(
                request.status, apartment, request.plan, request.access_expires_at
            )
        return ContactResult("unpaid", apartment)

    async def begin_payment(
        self,
        *,
        user_id: int,
        apartment_id: int,
        username: str | None,
        first_name: str | None,
        plan: str,
    ) -> PaymentSubmission:
        return await self.payments.submit(
            user_id=user_id,
            apartment_id=apartment_id,
            username=username,
            first_name=first_name,
            plan=plan,
        )

    async def submit_payment(
        self,
        *,
        user_id: int,
        apartment_id: int,
        username: str | None,
        first_name: str | None,
    ) -> PaymentSubmission:
        return await self.payments.submit(
            user_id=user_id,
            apartment_id=apartment_id,
            username=username,
            first_name=first_name,
        )


    async def decide(self, request_id: int, *, approve: bool, actor_id: int, expected_admin_message_id: int | None = None) -> str:
        if not self.admin_user_id or actor_id != self.admin_user_id:
            return "forbidden"
        return await self.payments.decide(request_id, approve=approve, admin_id=actor_id, expected_admin_message_id=expected_admin_message_id)

    async def get_request(self, request_id: int) -> PaymentRequest | None:
        return await self.payments.get_request(request_id)
