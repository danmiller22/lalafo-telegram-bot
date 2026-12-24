from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx
import pytest

from app.config import Settings, get_settings
from app.payment_plans import LIFETIME_PLAN, MONTH_PLAN, WEEK_PLAN, WEEKLY_PLAN
from app.security import TokenSigner
from app.telegram.miniapp import mini_app_html
from app import web


def miniapp_init_data(*, bot_token: str, user_id: int) -> str:
    fields = {
        "auth_date": str(int(time.time())),
        "query_id": "AAE-web-test",
        "user": json.dumps(
            {"id": user_id, "first_name": "Test", "username": "mini_user"},
            separators=(",", ":"),
        ),
    }
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_approved_miniapp_payload_contains_apartment_card() -> None:
    apartment = SimpleNamespace(
        rooms="2",
        district="ЦУМ",
        city="Бишкек",
        price=35_000,
        deposit=5_000,
        photo_urls=[
            "https://img.example/1.jpg",
            "https://img.example/2.jpg",
            "https://img.example/3.jpg",
            "https://img.example/4.jpg",
            "https://img.example/5.jpg",
        ],
        phone="+996555123456",
    )
    result = SimpleNamespace(
        status="approved",
        apartment=apartment,
        access_expires_at=None,
    )

    payload = web._miniapp_result_payload(result)

    assert payload["phone"] == "+996 555 123 456"
    assert payload["apartment"] == {
        "rooms": "2",
        "district": "ЦУМ",
        "city": "Бишкек",
        "price": 35_000,
            "deposit": 5_000,
            "description": "",
        "photo_urls": [
            "https://img.example/1.jpg",
            "https://img.example/2.jpg",
            "https://img.example/3.jpg",
            "https://img.example/4.jpg",
        ],
    }


@pytest.fixture(autouse=True)
def configure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUN_TRIGGER_SECRET", "x" * 32)
    get_settings.cache_clear()
    web._run_state.update(
        running=False,
        last_started_at=None,
        last_finished_at=None,
        last_exit_code=None,
    )
    web._scraper_task = None
    web._bot_runtime = None
    web._bot_setup_task = None
    web._lalafo_bot_setup_task = None
    web._legacy_featured_cleanup_task = None
    web._keyboard_sync_task = None
    web._lalafo_auto_responder = None
    web._lalafo_watchdog_task = None
    web._telegram_inventory_state.update(state="pending", last_check_at=None, last_exit_code=None, last_error=None)
    web._lalafo_inventory_state.update(state="pending", last_check_at=None, last_exit_code=None,
        last_error=None, last_result=None, last_collection_result=None, last_success_at=None)
    web._apartment_scheduler_task = None
    web._service_keepalive_task = None
    web._background_watchdog_task = None
    web._payment_review_worker_task = None
    web._shutting_down = False
    web._bot_setup_state.update(
        webhook_ready=False,
        state="pending",
        last_configured_at=None,
        last_error=None,
    )
    web._apartment_scheduler_state.update(
        running_cycle=False,
        last_check_at=None,
        last_exit_code=None,
        last_error=None,
        recent_published_count=None,
        latest_published_at=None,
        schedule_status=None,
        schedule_due=None,
        schedule_last_started_at=None,
        schedule_last_completed_at=None,
    )
    web._service_keepalive_state.update(
        state="pending",
        last_success_at=None,
        last_error=None,
        consecutive_failures=0,
    )
    web._background_watchdog_state.update(
        state="pending",
        last_check_at=None,
        last_error=None,
        restart_count=0,
    )
    yield
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_health_and_authentication() -> None:
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        health = await client.get("/health")
        assert health.status_code == 200
        data = health.json()
        assert data["status"] == "ok" and data["bot"] == "disabled"
        assert data["xpay_auto_payment"] == "disabled"
        assert data["payment_access_mode"] == "manual"
        assert data["contact_tariff"] == {"plan":"weekly_7d","price":499,"expires":True,"days":7,"storage":"persistent_ledger"}
        assert data["lifetime_tariff"] is None
        policy = data["publication_policy"]
        assert policy["daily_target"] == 65 and policy["spacing_minutes"] == 21 * 60 / 65
        assert policy["central_batch_interval_hours"] == 2
        assert (policy["start"],policy["end"],policy["timezone"]) == ("05:00","02:00","Asia/Bishkek")
        assert policy["allowed_sources"] == ["lalafo.kg", "t.me", "diesel.elcat.kg", "www.house.kg", "stroka.kg", "myhouse.kg"]
        assert policy["seller_mix"]["mode"] == "owners_first_with_realtor_backfill"
        assert policy["single_photo_duplicate_guard"] and not policy["shared_housing"]["enabled"]
        assert data["apartment_scheduler"] == "disabled"
        assert (await client.post("/run")).status_code == 401
        response = await client.get(
            "/status", headers={"Authorization": f"Bearer {'x' * 32}"}
        )
    assert response.status_code == 200
    assert response.json()["running"] is False


def test_apartment_interval_cannot_be_overridden_by_stale_cloud_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOSTED_APARTMENT_PUBLISH_INTERVAL_MINUTES", "120")
    get_settings.cache_clear()

    assert get_settings().hosted_apartment_publish_interval_minutes == 90


@pytest.mark.asyncio
async def test_trigger_runs_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_run() -> int:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return 0

    import scripts.scrape_publish

    monkeypatch.setattr(scripts.scrape_publish, "run", fake_run)
    transport = httpx.ASGITransport(app=web.app)
    headers = {"Authorization": f"Bearer {'x' * 32}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/run", headers=headers)
        assert response.status_code == 200
        assert response.json() == {"status": "completed", "exit_code": 0}
        status_response = await client.get("/status", headers=headers)
    assert calls == 1
    assert status_response.json()["last_exit_code"] == 0


@pytest.mark.asyncio
async def test_health_fails_when_enabled_bot_is_not_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RUN_BOT", "true")
    get_settings.cache_clear()
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"status": "error", "bot": "stopped"}


@pytest.mark.asyncio
async def test_health_keeps_web_auto_reply_disabled_when_legacy_env_enables_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LALAFO_AUTO_REPLY_ENABLED", "true")
    monkeypatch.setenv("LALAFO_AUTO_REPLY_WEB_ENABLED", "true")
    get_settings.cache_clear()
    web._lalafo_auto_responder = SimpleNamespace(
        status=lambda **_: {"state": "recovering"},
        is_healthy=lambda **_: False,
    )
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["lalafo_auto_reply"] == "disabled"


@pytest.mark.asyncio
async def test_health_keeps_payment_bot_live_when_scheduler_is_recovering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RUN_BOT", "true")
    get_settings.cache_clear()
    web._bot_runtime = object()  # type: ignore[assignment]
    web._apartment_scheduler_task = None
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["bot"] == "running"
    assert response.json()["apartment_scheduler"]["state"] == "recovering"


@pytest.mark.asyncio
async def test_telegram_network_setup_has_a_bounded_one_shot_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RUN_BOT", "true")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", "https://example.test/telegram/webhook")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "s" * 32)
    get_settings.cache_clear()
    bot = SimpleNamespace(set_webhook=AsyncMock())
    runtime = SimpleNamespace(
        bot=bot,
        dispatcher=SimpleNamespace(resolve_used_update_types=lambda: ["message"]),
    )
    configure_profile = AsyncMock()
    web._bot_runtime = runtime  # type: ignore[assignment]
    monkeypatch.setattr(web, "configure_bot_profile", configure_profile)

    await web._configure_main_bot_once()

    bot.set_webhook.assert_awaited_once()
    configure_profile.assert_awaited_once_with(runtime)


@pytest.mark.asyncio
async def test_free_cloud_keepalive_uses_public_health_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "TELEGRAM_WEBHOOK_URL", "https://service.example/telegram/webhook"
    )
    get_settings.cache_clear()
    requested = asyncio.Event()
    urls: list[str] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

    class FakeClient:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            return None

        async def get(self, url: str):
            urls.append(url)
            requested.set()
            return FakeResponse()

    monkeypatch.setattr(web.httpx, "AsyncClient", FakeClient)
    task = asyncio.create_task(web._keep_service_awake())
    await asyncio.wait_for(requested.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert urls == ["https://service.example/health"]
    assert web._service_keepalive_state["state"] == "running"
    assert web._service_keepalive_state["consecutive_failures"] == 0


@pytest.mark.asyncio
async def test_background_watchdog_restarts_only_stopped_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RUN_BOT", "true")
    monkeypatch.setenv("SERVICE_KEEPALIVE_ENABLED", "false")
    monkeypatch.setattr(web, "IN_PROCESS_QUEUE_DISPATCHER_ENABLED", True)
    get_settings.cache_clear()
    stop = asyncio.Event()

    async def running_worker() -> None:
        await stop.wait()

    async def stopped_worker() -> None:
        return None

    bot_setup = asyncio.create_task(running_worker())
    stopped_scheduler = asyncio.create_task(stopped_worker())
    await stopped_scheduler
    web._bot_setup_task = bot_setup
    web._apartment_scheduler_task = stopped_scheduler
    monkeypatch.setattr(web, "_run_hosted_apartment_scheduler", running_worker)

    assert await web._repair_background_tasks_once() == 1
    replacement = web._apartment_scheduler_task
    assert replacement is not None and not replacement.done()
    assert web._bot_setup_task is bot_setup

    stop.set()
    await asyncio.gather(bot_setup, replacement)


@pytest.mark.asyncio
async def test_restart_replaces_only_unhealthy_auto_reply_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = SimpleNamespace(
        is_healthy=lambda **_: False,
        close=AsyncMock(),
    )
    started = False

    def start() -> None:
        nonlocal started
        started = True

    replacement = SimpleNamespace(start=start)
    web._lalafo_auto_responder = old
    monkeypatch.setattr(web, "_build_lalafo_auto_responder", lambda: replacement)

    await web._restart_lalafo_auto_responder("test")

    old.close.assert_awaited_once()
    assert web._lalafo_auto_responder is replacement
    assert started


@pytest.mark.asyncio
async def test_hosted_scheduler_runs_due_check_without_forcing_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    select_proxies = AsyncMock()
    run_worker = AsyncMock(return_value=0)
    publication_status = AsyncMock(side_effect=[(0, None), (5, None)])
    schedule_status = AsyncMock(
        side_effect=[
            SimpleNamespace(
                status="idle",
                due=True,
                lease_active=False,
                last_started_at=None,
                last_completed_at=None,
            ),
            SimpleNamespace(
                status="succeeded",
                due=False,
                lease_active=False,
                last_started_at=None,
                last_completed_at=None,
            ),
        ]
    )
    monkeypatch.setattr(web, "_select_hosted_lalafo_proxies", select_proxies)
    monkeypatch.setattr(web, "_run_inventory_worker_process", run_worker)
    import scripts.publish_if_due
    monkeypatch.setattr(
        scripts.publish_if_due,
        "publication_window_status",
        publication_status,
    )
    monkeypatch.setattr(
        scripts.publish_if_due,
        "publication_schedule_status",
        schedule_status,
    )

    assert await web._execute_due_apartment_cycle() == 0

    select_proxies.assert_awaited_once()
    run_worker.assert_awaited_once_with(get_settings())
    assert publication_status.await_count == 2
    assert schedule_status.await_count == 2
    assert web._apartment_scheduler_state["recent_published_count"] == 5
    assert web._apartment_scheduler_state["last_exit_code"] == 0
    assert web._apartment_scheduler_state["running_cycle"] is False


@pytest.mark.asyncio
async def test_hosted_queue_dispatcher_publishes_without_proxy_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.publish_if_due
    import scripts.publish_inventory

    publish_one = AsyncMock(return_value=0)
    earlier = datetime(2026, 9, 23, 8, tzinfo=UTC)
    published = datetime(2026, 9, 23, 9, tzinfo=UTC)
    window_status = AsyncMock(side_effect=[(6, earlier), (7, published)])
    monkeypatch.setattr(scripts.publish_inventory, "run", publish_one)
    monkeypatch.setattr(
        web,
        "_inventory_queue_status",
        AsyncMock(return_value=(12, 2, published)),
    )
    monkeypatch.setattr(
        scripts.publish_if_due, "publication_window_status", window_status
    )

    assert await web._execute_queue_dispatch() == 0

    publish_one.assert_awaited_once()
    assert publish_one.await_args.kwargs["eligible_until"] > datetime.now(UTC)
    assert window_status.await_count == 2
    assert web._apartment_scheduler_state["recent_published_count"] == 7
    assert web._apartment_scheduler_state["queued_count"] == 12
    assert web._apartment_scheduler_state["due_count"] == 2
    assert web._apartment_scheduler_state["running_cycle"] is False


@pytest.mark.asyncio
async def test_hosted_queue_dispatcher_recovers_from_stalled_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.publish_if_due
    import scripts.publish_inventory

    async def stalled_publish(**_kwargs) -> int:
        await asyncio.sleep(10)
        return 0

    real_timeout = asyncio.timeout
    monkeypatch.setattr(scripts.publish_inventory, "run", stalled_publish)
    monkeypatch.setattr(
        scripts.publish_if_due,
        "publication_window_status",
        AsyncMock(return_value=(7, datetime(2026, 9, 23, 9, tzinfo=UTC))),
    )
    monkeypatch.setattr(
        web.asyncio,
        "timeout",
        lambda _seconds: real_timeout(0.001),
    )

    assert await web._execute_queue_dispatch() == 124
    assert web._apartment_scheduler_state["running_cycle"] is False
    assert web._apartment_scheduler_state["last_error"] == "QueueDispatchTimeout"


@pytest.mark.asyncio
async def test_hosted_scheduler_refills_an_empty_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refill = AsyncMock(return_value=0)
    dispatch = AsyncMock(return_value=0)
    monkeypatch.setattr(
        web,
        "_inventory_queue_status",
        AsyncMock(return_value=(0, 0, None)),
    )
    monkeypatch.setattr(web, "_refill_saved_inventory", refill)
    monkeypatch.setattr(web, "_execute_queue_dispatch", dispatch)
    monkeypatch.setattr(
        web.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError)
    )

    with pytest.raises(asyncio.CancelledError):
        await web._run_hosted_apartment_scheduler()

    refill.assert_awaited_once()
    dispatch.assert_awaited_once()


@pytest.mark.asyncio
async def test_dedicated_lalafo_webhook_keeps_pending_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LALAFO_BOT_TOKEN", "123456:lalafo-test-token")
    monkeypatch.setenv(
        "TELEGRAM_WEBHOOK_URL",
        "https://service.example/telegram/webhook",
    )
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "w" * 32)
    get_settings.cache_clear()
    bot = SimpleNamespace(set_webhook=AsyncMock())
    dispatcher = SimpleNamespace(resolve_used_update_types=lambda: ["message"])
    web._lalafo_bot_runtime = SimpleNamespace(bot=bot, dispatcher=dispatcher)

    await web._configure_lalafo_bot_once()

    bot.set_webhook.assert_awaited_once_with(
        "https://service.example/telegram/lalafo-webhook",
        secret_token="w" * 32,
        allowed_updates=["message"],
        drop_pending_updates=False,
    )


@pytest.mark.asyncio
async def test_telegram_webhook_requires_secret_and_dispatches_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    webhook_secret = "w" * 32
    monkeypatch.setenv("RUN_BOT", "true")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", webhook_secret)
    get_settings.cache_clear()
    feed_update = AsyncMock()
    web._bot_runtime = SimpleNamespace(
        bot=object(),
        dispatcher=SimpleNamespace(feed_update=feed_update),
        workflow_data={"marker": "test"},
    )
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        denied = await client.post("/telegram/webhook", json={"update_id": 1})
        accepted = await client.post(
            "/telegram/webhook",
            json={"update_id": 2},
            headers={"X-Telegram-Bot-Api-Secret-Token": webhook_secret},
        )
    assert denied.status_code == 401
    assert accepted.status_code == 200
    feed_update.assert_awaited_once()


@pytest.mark.asyncio
async def test_retired_featured_webhook_is_gone() -> None:
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/featured/webhook", json={"update_id": 10})
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_miniapp_status_does_not_wait_for_or_fail_on_open_analytics(monkeypatch):
    from fastapi import BackgroundTasks

    service = SimpleNamespace(contact_status=AsyncMock(return_value=SimpleNamespace(status="unpaid", apartment=SimpleNamespace(), plan=None)))
    runtime = SimpleNamespace(workflow_data={"service": service})
    monkeypatch.setattr(web, "_miniapp_context", lambda _: (SimpleNamespace(telegram_bot_username="arenda312bot"), runtime, SimpleNamespace(id=778899), 42))
    analytics = AsyncMock(side_effect=RuntimeError("Analytics database unavailable"))
    monkeypatch.setattr(web, "_record_funnel", analytics)
    tasks = BackgroundTasks()

    result = await web.miniapp_session(web.MiniAppRequest(init_data="test", start_param="test"), tasks)
    assert result["status"] == "unpaid"
    analytics.assert_not_awaited()
    assert len(tasks.tasks) == 3
    await tasks()
    analytics.assert_awaited_once_with(runtime, 778899, "card_opened", apartment_id=42)


def test_miniapp_does_not_show_an_old_rejection_on_open() -> None:
    page = mini_app_html(payment_urls={"week": "https://qr.finik.kg/weekly"})

    assert "Оплата не подтверждена" not in page
    assert "Заявка отправлена на проверку" in page


@pytest.mark.asyncio
async def test_miniapp_page_is_public_but_session_requires_telegram_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_token = "123456:telegram-test-token"
    callback_secret = "c" * 32
    monkeypatch.setenv("RUN_BOT", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", bot_token)
    monkeypatch.setenv("CALLBACK_SECRET", callback_secret)
    get_settings.cache_clear()
    apartment = SimpleNamespace(
        rooms="1",
        district="ЦУМ",
        city="Бишкек",
        price=25_000,
        deposit=None,
        photo_urls=["https://img.example/apartment.jpg"],
        phone="+996555123456",
    )
    result = SimpleNamespace(
        status="unpaid",
        apartment=apartment,
        access_expires_at=None,
    )
    service = SimpleNamespace(contact_status=AsyncMock(return_value=result))
    monkeypatch.setattr(
        web,
        "_bot_runtime",
        SimpleNamespace(workflow_data={"service": service}),
    )
    signer = TokenSigner(callback_secret)
    start_param = signer.sign_start_id("miniapp-apartment", 42)
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        page = await client.get("/miniapp")
        denied = await client.post(
            "/miniapp/api/session",
            json={"init_data": "invalid", "start_param": start_param},
        )
        accepted = await client.post(
            "/miniapp/api/session",
            json={
                "init_data": miniapp_init_data(bot_token=bot_token, user_id=778899),
                "start_param": start_param,
            },
        )

    assert page.status_code == 200
    assert "Telegram.WebApp" in page.text
    assert denied.status_code == 401
    assert accepted.status_code == 200
    payload = accepted.json()
    assert payload["status"] == "unpaid"
    assert payload["price"] == 499  # This fixture uses the retired lifetime "week" plan.
    assert payload["lifetime_available"] is False
    assert payload["monthly_available"] is False
    assert "terms_accepted" not in payload
    assert "terms_text" not in payload
    assert payload["privacy_url"].endswith("?start=privacy")
    assert "support_url" not in payload
    service.contact_status.assert_awaited_once_with(778899, 42)


def test_personal_checkout_takes_priority_when_finik_api_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WEEKLY_FINIK_PAYMENT_URL", "https://qr.finik.kg/weekly")
    monkeypatch.setenv("MONTHLY_FINIK_PAYMENT_URL", "https://qr.finik.kg/monthly")
    monkeypatch.setenv("FINIK_API_KEY", "configured")
    monkeypatch.setenv("FINIK_ACCOUNT_ID", "corporate")
    monkeypatch.setenv("FINIK_PRIVATE_KEY_PEM", "configured")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", "https://example.test/telegram/webhook")
    monkeypatch.setenv("XPAY_CLIENT_ID", "configured")
    monkeypatch.setenv("XPAY_CLIENT_SECRET", "configured")
    monkeypatch.setenv("XPAY_SERVICE_UUID", "configured")
    get_settings.cache_clear()
    settings = get_settings()

    assert settings.xpay_auto_enabled
    assert web._uses_xpay_checkout(settings, WEEKLY_PLAN)
    assert not web._uses_xpay_checkout(settings, MONTH_PLAN)
    assert web._finik_payment_url(settings, WEEKLY_PLAN) == ""
    assert web._finik_payment_url(settings, MONTH_PLAN) == ""


@pytest.mark.asyncio
async def test_automatic_miniapp_never_embeds_shared_payment_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WEEKLY_FINIK_PAYMENT_URL", "https://qr.finik.kg/shared-week")
    monkeypatch.setenv("LIFETIME_FINIK_PAYMENT_URL", "https://qr.finik.kg/shared-life")
    monkeypatch.setenv("FINIK_API_KEY", "configured")
    monkeypatch.setenv("FINIK_ACCOUNT_ID", "corporate")
    monkeypatch.setenv("FINIK_PRIVATE_KEY_PEM", "configured")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", "https://example.test/telegram/webhook")
    monkeypatch.setenv("XPAY_CLIENT_ID", "configured")
    monkeypatch.setenv("XPAY_CLIENT_SECRET", "configured")
    monkeypatch.setenv("XPAY_SERVICE_UUID", "configured")
    get_settings.cache_clear()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web.app), base_url="http://test"
    ) as client:
        response = await client.get("/miniapp")

    assert response.status_code == 200
    assert "const paymentUrls = {};" in response.text
    assert "shared-week" not in response.text
    assert "shared-life" not in response.text


@pytest.mark.asyncio
async def test_miniapp_starts_a_checkout_bound_to_the_selected_apartment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WEEKLY_FINIK_PAYMENT_URL", "")
    bot_token = "123456:telegram-test-token"
    callback_secret = "c" * 32
    monkeypatch.setenv("RUN_BOT", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", bot_token)
    monkeypatch.setenv("CALLBACK_SECRET", callback_secret)
    monkeypatch.setenv("FINIK_API_KEY", "configured")
    monkeypatch.setenv("FINIK_ACCOUNT_ID", "corporate")
    monkeypatch.setenv("FINIK_PRIVATE_KEY_PEM", "configured")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", "https://example.test/telegram/webhook")
    monkeypatch.setenv("XPAY_CLIENT_ID", "configured")
    monkeypatch.setenv("XPAY_CLIENT_SECRET", "configured")
    monkeypatch.setenv("XPAY_SERVICE_UUID", "configured")
    get_settings.cache_clear()
    apartment = SimpleNamespace(id=42)
    unpaid = SimpleNamespace(status="unpaid", apartment=apartment, access_expires_at=None)
    payment_request = SimpleNamespace(id=73, status="awaiting_receipt")
    service = SimpleNamespace(
        contact_status=AsyncMock(return_value=unpaid),
        begin_payment=AsyncMock(
            return_value=SimpleNamespace(request=payment_request, outcome="created")
        ),
    )
    payments = SimpleNamespace()
    monkeypatch.setattr(
        web,
        "_bot_runtime",
        SimpleNamespace(workflow_data={"service": service, "payments": payments, "terms_consents": SimpleNamespace(accept=AsyncMock())}),
    )
    checkout = AsyncMock(return_value="https://qr.finik.kg/request-73")
    monkeypatch.setattr(web, "_xpay_checkout_url", checkout)
    signer = TokenSigner(callback_secret)
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/miniapp/api/start",
            json={
                "init_data": miniapp_init_data(bot_token=bot_token, user_id=778899),
                "start_param": signer.sign_start_id("miniapp-apartment", 42),
                "plan": WEEKLY_PLAN,
            },
        )

    assert response.status_code == 200
    assert response.json()["payment_url"] == "https://qr.finik.kg/request-73"
    assert response.json()["automatic_payment"] is True
    assert response.json()["lifetime_available"] is False
    assert response.json()["monthly_available"] is False
    service.begin_payment.assert_awaited_once_with(
        user_id=778899,
        apartment_id=42,
        username="mini_user",
        first_name="Test",
        plan=WEEKLY_PLAN,
    )
    checkout.assert_awaited_once()
    assert checkout.await_args.kwargs["apartment_id"] == 42
    assert checkout.await_args.kwargs["plan"] == WEEKLY_PLAN


@pytest.mark.asyncio
async def test_miniapp_uses_personal_checkout_when_finik_api_is_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_token = "123456:telegram-test-token"
    callback_secret = "c" * 32
    monkeypatch.setenv("RUN_BOT", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", bot_token)
    monkeypatch.setenv("CALLBACK_SECRET", callback_secret)
    monkeypatch.setenv("WEEKLY_FINIK_PAYMENT_URL", "https://qr.finik.kg/weekly")
    monkeypatch.setenv("FINIK_API_KEY", "configured")
    monkeypatch.setenv("FINIK_ACCOUNT_ID", "corporate")
    monkeypatch.setenv("FINIK_PRIVATE_KEY_PEM", "configured")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", "https://example.test/telegram/webhook")
    monkeypatch.setenv("XPAY_CLIENT_ID", "configured")
    monkeypatch.setenv("XPAY_CLIENT_SECRET", "configured")
    monkeypatch.setenv("XPAY_SERVICE_UUID", "configured")
    get_settings.cache_clear()
    apartment = SimpleNamespace(id=42)
    unpaid = SimpleNamespace(status="unpaid", apartment=apartment, access_expires_at=None)
    payment_request = SimpleNamespace(id=73, status="awaiting_receipt")
    service = SimpleNamespace(
        contact_status=AsyncMock(return_value=unpaid),
        begin_payment=AsyncMock(
            return_value=SimpleNamespace(request=payment_request, outcome="created")
        ),
    )
    monkeypatch.setattr(
        web,
        "_bot_runtime",
        SimpleNamespace(workflow_data={"service": service, "payments": SimpleNamespace(), "terms_consents": SimpleNamespace(accept=AsyncMock())}),
    )
    checkout = AsyncMock(return_value="https://qr.finik.kg/request-73")
    monkeypatch.setattr(web, "_xpay_checkout_url", checkout)
    signer = TokenSigner(callback_secret)
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/miniapp/api/start",
            json={
                "init_data": miniapp_init_data(bot_token=bot_token, user_id=778899),
                "start_param": signer.sign_start_id("miniapp-apartment", 42),
                "plan": WEEKLY_PLAN,
            },
        )

    assert response.status_code == 200
    assert response.json()["payment_url"] == "https://qr.finik.kg/request-73"
    assert response.json()["automatic_payment"] is True
    service.begin_payment.assert_awaited_once()
    checkout.assert_awaited_once()


@pytest.mark.asyncio
async def test_miniapp_access_rejects_manual_claim_when_finik_is_automatic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_token = "123456:telegram-test-token"
    callback_secret = "c" * 32
    monkeypatch.setenv("RUN_BOT", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", bot_token)
    monkeypatch.setenv("CALLBACK_SECRET", callback_secret)
    monkeypatch.setenv("ADMIN_USER_ID", "999")
    monkeypatch.setenv("FINIK_API_KEY", "configured")
    monkeypatch.setenv("FINIK_ACCOUNT_ID", "corporate")
    monkeypatch.setenv("FINIK_PRIVATE_KEY_PEM", "configured")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", "https://example.test/telegram/webhook")
    monkeypatch.setenv("XPAY_CLIENT_ID", "configured")
    monkeypatch.setenv("XPAY_CLIENT_SECRET", "configured")
    monkeypatch.setenv("XPAY_SERVICE_UUID", "configured")
    get_settings.cache_clear()
    apartment = SimpleNamespace(
        id=42,
        rooms="1",
        district="ЦУМ",
        city="Бишкек",
        price=25_000,
        deposit=None,
        photo_urls=["https://img.example/apartment.jpg"],
        phone="+996555123456",
    )
    awaiting = SimpleNamespace(
        status="awaiting_receipt", apartment=apartment, access_expires_at=None
    )
    approved = SimpleNamespace(
        status="pending", apartment=apartment, access_expires_at=None
    )
    request = SimpleNamespace(
        id=73,
        telegram_user_id=778899,
        username="mini_user",
        first_name="Test",
        plan="week",
        status="pending",
        apartment=apartment,
        receipt_file_id=None,
    )
    service = SimpleNamespace(
        contact_status=AsyncMock(side_effect=[awaiting, approved]),
    )
    payments = SimpleNamespace(
        mark_payment_claimed=AsyncMock(return_value=request),
        get_access=AsyncMock(),
        claim_admin_notification=AsyncMock(return_value=True),
        finish_admin_notification=AsyncMock(return_value=True),
        release_admin_notification=AsyncMock(),
    )
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=515)),
    )
    monkeypatch.setattr(
        web,
        "_bot_runtime",
        SimpleNamespace(
            bot=bot,
            workflow_data={"service": service, "payments": payments},
        ),
    )
    signer = TokenSigner(callback_secret)
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/miniapp/api/access",
            json={
                "init_data": miniapp_init_data(bot_token=bot_token, user_id=778899),
                "start_param": signer.sign_start_id("miniapp-apartment", 42),
            },
        )

    assert response.status_code == 409
    assert "автоматически" in response.json()["detail"]
    payments.mark_payment_claimed.assert_not_awaited()


@pytest.mark.asyncio
async def test_successful_finik_webhook_grants_and_delivers_contact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RUN_BOT", "true")
    monkeypatch.setenv("FINIK_API_KEY", "configured")
    monkeypatch.setenv("FINIK_ACCOUNT_ID", "corporate")
    monkeypatch.setenv("FINIK_PRIVATE_KEY_PEM", "configured")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", "https://example.test/telegram/webhook")
    get_settings.cache_clear()
    apartment = SimpleNamespace(id=42)
    payment_request = SimpleNamespace(
        id=73,
        telegram_user_id=778899,
        apartment=apartment,
    )
    payments = SimpleNamespace(
        apply_provider_result=AsyncMock(return_value=("approved", payment_request))
    )
    bot = object()
    monkeypatch.setattr(
        web,
        "_bot_runtime",
        SimpleNamespace(bot=bot, workflow_data={"payments": payments}),
    )
    monkeypatch.setattr(web, "verify_request", lambda *_args, **_kwargs: True)
    delivery = AsyncMock()
    monkeypatch.setattr(web, "_deliver_verified_finik_access", delivery)
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/finik/webhook",
            headers={
                "signature": "valid-signature",
                "x-api-timestamp": str(int(time.time() * 1000)),
            },
            json={
                "status": "success",
                "amount": 499,
                "fields": {"paymentId": "arenda-73"},
            },
        )

    assert response.status_code == 200
    assert response.json() == {"status": "approved"}
    payments.apply_provider_result.assert_awaited_once_with(
        "arenda-73", succeeded=True, amount=499
    )
    delivery.assert_awaited_once()
    assert delivery.await_args.args[0].workflow_data["payments"] is payments
    assert delivery.await_args.args[2] == 73


@pytest.mark.asyncio
async def test_old_payment_redirect_opens_current_miniapp_tariff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RUN_BOT", "true")
    monkeypatch.setenv("CALLBACK_SECRET", "c" * 32)
    monkeypatch.setenv("WEEKLY_FINIK_PAYMENT_URL", "https://qr.finik.kg/test-payment")
    get_settings.cache_clear()
    edit_markup = AsyncMock()
    web._bot_runtime = SimpleNamespace(
        bot=SimpleNamespace(edit_message_reply_markup=edit_markup)
    )
    signer = TokenSigner("c" * 32)
    token = signer.sign_values("finik-redirect", 11, 22, 33)
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(f"/pay/{token}")
        invalid = await client.get(f"/pay/{token}x")
    assert response.status_code == 302
    assert "/access?startapp=" in response.headers["location"]
    assert signer.verify_start_id("miniapp-apartment", response.headers["location"].split("startapp=", 1)[1]) == 11
    assert invalid.status_code == 404
    edit_markup.assert_awaited_once()


@pytest.mark.asyncio
async def test_retired_monthly_checkout_cannot_create_new_invoices():
    from app.config import Settings
    settings = Settings(_env_file=None, lifetime_finik_payment_url="https://qr.finik.kg/e0c9972e-0f05-4dc3-99fd-96ec1debea1f?type=t", finik_api_key="configured", finik_account_id="configured", finik_private_key_pem="configured")
    assert not web._uses_xpay_checkout(settings, MONTH_PLAN)
    with pytest.raises(ValueError, match="Unsupported payment plan"):
        await web._xpay_checkout_url(settings, object(), object(), apartment_id=42, plan=MONTH_PLAN)


@pytest.mark.asyncio
async def test_independent_telegram_worker_uses_telegram_only_module(monkeypatch):
    worker = AsyncMock(return_value=0)
    monkeypatch.setattr(web, "_run_inventory_worker_process", worker)
    monkeypatch.setattr(web.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await web._run_telegram_inventory_collector()
    worker.assert_awaited_once()
    assert worker.await_args.kwargs["module"] == "scripts.collect_telegram_inventory"
    assert web._telegram_inventory_state["last_exit_code"] == 0
    assert web._telegram_inventory_state["state"] == "stopped"


@pytest.mark.asyncio
async def test_primary_lalafo_worker_retries_failure_and_reports_separately(monkeypatch):
    worker = AsyncMock(return_value=2)
    monkeypatch.setattr(web, "_run_inventory_worker_process", worker)
    monkeypatch.setattr(web.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await web._run_lalafo_inventory_collector()
    assert worker.await_args.kwargs["module"] == "scripts.collect_lalafo_inventory"
    assert worker.await_args.kwargs["report_state"] is web._lalafo_inventory_state
    assert web._lalafo_inventory_state["last_exit_code"] == 2
    assert web._lalafo_inventory_state["last_error"] == "LalafoCollectionFailed"
    assert web._lalafo_inventory_state["state"] == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("successful", [False, True])
async def test_lalafo_not_due_preserves_last_real_collection_result(monkeypatch, successful):
    state = {"last_error": None, "last_success_at": None}
    monkeypatch.setattr(web, "_lalafo_inventory_state", state)
    first = {"status": "collected", "search_pages": 1, "stored": 0} if successful else {
        "status": "retryable", "error": "LalafoAccessError:HTTP403", "search_pages": 0,
    }
    results = iter((first, {"status": "not_due", "exit_code": 0}))
    async def worker(*args, **kwargs):
        result = next(results)
        web._record_inventory_collection_result(kwargs["report_state"], result)
        return 0 if result["status"] != "retryable" else 2
    monkeypatch.setattr(web, "_run_inventory_worker_process", worker)
    monkeypatch.setattr(web.asyncio, "sleep", AsyncMock(side_effect=[None, asyncio.CancelledError]))
    with pytest.raises(asyncio.CancelledError):
        await web._run_lalafo_inventory_collector()
    assert state["last_result"]["status"] == "not_due"
    assert state["last_collection_result"] == first
    assert state["last_error"] == (None if successful else "LalafoAccessError:HTTP403")
    assert bool(state["last_success_at"]) == successful


@pytest.mark.asyncio
async def test_inventory_worker_timeout_terminates_child_and_reports_retry(monkeypatch):
    from unittest.mock import Mock

    child = SimpleNamespace(returncode=None, wait=AsyncMock(side_effect=[TimeoutError(), 0]), terminate=Mock(), kill=Mock())
    monkeypatch.setattr(web.asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    assert await web._run_inventory_worker_process_unlocked(get_settings(), module="scripts.collect_telegram_inventory", report_state=None) == 124
    child.terminate.assert_called_once()
    child.kill.assert_not_called()
    assert child.wait.await_count == 2


@pytest.mark.asyncio
async def test_inventory_collectors_share_one_process_slot_without_blocking_web(monkeypatch):
    active = peak = 0
    entered = asyncio.Event()
    release = asyncio.Event()

    async def worker(settings, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        entered.set()
        try:
            await release.wait()
            return 0
        finally:
            active -= 1

    monkeypatch.setattr(web, "_run_inventory_worker_process_unlocked", worker)
    first = asyncio.create_task(web._run_inventory_worker_process(get_settings(), module="scripts.collect_telegram_inventory"))
    await entered.wait()
    second = asyncio.create_task(web._run_inventory_worker_process(get_settings(), module="scripts.collect_lalafo_inventory"))
    await asyncio.sleep(0)
    assert active == 1
    # The web loop can still answer while collection holds the process slot.
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/health")
    assert response.status_code == 200
    release.set()
    assert await asyncio.gather(first, second) == [0, 0]
    assert peak == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('expired', [True, False])
async def test_webhook_only_suppresses_expired_callback_answers(monkeypatch, expired):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import AnswerCallbackQuery
    monkeypatch.setenv('RUN_BOT', 'true')
    monkeypatch.setenv('TELEGRAM_WEBHOOK_SECRET', 'w' * 32)
    get_settings.cache_clear()
    error = TelegramBadRequest(method=AnswerCallbackQuery(callback_query_id='test'),
        message='query is too old' if expired else 'unexpected failure')
    web._bot_runtime = SimpleNamespace(bot=object(), dispatcher=SimpleNamespace(feed_update=AsyncMock(side_effect=error)), workflow_data={})
    transport = httpx.ASGITransport(app=web.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        result = await client.post('/telegram/webhook', json={'update_id': 3},
            headers={'X-Telegram-Bot-Api-Secret-Token': 'w' * 32})
    assert result.status_code == (200 if expired else 500)


@pytest.mark.asyncio
async def test_webhook_does_not_retry_user_who_blocked_bot(monkeypatch):
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage
    monkeypatch.setenv('RUN_BOT', 'true')
    monkeypatch.setenv('TELEGRAM_WEBHOOK_SECRET', 'w' * 32)
    get_settings.cache_clear()
    error = TelegramForbiddenError(method=SendMessage(chat_id=1, text='test'), message='bot was blocked by the user')
    web._bot_runtime = SimpleNamespace(bot=object(), dispatcher=SimpleNamespace(feed_update=AsyncMock(side_effect=error)), workflow_data={})
    transport = httpx.ASGITransport(app=web.app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        result = await client.post('/telegram/webhook', json={'update_id': 4},
            headers={'X-Telegram-Bot-Api-Secret-Token': 'w' * 32})
    assert result.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize('local_collection', [False, True])
async def test_web_dispatcher_runs_both_hosted_collectors(monkeypatch, local_collection):
    monkeypatch.setenv('HOSTED_INVENTORY_COLLECTION_ENABLED', str(local_collection).lower())
    get_settings.cache_clear()
    started = []
    async def collector(name):
        started.append(name)
        await asyncio.Event().wait()
    original_sleep = asyncio.sleep
    async def stop(_):
        await original_sleep(0)
        raise asyncio.CancelledError
    monkeypatch.setattr(web, '_refill_saved_inventory', AsyncMock(return_value=0))
    monkeypatch.setattr(web, '_inventory_queue_status', AsyncMock(return_value=(12, 1, None)))
    dispatch = AsyncMock(return_value=0)
    monkeypatch.setattr(web, '_execute_queue_dispatch', dispatch)
    monkeypatch.setattr('app.rental_feed.run_rental_feed', lambda runtime: collector('lalafo'))
    monkeypatch.setattr('app.profile_originals.run_profile_originals', lambda runtime: collector('profile_originals'))
    monkeypatch.setattr(web.asyncio, 'sleep', stop)
    with pytest.raises(asyncio.CancelledError):
        await web._run_hosted_apartment_scheduler()
    dispatch.assert_awaited_once()
    assert sorted(started) == ['lalafo', 'profile_originals']


@pytest.mark.asyncio
async def test_queue_status_reuses_bot_pool_and_counts_only_queued(repositories, monkeypatch):
    from app.models import ApartmentInventoryQueue
    from tests.helpers import make_ad
    from datetime import datetime, timedelta, timezone
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        for index, (state, delta) in enumerate([('queued', -5), ('queued', 5), ('published', -10)]):
            apartment = await apartments.upsert_discovered(make_ad(lalafo_id=990001+index))
            session.add(ApartmentInventoryQueue(apartment_id=apartment.id, scheduled_at=now+timedelta(minutes=delta), window_key='pool-test', sequence=index+1, status=state))
    web._bot_runtime = SimpleNamespace(workflow_data={'apartments': apartments})
    import app.database
    def new_pool(*args, **kwargs):
        raise AssertionError('Scheduler must reuse the bot connection pool')
    monkeypatch.setattr(app.database, 'create_engine_and_session', new_pool)
    queued, due, earliest = await web._inventory_queue_status()
    assert (queued, due) == (2, 1)
    assert earliest.replace(tzinfo=timezone.utc) == now-timedelta(minutes=5)
    shared = await apartments.upsert_discovered(make_ad(lalafo_id=990100, rooms='shared', price=10000))
    async with sessions.begin() as session:
        session.add(ApartmentInventoryQueue(apartment_id=shared.id,
            scheduled_at=now+timedelta(hours=3), window_key='shared-future', sequence=4, status='queued'))
    assert (await web._inventory_queue_status())[0] == 3
    assert (await web._inventory_queue_status(whole_apartments_only=True))[0] == 2
    async with sessions.begin() as session:
        from sqlalchemy import update
        await session.execute(update(ApartmentInventoryQueue).values(status='published'))
    assert await web._inventory_queue_status() == (0, 0, None)


@pytest.mark.asyncio
async def test_queue_status_explains_daily_cap_even_when_more_cards_are_due(repositories, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import update
    from app.models import Apartment, ApartmentInventoryQueue
    from app.inventory import publication_day_start
    from tests.helpers import make_ad
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc)
    monkeypatch.setattr('app.inventory.MAX_PUBLICATIONS_PER_DAY', 1)
    sent = await apartments.upsert_discovered(make_ad(lalafo_id=990101))
    waiting = await apartments.upsert_discovered(make_ad(lalafo_id=990102))
    async with sessions.begin() as session:
        await session.execute(update(Apartment).where(Apartment.id==sent.id).values(
            publication_status='published',published_at=now))
        session.add(ApartmentInventoryQueue(apartment_id=waiting.id,scheduled_at=now-timedelta(minutes=5),window_key='overdue',sequence=1))
    web._bot_runtime = SimpleNamespace(workflow_data={'apartments': apartments})
    queued, due, _ = await web._inventory_queue_status()
    assert (queued, due) == (1, 1)
    state = web._apartment_scheduler_state
    assert state['daily_remaining_count'] == 0
    assert state['dispatch_pause_reason'] == 'daily_limit_reached'
    assert datetime.fromisoformat(state['daily_slot_available_at']) == (
        publication_day_start(now)+timedelta(days=1)
    ).astimezone(timezone.utc)


@pytest.mark.asyncio
async def test_saved_refill_reuses_initialized_runtime_database(repositories, monkeypatch):
    apartments, _, _ = repositories
    web._bot_runtime = SimpleNamespace(workflow_data={'apartments': apartments})
    import app.database
    from app.inventory import InventoryRepository
    monkeypatch.setattr(app.database, 'init_db', AsyncMock(side_effect=AssertionError('No schema check per refill')))
    monkeypatch.setattr(app.database, 'create_engine_and_session', lambda *_: (_ for _ in ()).throw(AssertionError('No new pool')))
    monkeypatch.setattr(InventoryRepository, 'reset_publication_history_for_code', AsyncMock(return_value=False))
    schedule = AsyncMock(return_value=3)
    monkeypatch.setattr(InventoryRepository, 'schedule_period', schedule)
    assert await web._refill_saved_inventory() == 3
    schedule.assert_awaited_once()


@pytest.mark.asyncio
async def test_text_deployment_preserves_queued_retry(repositories, monkeypatch):
    from app.models import ApartmentInventoryQueue
    from tests.helpers import make_ad
    from sqlalchemy import select
    apartments, _, sessions = repositories
    web._bot_runtime = SimpleNamespace(workflow_data={'apartments': apartments})
    await apartments.upsert_discovered(make_ad(lalafo_id=991901))
    monkeypatch.setenv('KOYEB_GIT_SHA', 'before-text-change')
    await web._refill_saved_inventory()
    async with sessions.begin() as session:
        row = await session.scalar(select(ApartmentInventoryQueue))
        assert row is not None
        row.attempts = 2
        row.last_error = 'TelegramPublishError'
        queue_id, scheduled_at = row.id, row.scheduled_at
    monkeypatch.setenv('KOYEB_GIT_SHA', 'after-text-change')
    await web._refill_saved_inventory()
    async with sessions() as session:
        row = await session.get(ApartmentInventoryQueue, queue_id)
        assert row is not None and row.attempts == 2
        assert row.last_error == 'TelegramPublishError'
        assert row.scheduled_at == scheduled_at


def test_paid_host_keeps_inventory_collection_enabled_without_github_cron(monkeypatch):
    from app.config import Settings
    monkeypatch.delenv('HOSTED_INVENTORY_COLLECTION_ENABLED', raising=False)
    settings = Settings(_env_file=None)
    assert settings.hosted_inventory_collection_enabled is True
    assert settings.hosted_apartment_scheduler_enabled is True

@pytest.mark.asyncio
@pytest.mark.parametrize('handler', ['miniapp_prepare_payment', 'miniapp_start_payment'])
async def test_unavailable_contact_never_creates_a_checkout(monkeypatch, handler):
    from fastapi import BackgroundTasks
    unavailable = SimpleNamespace(status='unavailable', apartment=SimpleNamespace(id=42), plan=None)
    payments = SimpleNamespace(submit=AsyncMock())
    service = SimpleNamespace(contact_status=AsyncMock(return_value=unavailable), begin_payment=AsyncMock())
    runtime = SimpleNamespace(workflow_data={'service': service, 'payments': payments})
    monkeypatch.setattr(web, '_miniapp_context', lambda _: (
        SimpleNamespace(), runtime, SimpleNamespace(id=123), 42))
    monkeypatch.setattr(web, '_record_funnel', AsyncMock())
    args = [web.MiniAppRequest(init_data='test', start_param='test')]
    if handler == 'miniapp_start_payment':
        args.append(BackgroundTasks())
    result = await getattr(web, handler)(*args)
    assert result['status'] == 'unavailable'
    assert 'payment_url' not in result
    payments.submit.assert_not_awaited()
    service.begin_payment.assert_not_awaited()


@pytest.mark.asyncio
async def test_switching_tariff_discards_only_unopened_checkout_before_submit(monkeypatch):
    from fastapi import BackgroundTasks
    from app import xpay

    order = []
    async def discard(*args, **kwargs):
        order.append(("discard", kwargs["plan"]))
        return True
    async def begin_payment(**kwargs):
        order.append(("submit", kwargs["plan"]))
        return SimpleNamespace(request=SimpleNamespace(
            id=1, status="awaiting_receipt", plan="single_contact",
        ))

    monkeypatch.setattr(xpay, "discard_unopened_checkout", discard)
    monkeypatch.setattr(web, "_miniapp_contact_status", AsyncMock(return_value=SimpleNamespace(
        status="unpaid", apartment=SimpleNamespace(id=42), plan=None,
    )))
    monkeypatch.setattr(web, "_miniapp_result_payload", lambda result: {"status": result.status})
    monkeypatch.setattr(web, "_xpay_checkout_url", AsyncMock(return_value="https://pay.xpay.kg/test"))
    settings = Settings(_env_file=None, xpay_client_id="id", xpay_client_secret="secret",
                        xpay_service_uuid="uuid", telegram_webhook_url="https://example.test/webhook")
    runtime = SimpleNamespace(workflow_data={
        "service": SimpleNamespace(begin_payment=begin_payment),
        "payments": SimpleNamespace(sessions=object()),
        "terms_consents": SimpleNamespace(accept=AsyncMock()),
    })
    result = await web._start_miniapp_checkout(
        web.MiniAppRequest(init_data="test", start_param="test", plan="single_contact"),
        BackgroundTasks(),
        (settings, runtime, SimpleNamespace(id=7, username=None, first_name=None), 42),
    )
    assert order == [("discard", WEEKLY_PLAN), ("submit", "single_contact")]
    assert result["payment_url"] == "https://pay.xpay.kg/test"
