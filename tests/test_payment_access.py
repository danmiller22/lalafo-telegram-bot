from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, update

from app.payments.service import PaymentService
from app.models import Apartment, PaymentHistory, PaymentRequest
from app.payment_plans import MONTH_PLAN, WEEK_PLAN
from app.lalafo.models import PHONE_SOURCE_VERSION
from app.telegram.keyboards import APARTMENT_KEYBOARD_VERSION
from tests.helpers import make_ad


@pytest.mark.asyncio
async def test_payment_state_machine(repositories, service):
    apartments, payments, _ = repositories
    apartment = await apartments.upsert_discovered(make_ad())

    denied = await service.contact_status(100, apartment.id)
    assert denied.status == "unpaid"

    first = await service.begin_payment(
        user_id=100,
        apartment_id=apartment.id,
        username="buyer",
        first_name="Buyer",
        plan=WEEK_PLAN,
    )
    assert first.outcome == "created"
    duplicate = await service.begin_payment(
        user_id=100,
        apartment_id=apartment.id,
        username="buyer",
        first_name="Buyer",
        plan=WEEK_PLAN,
    )
    assert duplicate.outcome == "awaiting_receipt"
    assert (await service.contact_status(100, apartment.id)).status == "awaiting_receipt"
    claim = await payments.mark_payment_claimed(user_id=100, apartment_id=apartment.id)
    assert claim is not None
    assert (await service.contact_status(100, apartment.id)).status == "pending"

    assert await service.decide(first.request.id, approve=True, actor_id=111) == "forbidden"
    assert await service.decide(first.request.id, approve=True, actor_id=999) == "approved"
    assert await service.decide(first.request.id, approve=False, actor_id=999) == "already_approved"
    approved = await service.contact_status(100, apartment.id)
    assert approved.status == "approved"
    assert approved.apartment.phone == "+996555123456"
    assert approved.access_expires_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("prepare_only", [False, True])
@pytest.mark.parametrize("plan", [WEEK_PLAN, MONTH_PLAN])
async def test_repeated_checkout_cannot_reset_approved_access(repositories, service, prepare_only, plan):
    apartments, payments, _ = repositories
    first = await apartments.upsert_discovered(make_ad(lalafo_id=99001))
    second = await apartments.upsert_discovered(make_ad(lalafo_id=99002))
    initial = await payments.submit(user_id=990, apartment_id=first.id,
        username=None, first_name="Buyer", plan=plan)
    await payments.mark_payment_claimed(user_id=990, apartment_id=first.id)
    assert await service.decide(initial.request.id, approve=True, actor_id=999) == "approved"
    expiry = (await service.contact_status(990, first.id)).access_expires_at
    repeated = await payments.submit(user_id=990, apartment_id=first.id,
        username=None, first_name="Buyer", plan=plan, prepare_only=prepare_only)
    assert repeated.outcome == "approved"
    assert repeated.request.access_expires_at == expiry
    assert (await service.contact_status(990, second.id)).status == "approved"


@pytest.mark.asyncio
async def test_one_weekly_approval_closes_parallel_claims_without_duplicate_revenue(
    repositories, service
):
    apartments, payments, sessions = repositories
    first = await apartments.upsert_discovered(make_ad(lalafo_id=99011))
    second = await apartments.upsert_discovered(make_ad(lalafo_id=99012))
    first_checkout = await service.begin_payment(
        user_id=993, apartment_id=first.id, username="buyer",
        first_name="Buyer", plan=WEEK_PLAN,
    )
    second_checkout = await service.begin_payment(
        user_id=993, apartment_id=second.id, username="buyer",
        first_name="Buyer", plan=WEEK_PLAN,
    )
    await payments.mark_payment_claimed(user_id=993, apartment_id=first.id)
    await payments.mark_payment_claimed(user_id=993, apartment_id=second.id)

    assert await service.decide(
        first_checkout.request.id, approve=True, actor_id=999
    ) == "approved"
    assert (await payments.get_request(second_checkout.request.id)).status == "approved"
    assert await service.decide(
        second_checkout.request.id, approve=True, actor_id=999
    ) == "already_approved"
    assert (await service.contact_status(993, second.id)).status == "approved"
    async with sessions() as session:
        assert await session.scalar(select(func.count(PaymentHistory.id))) == 1


@pytest.mark.asyncio
async def test_lifetime_499_survives_checkout_reset_but_not_rejection(repositories, service):
    apartments, payments, sessions = repositories
    first = await apartments.upsert_discovered(make_ad(lalafo_id=99003))
    second = await apartments.upsert_discovered(make_ad(lalafo_id=99004))
    initial = await payments.submit(user_id=991, apartment_id=first.id,
        username=None, first_name="Buyer", plan=WEEK_PLAN)
    await payments.mark_payment_claimed(user_id=991, apartment_id=first.id)
    assert await service.decide(initial.request.id, approve=True, actor_id=999) == "approved"
    # Reproduce a delayed checkout arriving after administrator approval.
    async with sessions.begin() as session:
        await session.execute(update(PaymentRequest).where(PaymentRequest.id == initial.request.id)
            .values(status="awaiting_receipt", approved_at=None, access_expires_at=None))
    recovered = await service.contact_status(991, second.id)
    assert recovered.status == "approved"
    assert recovered.access_expires_at is None
    assert (await service.contact_status(992, second.id)).status == "unpaid"
    async with sessions.begin() as session:
        await session.execute(update(PaymentRequest).where(PaymentRequest.id == initial.request.id)
            .values(status="rejected"))
    assert (await service.contact_status(991, second.id)).status == "unpaid"
    async with sessions.begin() as session:
        await session.execute(update(PaymentRequest).where(PaymentRequest.id == initial.request.id)
            .values(status="awaiting_receipt"))
        await session.execute(update(PaymentHistory)
            .where(PaymentHistory.payment_request_id == initial.request.id)
            .values(access_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    assert (await service.contact_status(991, second.id)).status != "approved"


@pytest.mark.asyncio
async def test_verified_finik_payment_grants_access_without_admin_review(
    repositories, service
):
    apartments, payments, _ = repositories
    apartment = await apartments.upsert_discovered(make_ad(lalafo_id=9191))
    submission = await service.begin_payment(
        user_id=9191,
        apartment_id=apartment.id,
        username="finik_user",
        first_name="Finik",
        plan=WEEK_PLAN,
    )
    request = await payments.prepare_provider_payment(submission.request.id, "payment-9191")
    assert request.provider_payment_id == "payment-9191"

    mismatch, _ = await payments.apply_provider_result(
        "payment-9191", succeeded=True, amount=1
    )
    assert mismatch == "amount_mismatch"
    assert (await service.contact_status(9191, apartment.id)).status == "awaiting_receipt"

    approved_outcome, _ = await payments.apply_provider_result(
        "payment-9191", succeeded=True, amount=499
    )
    assert approved_outcome == "approved"
    approved = await service.contact_status(9191, apartment.id)
    assert approved.status == "approved"
    expiry = approved.access_expires_at
    assert expiry is None
    repeated, _ = await payments.apply_provider_result(
        "payment-9191", succeeded=True, amount=499
    )
    assert repeated == "already_approved"
    async with repositories[2]() as session:
        history_count = await session.scalar(select(func.count(PaymentHistory.id)))
        history = await session.scalar(select(PaymentHistory))
    assert history_count == 1
    assert history is not None
    assert history.telegram_user_id == 9191
    assert history.plan == WEEK_PLAN
    assert history.provider_payment_id == "payment-9191"
    assert history.access_expires_at == expiry


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("succeeded", "amount", "expected"),
    [(True, 499, "approved"), (True, 1, "amount_mismatch"), (False, None, "failed")],
)
async def test_terminal_finik_callback_discards_checkout_url(
    repositories, service, succeeded, amount, expected
):
    apartments, payments, _ = repositories
    apartment = await apartments.upsert_discovered(make_ad(lalafo_id=9192))
    submission = await service.begin_payment(
        user_id=9192,
        apartment_id=apartment.id,
        username=None,
        first_name="Finik",
        plan=WEEK_PLAN,
    )
    await payments.prepare_provider_payment(submission.request.id, "payment-9192")
    assert await payments.set_provider_payment_url(
        submission.request.id,
        "https://qr.finik.kg/temporary-9192",
        payment_id="payment-9192",
    )

    outcome, _ = await payments.apply_provider_result(
        "payment-9192", succeeded=succeeded, amount=amount
    )

    assert outcome == expected
    stored = await payments.get_request(submission.request.id)
    assert stored.provider_payment_url is None


@pytest.mark.asyncio
async def test_verified_payment_discards_parallel_checkout_urls(repositories, service):
    apartments, payments, _ = repositories
    first = await apartments.upsert_discovered(make_ad(lalafo_id=9193))
    second = await apartments.upsert_discovered(make_ad(lalafo_id=9194))
    first_request = await service.begin_payment(
        user_id=9193, apartment_id=first.id, username=None,
        first_name="Finik", plan=WEEK_PLAN,
    )
    second_request = await service.begin_payment(
        user_id=9193, apartment_id=second.id, username=None,
        first_name="Finik", plan=WEEK_PLAN,
    )
    for request, payment_id in (
        (first_request.request, "payment-9193-a"),
        (second_request.request, "payment-9193-b"),
    ):
        await payments.prepare_provider_payment(request.id, payment_id)
        assert await payments.set_provider_payment_url(
            request.id,
            f"https://qr.finik.kg/{payment_id}",
            payment_id=payment_id,
        )

    outcome, _ = await payments.apply_provider_result(
        "payment-9193-a", succeeded=True, amount=499
    )

    assert outcome == "approved"
    assert (await payments.get_request(first_request.request.id)).provider_payment_url is None
    sibling = await payments.get_request(second_request.request.id)
    assert sibling.status == "approved"
    assert sibling.provider_payment_url is None


@pytest.mark.asyncio
async def test_open_checkout_is_kept_on_the_selected_apartment(
    repositories, service
):
    apartments, payments, _ = repositories
    first_apartment = await apartments.upsert_discovered(make_ad(lalafo_id=9301))
    second_apartment = await apartments.upsert_discovered(make_ad(lalafo_id=9302))
    first = await service.begin_payment(
        user_id=9300,
        apartment_id=first_apartment.id,
        username="same_customer",
        first_name="Same",
        plan=WEEK_PLAN,
    )
    await payments.prepare_provider_payment(first.request.id, "stable-payment")

    second = await service.begin_payment(
        user_id=9300,
        apartment_id=second_apartment.id,
        username="same_customer",
        first_name="Same",
        plan=WEEK_PLAN,
    )

    assert second.request.id != first.request.id
    assert second.request.apartment_id == second_apartment.id
    assert second.request.provider_payment_id is None


@pytest.mark.asyncio
async def test_one_customer_reuses_checkout_across_apartment_cards(
    repositories, service
):
    apartments, payments, _ = repositories
    first_apartment = await apartments.upsert_discovered(make_ad(lalafo_id=9311))
    second_apartment = await apartments.upsert_discovered(make_ad(lalafo_id=9312))
    first = await service.begin_payment(
        user_id=9310, apartment_id=first_apartment.id,
        username="same_customer", first_name="Same", plan=WEEK_PLAN,
    )
    await payments.prepare_provider_payment(
        first.request.id, "shared-payment", configuration_id="merchant"
    )
    await payments.set_provider_payment_url(
        first.request.id, "https://qr.finik.kg/shared",
        configuration_id="merchant", payment_id="shared-payment",
    )
    await service.begin_payment(
        user_id=9310, apartment_id=second_apartment.id,
        username="same_customer", first_name="Same", plan=WEEK_PLAN,
    )

    reusable = await payments.reusable_provider_checkout(
        user_id=9310, plan=WEEK_PLAN, configuration_id="merchant"
    )

    assert reusable is not None
    assert reusable.id == first.request.id
    assert reusable.provider_payment_url == "https://qr.finik.kg/shared"


@pytest.mark.asyncio
async def test_finik_link_is_rotated_after_merchant_change(repositories, service):
    apartments, payments, _ = repositories
    apartment = await apartments.upsert_discovered(make_ad(lalafo_id=9292))
    submission = await service.begin_payment(
        user_id=9292,
        apartment_id=apartment.id,
        username="merchant_migration",
        first_name="Migration",
        plan=WEEK_PLAN,
    )
    old = await payments.prepare_provider_payment(
        submission.request.id,
        "old-payment",
        configuration_id="old-account",
    )
    await payments.set_provider_payment_url(
        old.id,
        "https://qr.finik.kg/old-link",
        configuration_id="old-account",
    )

    rotated = await payments.prepare_provider_payment(
        old.id,
        "new-payment",
        configuration_id="corporate-account",
    )
    assert rotated.provider_payment_id == "new-payment"
    assert rotated.provider_payment_url is None
    assert rotated.provider_status == "created:corporate-account"

    repeated = await payments.prepare_provider_payment(
        old.id,
        "must-not-replace",
        configuration_id="corporate-account",
    )
    assert repeated.provider_payment_id == "new-payment"


@pytest.mark.asyncio
async def test_submitted_request_can_be_rejected_by_admin(repositories, service):
    apartments, payments, _ = repositories
    apartment = await apartments.upsert_discovered(make_ad(lalafo_id=222))
    submission = await service.begin_payment(
        user_id=200,
        apartment_id=apartment.id,
        username=None,
        first_name="No username",
        plan=WEEK_PLAN,
    )
    await payments.mark_payment_claimed(user_id=200, apartment_id=apartment.id)
    assert await service.decide(
        submission.request.id, approve=False, actor_id=999
    ) == "rejected"
    assert (await service.contact_status(200, apartment.id)).status == "rejected"


@pytest.mark.asyncio
async def test_missing_apartment_is_denied_but_inactive_card_remains_payable(
    repositories, service
):
    apartments, payments, _ = repositories
    assert (await service.contact_status(1, 999999)).status == "unavailable"
    apartment = await apartments.upsert_discovered(make_ad(lalafo_id=333))
    await apartments.mark_inactive(apartment.id)
    assert (await service.contact_status(1, apartment.id)).status == "unpaid"
    submission = await service.begin_payment(
        user_id=1,
        apartment_id=apartment.id,
        username=None,
        first_name="User",
        plan=WEEK_PLAN,
    )
    assert submission.outcome == "created"


@pytest.mark.asyncio
async def test_pending_submission_admin_notification_is_reserved_once(repositories, service):
    apartments, payments, _ = repositories
    apartment = await apartments.upsert_discovered(make_ad(lalafo_id=444))
    submission = await service.begin_payment(
        user_id=300,
        apartment_id=apartment.id,
        username="buyer",
        first_name="Buyer",
        plan=WEEK_PLAN,
    )
    await payments.mark_payment_claimed(user_id=300, apartment_id=apartment.id)

    assert await payments.claim_admin_notification(submission.request.id) is True
    assert await payments.claim_admin_notification(submission.request.id) is False
    await payments.finish_admin_notification(submission.request.id, 555)

    request = await payments.get_request(submission.request.id)
    assert request is not None
    assert request.status == "pending"
    assert request.admin_message_id == 555


@pytest.mark.asyncio
async def test_payment_claim_is_pending_before_delay(repositories, service):
    apartments, payments, _ = repositories
    apartment = await apartments.upsert_discovered(make_ad(lalafo_id=446))
    submission = await service.begin_payment(
        user_id=302,
        apartment_id=apartment.id,
        username="buyer",
        first_name="Buyer",
        plan=WEEK_PLAN,
    )

    first = await payments.mark_payment_claimed(
        user_id=302, apartment_id=apartment.id
    )
    repeated = await payments.mark_payment_claimed(
        user_id=302, apartment_id=apartment.id
    )

    assert first is not None
    assert first.id == submission.request.id
    assert first.status == "pending"
    assert first.receipt_file_id is None
    assert repeated is not None
    assert repeated.id == first.id
    assert repeated.status == "pending"
    assert (await service.contact_status(302, apartment.id)).status == "pending"
    async with repositories[2]() as session:
        assert await session.scalar(select(func.count(PaymentHistory.id))) == 0


@pytest.mark.asyncio
async def test_single_number_plan_is_not_available(repositories, service):
    apartments, payments, _ = repositories
    apartment = await apartments.upsert_discovered(make_ad(lalafo_id=445))

    with pytest.raises(ValueError, match="Unsupported access plan"):
        await service.begin_payment(
            user_id=301,
            apartment_id=apartment.id,
            username=None,
            first_name="Buyer",
            plan="single",
        )


@pytest.mark.asyncio
async def test_monthly_access_unlocks_all_apartments(repositories, service):
    apartments, payments, _ = repositories
    first = await apartments.upsert_discovered(make_ad(lalafo_id=451))
    second = await apartments.upsert_discovered(
        make_ad(lalafo_id=452, phone="+996555000452")
    )
    submission = await service.begin_payment(
        user_id=451,
        apartment_id=first.id,
        username="monthly",
        first_name="Monthly",
        plan=MONTH_PLAN,
    )
    await payments.mark_payment_claimed(user_id=451, apartment_id=first.id)
    assert await service.decide(
        submission.request.id, approve=True, actor_id=999
    ) == "approved"
    access = await service.contact_status(451, second.id)
    assert access.status == "approved"
    assert access.plan == MONTH_PLAN
    assert access.access_expires_at is not None


@pytest.mark.asyncio
async def test_lifetime_999_unlocks_all_contacts_and_survives_checkout_cleanup(repositories, service):
    from app.payment_plans import LIFETIME_PLAN, plan_price
    from app.models import PaymentHistory
    from sqlalchemy import delete, select
    apartments, payments, sessions = repositories
    first = await apartments.upsert_discovered(make_ad(lalafo_id=991001))
    second = await apartments.upsert_discovered(make_ad(lalafo_id=991002,phone='+996555000002'))
    submission = await service.begin_payment(user_id=991001, apartment_id=first.id,
        username=None, first_name='Test', plan=LIFETIME_PLAN)
    await payments.mark_payment_claimed(user_id=991001, apartment_id=first.id)
    assert await service.decide(submission.request.id,approve=True,actor_id=999) == 'approved'
    access = await service.contact_status(991001,second.id)
    assert access.status == 'approved' and access.plan == LIFETIME_PLAN
    assert access.access_expires_at is None and plan_price(LIFETIME_PLAN)==999
    async with sessions.begin() as session:
        ledger=await session.scalar(select(PaymentHistory).where(PaymentHistory.telegram_user_id==991001))
        assert ledger.amount==999 and ledger.access_expires_at is None
        await session.execute(delete(PaymentRequest).where(PaymentRequest.id==submission.request.id))
    assert (await service.contact_status(991001,second.id)).status == 'approved'


@pytest.mark.asyncio
async def test_legacy_dated_week_unlocks_every_apartment_and_expires(repositories, service):
    apartments, payments, sessions = repositories
    first = await apartments.upsert_discovered(make_ad(lalafo_id=601))
    second = await apartments.upsert_discovered(make_ad(lalafo_id=602, phone="+996555000002"))
    submission = await service.begin_payment(
        user_id=700,
        apartment_id=first.id,
        username="weekly",
        first_name="Weekly",
        plan=WEEK_PLAN,
    )
    await payments.mark_payment_claimed(user_id=700, apartment_id=first.id)
    assert await service.decide(
        submission.request.id, approve=True, actor_id=999
    ) == "approved"

    # A weekly grant issued before the tariff change keeps its recorded dates.
    async with sessions.begin() as session:
        for model in (PaymentRequest, PaymentHistory):
            column = model.id if model is PaymentRequest else model.payment_request_id
            await session.execute(update(model).where(column == submission.request.id)
                .values(access_expires_at=datetime.now(timezone.utc) + timedelta(days=3)))

    access = await service.contact_status(700, second.id)
    assert access.status == "approved"
    assert access.apartment.id == second.id
    assert access.access_expires_at is not None

    async with sessions.begin() as session:
        await session.execute(
            update(PaymentRequest)
            .where(PaymentRequest.id == submission.request.id)
            .values(access_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
    async with sessions.begin() as session:
        await session.execute(update(PaymentHistory)
            .where(PaymentHistory.payment_request_id == submission.request.id)
            .values(access_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    assert (await service.contact_status(700, second.id)).status == "unpaid"


@pytest.mark.asyncio
async def test_published_apartment_blocks_id_and_fingerprint_duplicates(repositories):
    apartments, payments, _ = repositories
    original = make_ad(lalafo_id=555)
    apartment = await apartments.upsert_discovered(original)

    assert await apartments.is_duplicate(original) is False
    await apartments.mark_published(apartment.id, chat_id=-100123, message_id=77)

    published = await apartments.get(apartment.id)
    assert published is not None
    assert published.keyboard_version == APARTMENT_KEYBOARD_VERSION
    assert published.phone_source_version == PHONE_SOURCE_VERSION

    assert await apartments.is_duplicate(original) is True
    assert await apartments.is_duplicate(make_ad(lalafo_id=556)) is True
    # One realtor phone may legitimately represent several different units.
    assert await apartments.is_duplicate(
        make_ad(lalafo_id=557, price=30000, district="Другой район")
    ) is False
    assert await apartments.published_lalafo_ids([555, 999]) == {555}
    assert await apartments.repostable_lalafo_ids([555, 999], after_hours=0) == {555}
    repostable = await apartments.repostable_lalafo_publications(
        [555, 999], after_hours=0
    )
    assert set(repostable) == {555}
    assert repostable[555] is not None
    assert await apartments.repostable_lalafo_ids([555, 999], after_hours=24) == set()


@pytest.mark.asyncio
async def test_forwarded_card_resolves_after_new_code_cycle_reset(repositories):
    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(
        make_ad(lalafo_id=558, rooms="1", district="Восток-5", price=30_000)
    )
    apartment = await apartments.mark_published(
        apartment.id, chat_id=-100123, message_id=78
    )
    async with sessions.begin() as session:
        await session.execute(
            update(Apartment)
            .where(Apartment.id == apartment.id)
            .values(publication_status="discovered", active=False)
        )

    resolved = await apartments.find_forwarded_card(
        rooms="1",
        district="Восток-5",
        price=30_000,
        origin_date=apartment.published_at,
    )

    assert resolved is not None
    assert resolved.id == apartment.id


@pytest.mark.asyncio
async def test_published_apartment_blocks_district_alias_and_reused_photo_duplicates(repositories):
    apartments, payments, _ = repositories
    original = make_ad(
        lalafo_id=8001,
        rooms="studio",
        district="Восток-5",
        price=20_000,
        photo_urls=[
            "https://img.example/first-photo-12345.jpg",
            "https://img.example/second-photo-12345.jpg",
        ],
    )
    stored = await apartments.upsert_discovered(original)
    await apartments.mark_published(stored.id, chat_id=-100123, message_id=100)
    same_phone = original.model_copy(
        update={"lalafo_id": 8002, "district": "Восток-5 мкр", "photo_urls": []}
    )
    same_photos = original.model_copy(
        update={
            "lalafo_id": 8003,
            "district": "Восток-5 мкр",
            "phone": "+996700000003",
            "photo_urls": [
                "https://cdn.example/first-photo-12345.jpg",
                "https://cdn.example/second-photo-12345.jpg",
            ],
        }
    )
    assert await apartments.is_duplicate(same_phone)
    assert await apartments.is_duplicate(same_photos)
    assert await apartments.duplicate_candidate_ids([same_phone, same_photos]) == {
        8002,
        8003,
    }


@pytest.mark.asyncio
async def test_cover_only_duplicate_is_blocked_in_single_and_bulk_queries(repositories):
    apartments, _, _ = repositories
    original = make_ad(lalafo_id=91001, rooms='studio', district='Токольдош', price=30000,
        photo_urls=['https://img.example/identical-cover-12345.jpeg'])
    stored = await apartments.upsert_discovered(original)
    await apartments.mark_published(stored.id, chat_id=-100123, message_id=200)
    album = original.model_copy(update={'lalafo_id':91002,'photo_urls':[
        *original.photo_urls,'https://img.example/extra-album-photo-456.jpeg']})
    assert await apartments.is_duplicate(album)
    assert await apartments.duplicate_candidate_ids([album]) == {91002}


@pytest.mark.asyncio
async def test_queued_repeat_checks_newer_publication_of_same_apartment(repositories):
    apartments, _, sessions = repositories
    old = make_ad(lalafo_id=92001, photo_urls=['https://img.example/identical-cover-12345.jpeg'])
    stored = await apartments.upsert_discovered(old)
    await apartments.mark_published(stored.id, chat_id=-100123, message_id=201)
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        await session.execute(update(Apartment).where(Apartment.id==stored.id).values(
            published_at=now-timedelta(hours=49)))
    cutoff = now-timedelta(hours=48)
    assert not await apartments.is_duplicate(old, repost_before=cutoff)
    recent = old.model_copy(update={'lalafo_id':92002,'photo_urls':[
        *old.photo_urls,'https://img.example/extra-album-photo-456.jpeg']})
    other = await apartments.upsert_discovered(recent)
    await apartments.mark_published(other.id, chat_id=-100123, message_id=202)
    assert await apartments.is_duplicate(old, repost_before=cutoff)
    assert await apartments.is_duplicate(recent, repost_before=cutoff)


@pytest.mark.asyncio
async def test_499_provider_grant_is_lifetime_and_survives_checkout_cleanup(repositories, service, monkeypatch):
    from sqlalchemy import delete
    from app.payment_plans import plan_price, expires_at_for
    apartments, payments, sessions = repositories
    first = await apartments.upsert_discovered(make_ad(lalafo_id=991101))
    second = await apartments.upsert_discovered(make_ad(lalafo_id=991102))
    submission = await service.begin_payment(user_id=991101, apartment_id=first.id,
        username=None, first_name="Buyer", plan=WEEK_PLAN)
    await payments.prepare_provider_payment(submission.request.id, "lifetime-499")
    assert (await payments.apply_provider_result("lifetime-499", succeeded=True, amount=499))[0] == "approved"
    assert plan_price(WEEK_PLAN) == 499
    assert expires_at_for(WEEK_PLAN, datetime.now(timezone.utc)) is None
    async with sessions.begin() as session:
        ledger = await session.scalar(select(PaymentHistory).where(PaymentHistory.payment_request_id == submission.request.id))
        assert ledger.amount == 499 and ledger.access_expires_at is None
        await session.execute(delete(PaymentRequest).where(PaymentRequest.id == submission.request.id))
    future = datetime.now(timezone.utc) + timedelta(days=3650)
    class FutureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return future.astimezone(tz) if tz else future.replace(tzinfo=None)
    monkeypatch.setattr("app.payments.repository.datetime", FutureClock)
    access = await service.contact_status(991101, second.id)
    assert access.status == "approved" and access.access_expires_at is None


@pytest.mark.asyncio
async def test_previously_issued_399_checkout_remains_valid_after_price_change(repositories, service):
    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad(lalafo_id=991201))
    submission = await service.begin_payment(user_id=991201, apartment_id=apartment.id,
        username=None, first_name='Buyer', plan=WEEK_PLAN)
    await payments.prepare_provider_payment(submission.request.id, 'old-399-checkout')
    async with sessions.begin() as session:
        await session.execute(update(PaymentRequest).where(PaymentRequest.id == submission.request.id)
                              .values(provider_expected_amount=399))
    assert (await payments.apply_provider_result('old-399-checkout', succeeded=True, amount=499))[0] == 'amount_mismatch'
    assert (await payments.apply_provider_result('old-399-checkout', succeeded=True, amount=399))[0] == 'approved'
    async with sessions() as session:
        ledger = await session.scalar(select(PaymentHistory).where(PaymentHistory.payment_request_id == submission.request.id))
        assert ledger.amount == 399


@pytest.mark.asyncio
async def test_manual_approval_records_original_checkout_amount(repositories, service):
    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad(lalafo_id=991202))
    submission = await service.begin_payment(user_id=991202, apartment_id=apartment.id,
        username=None, first_name='Buyer', plan=WEEK_PLAN)
    await payments.prepare_provider_payment(submission.request.id, 'manual-old-499')
    async with sessions.begin() as session:
        await session.execute(update(PaymentRequest).where(PaymentRequest.id == submission.request.id)
                              .values(provider_expected_amount=499))
    await payments.mark_payment_claimed(user_id=991202, apartment_id=apartment.id)
    assert await service.decide(submission.request.id, approve=True, actor_id=999) == 'approved'
    async with sessions() as session:
        ledger = await session.scalar(select(PaymentHistory).where(PaymentHistory.payment_request_id == submission.request.id))
        assert ledger.amount == 499


@pytest.mark.asyncio
async def test_three_day_access_is_reusable_and_expires(repositories, service):
    from app.payment_plans import THREE_DAY_PLAN
    apartments, payments, sessions = repositories
    first = await apartments.upsert_discovered(make_ad(lalafo_id=992101))
    second = await apartments.upsert_discovered(make_ad(lalafo_id=992102))
    request = await payments.submit(user_id=9921, apartment_id=first.id,
        username=None, first_name=None, plan=THREE_DAY_PLAN)
    await payments.mark_payment_claimed(user_id=9921, apartment_id=first.id)
    before = datetime.now(timezone.utc)
    assert await service.decide(request.request.id, approve=True, actor_id=999) == "approved"
    result = await service.contact_status(9921, second.id)
    assert result.status == "approved"
    expiry = result.access_expires_at
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    assert before + timedelta(days=3) <= expiry <= datetime.now(timezone.utc) + timedelta(days=3)
    async with sessions.begin() as session:
        await session.execute(update(PaymentRequest).where(PaymentRequest.id == request.request.id)
            .values(access_expires_at=before - timedelta(seconds=1)))
        await session.execute(update(PaymentHistory).where(PaymentHistory.telegram_user_id == 9921)
            .values(access_expires_at=before - timedelta(seconds=1)))
    assert (await service.contact_status(9921, second.id)).status != "approved"
