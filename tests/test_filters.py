from datetime import datetime, timedelta, timezone
import random

import pytest

from app.config import ADDITIONAL_SEARCH_URLS, DEFAULT_SEARCH_URL, Settings
from app.lalafo.parser import is_allowed
from app.listing_policy import listing_policy_eligible
from app.telegram.formatting import author_label, format_apartment, format_public_apartment
from app.lalafo.subletting import halve_subletting_candidates
from scripts.scrape_publish import (
    CURATED_ROTATION_SPECS,
    CURATED_ROTATION_LALAFO_IDS,
    MAX_REPOSTS_PER_RUN,
    MANAGED_PROFILE_TERM_OVERRIDES,
    PRIORITY_AD_SPECS,
    REALTOR_CANDIDATE_RESERVE_SHARE,
    SOURCE_ALLOWED_ROOMS,
    SOURCE_MAX_PRICE,
    SOURCE_MAX_POSTS_PER_RUN,
    SOURCE_MAX_SEARCH_PAGES,
    SOURCE_MIN_PHOTOS,
    SOURCE_MIN_PRICE,
    SOURCE_PUBLISH_SPACING_SECONDS,
    SOURCE_REPOST_AFTER_HOURS,
    TWO_BEDROOM_DAILY_LIMIT,
    TWO_BEDROOM_MAX_PER_RUN,
    TWO_BEDROOM_MAX_PRICE,
    TWO_BEDROOM_MIN_PRICE,
    candidate_quality,
    choose_managed_profile_cards,
    deduplicate_candidates,
    eligible_curated_apartments,
    is_central_district,
    is_preferred_district,
    is_substandard_structure,
    insert_randomly,
    managed_source_to_ad,
    minimum_price_for_rooms,
    mix_room_types,
    published_two_bedrooms_today,
    select_publish_batch,
    select_publish_batch_with_reposts,
    select_owners_then_realtors,
    source_candidate_targets,
)
from tests.helpers import make_ad


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"price": 40001}, "price"),
        ({"currency": "USD"}, "wrong_currency"),
        ({"rooms": "3"}, "rooms"),
        ({"city": "Ош"}, "wrong_city"),
        ({"category_id": 1}, "wrong_category"),
    ],
)
def test_filters_reject(overrides, reason):
    allowed, actual = is_allowed(
        make_ad(**{"rooms": "1", **overrides}),
        city="Бишкек",
        max_price=40000,
        rooms=SOURCE_ALLOWED_ROOMS,
    )
    assert not allowed
    assert actual == reason


def test_missing_district_requires_at_least_twenty_five_thousand():
    allowed, reason = is_allowed(
        make_ad(district=None, price=24_999),
        city="Бишкек",
        max_price=40_000,
        rooms=SOURCE_ALLOWED_ROOMS,
    )
    assert allowed is False
    assert reason == "missing_district_below_25000"


def test_allowed_and_format_has_no_source_or_description():
    ad = make_ad(rooms="1")
    assert is_allowed(
        ad, city="Бишкек", max_price=40000, rooms=SOURCE_ALLOWED_ROOMS
    )[0]
    text = format_apartment(ad)
    assert text == (
        "🏠 1-комнатная квартира\n📍 7 мкр\n🏙 Бишкек\n"
        "💰 35 000 сом\n🔐 Депозит: 20 000 сом"
    )
    assert "lalafo" not in text.lower()
    assert ad.phone not in text


def test_agency_listing_is_allowed_and_omits_author():
    ad = make_ad(owner_listing=False, rooms="1")
    assert is_allowed(
        ad, city="Бишкек", max_price=40000, rooms=SOURCE_ALLOWED_ROOMS
    )[0]
    text = format_apartment(ad)
    assert "👤 Автор:" not in text
    assert author_label(ad) is None
    assert "Статус:" not in text


def test_channel_source_always_marks_unknown_author():
    ad = make_ad(
        source_url="https://t.me/owners_bishkek/123",
        owner_listing=False,
        seller_type="unknown",
    )
    text = format_apartment(ad)
    assert "👤 Автор:" not in text
    assert author_label(ad) is None
    assert "Статус:" not in text
    assert "@owners_bishkek" not in text


def test_missing_district_uses_labeled_demo_location_and_omits_deposit():
    text = format_apartment(make_ad(district=None, deposit=None, rooms="studio"))
    assert text == (
        "🏠 Студия\n📍 Район не указан\n"
        "🏙 Бишкек\n💰 35 000 сом"
    )


def test_expanded_source_keeps_reposts_strictly_limited():
    settings = Settings(_env_file=None)

    assert SOURCE_ALLOWED_ROOMS == ("studio", "1", "2")
    assert SOURCE_MAX_POSTS_PER_RUN == 18
    assert SOURCE_PUBLISH_SPACING_SECONDS == 150
    assert SOURCE_MAX_SEARCH_PAGES == 30
    assert SOURCE_MIN_PRICE == 25_000
    assert SOURCE_MAX_PRICE == 50_000
    assert SOURCE_MIN_PHOTOS == 0
    assert MAX_REPOSTS_PER_RUN == 18
    assert SOURCE_REPOST_AFTER_HOURS == 168
    assert TWO_BEDROOM_MIN_PRICE == 25_000
    assert TWO_BEDROOM_MAX_PRICE == 50_000
    assert TWO_BEDROOM_DAILY_LIMIT == 20
    assert TWO_BEDROOM_MAX_PER_RUN == 2
    assert settings.rooms == "studio,1,2"
    assert settings.min_price == 25_000
    assert settings.max_price == 50_000
    assert settings.max_new_posts_per_run == 18
    assert settings.max_search_pages == 36
    assert settings.allow_no_district is True


def test_source_urls_follow_the_operator_filters():
    assert "/1-bedroom/" in DEFAULT_SEARCH_URL
    assert "/owner" in DEFAULT_SEARCH_URL
    assert "/studio/1-bedroom/owner/" in DEFAULT_SEARCH_URL
    assert "/semeynym/param-bez-detey/studentam/" in DEFAULT_SEARCH_URL
    assert "/bez-podseleniya/mozhno-s-zhivotnymi" in DEFAULT_SEARCH_URL
    assert "bez-zhivotnyh" not in DEFAULT_SEARCH_URL
    assert "price[from]=25000&price[to]=45000" in DEFAULT_SEARCH_URL
    assert len(ADDITIONAL_SEARCH_URLS) == 14
    assert all("/owner?" in url for url in ADDITIONAL_SEARCH_URLS)
    assert all("bez-podseleniya" not in url for url in ADDITIONAL_SEARCH_URLS)
    assert all("price[from]=25000&price[to]=45000" in url for url in ADDITIONAL_SEARCH_URLS)


def test_discovery_reserves_capacity_for_owner_shortage():
    targets = source_candidate_targets(300, source_count=3, batch_limit=18)

    assert REALTOR_CANDIDATE_RESERVE_SHARE == 0.0
    assert targets == [150, 300, 300]



def test_inventory_sources_keep_fallback_capacity():
    targets = source_candidate_targets(
        240,
        source_count=4,
        batch_limit=18,
        owner_source_count=2,
    )

    assert targets == [120, 240, 240, 240]



def test_supported_room_types_have_twenty_five_thousand_price_floor():
    assert minimum_price_for_rooms("studio") == 25_000
    assert minimum_price_for_rooms("1") == 25_000
    assert minimum_price_for_rooms("2") == 25_000


@pytest.mark.parametrize("price", [25_000, 35_000, 40_000])
def test_confirmed_owners_are_eligible_in_every_district_through_40000(price):
    assert listing_policy_eligible(make_ad(
        price=price, district="Арча-Бешик", owner_listing=True,
        seller_type="owner",
    ))


def test_realtors_can_enter_quota_controlled_selection():
    for price, district in ((35_000, "Восток-5"), (30_000, "Арча-Бешик")):
        assert listing_policy_eligible(make_ad(
            price=price, district=district, owner_listing=False,
            seller_type="realtor",
        ))


def test_unclassified_listings_enter_public_selection():
    assert listing_policy_eligible(make_ad(
        price=30_000, district="ЦУМ", owner_listing=False,
        seller_type="unknown",
    ))


@pytest.mark.parametrize("term", ["контейнер", "времянка", "вагончик", "барак"])
def test_substandard_housing_terms_are_rejected(term):
    assert is_substandard_structure(make_ad(source_description=f"Сдаётся {term}"))


@pytest.mark.parametrize(
    "term",
    [
        "гостиница",
        "гостиничный номер",
        "отель",
        "мотель",
        "хостел",
        "апарт-отель",
        "гостевой дом",
        "hotel",
        "motel",
        "hostel",
        "посуточно",
        "почасовая аренда",
        "на сутки",
        "на ночь",
        "ночлег",
        "сдаётся номер",
        "номер со всеми удобствами",
        "квартирное бюро",
    ],
)
def test_lodging_businesses_are_rejected(term):
    ad = make_ad(source_title=f"Сдаётся квартира, {term}")
    assert is_substandard_structure(ad)
    allowed, reason = is_allowed(
        ad, city="Бишкек", max_price=40_000, rooms=SOURCE_ALLOWED_ROOMS
    )
    assert allowed is False
    assert reason == "lodging_business"


def test_hotel_type_in_structured_field_is_rejected_with_owner_label():
    ad = make_ad(
        source_title="Сдаётся 1-комнатная квартира",
        source_description="Долгосрочно, Бишкек",
        source_params=[{"name": "Тип жилья", "value": "Гостиница"}],
    )
    assert not listing_policy_eligible(ad)
    assert is_substandard_structure(ad)
    assert is_allowed(ad, city="Бишкек", max_price=40_000,
                      rooms=SOURCE_ALLOWED_ROOMS) == (False, "lodging_business")


def test_kotelnaya_address_does_not_trigger_hotel_filter():
    ad = make_ad(source_description="Квартира рядом с котельной")
    assert not is_substandard_structure(ad)


def test_people_looking_for_housing_are_rejected_in_russian_and_kyrgyz():
    ad = make_ad(source_title="КВАРТИРА КЕРЕК КВАРТИРА НУЖНА ДОО 25 000")
    assert is_substandard_structure(ad)


@pytest.mark.parametrize(
    "text",
    [
        "Ищем одну девушку для совместного проживания",
        "Ищу парня для совместного проживания",
        "Совместное проживание в квартире",
    ],
)
def test_people_seeking_flatmates_are_rejected(text):
    assert is_substandard_structure(make_ad(source_title=text))


def test_flatmate_search_is_rejected_when_only_the_source_url_keeps_the_title():
    ad = make_ad(source_title="", source_description="")
    ad.source_url = "https://lalafo.kg/bishkek/ads/isem-odnu-devusku-dla-sovmestnogo-id-91824890"
    assert is_substandard_structure(ad)


def test_single_floor_temporary_style_unit_is_rejected():
    ad = make_ad(
        source_params=[
            {"name": "Этаж", "value": "1"},
            {"name": "Количество этажей", "value": "1"},
        ]
    )
    assert is_substandard_structure(ad)


@pytest.mark.parametrize("district", ["Алтын-Ордо ж/м", "Ак-Ордо 3 ж/м", "Колмо жилмассив"])
def test_residential_settlement_apartments_are_not_rejected_by_district(district):
    assert not is_substandard_structure(make_ad(district=district, price=20_000))


def test_private_house_and_annex_descriptions_are_rejected():
    assert is_substandard_structure(make_ad(source_description="Комната в частном доме"))
    assert is_substandard_structure(make_ad(source_description="Тёплая пристройка"))


def test_normal_multistorey_apartment_is_kept():
    ad = make_ad(
        source_params=[
            {"name": "Этаж", "value": "3"},
            {"name": "Количество этажей", "value": "9"},
        ]
    )
    assert not is_substandard_structure(ad)


def test_room_types_are_interleaved_instead_of_batched():
    cards = [
        make_ad(lalafo_id=1, rooms="1"),
        make_ad(lalafo_id=2, rooms="2"),
        make_ad(lalafo_id=3, rooms="studio"),
        make_ad(lalafo_id=4, rooms="1"),
        make_ad(lalafo_id=5, rooms="2"),
        make_ad(lalafo_id=6, rooms="studio"),
    ]

    assert [ad.rooms for ad in mix_room_types(cards)] == [
        "studio", "2", "1", "studio", "2", "1"
    ]


@pytest.mark.asyncio
async def test_daily_two_bedroom_count_ignores_cheap_and_other_rooms(
    repositories,
):
    apartments, _, sessions = repositories
    valid = await apartments.upsert_discovered(
        make_ad(lalafo_id=9901, rooms="2", price=25_000)
    )
    cheap = await apartments.upsert_discovered(
        make_ad(lalafo_id=9902, rooms="2", price=15_000)
    )
    one_room = await apartments.upsert_discovered(
        make_ad(lalafo_id=9903, rooms="1", price=25_000)
    )
    for message_id, apartment in enumerate((valid, cheap, one_room), start=1):
        await apartments.mark_published(
            apartment.id,
            chat_id=-1001,
            message_id=message_id,
        )

    assert await published_two_bedrooms_today(sessions) == 1


def test_curated_rotation_preserves_manually_approved_apartments():
    assert CURATED_ROTATION_SPECS == (
        ("Моссовет", 20_000),
    )


def test_stale_operator_priority_links_are_not_in_the_hot_path():
    assert PRIORITY_AD_SPECS == ()
    assert CURATED_ROTATION_LALAFO_IDS == (
        115333471,
        112925333,
        114091573,
        116107608,
        116136417,
        115936987,
        116040769,
        116159856,
        114533207,
        116120466,
    )


def test_curated_rotation_never_reposts_published_apartments():
    apartments = [
        type("ApartmentStub", (), {"lalafo_id": lalafo_id})()
        for lalafo_id in (101, 102, 103)
    ]

    eligible = eligible_curated_apartments(
        apartments,
        published_ids={101, 102},
        repostable_ids=set(),
    )

    assert [apartment.lalafo_id for apartment in eligible] == [103]


def test_publish_batch_omits_realtor_author():
    realtor = make_ad(lalafo_id=1, district="ЦУМ", owner_listing=False)
    owner = make_ad(lalafo_id=2, district="Тунгуч", owner_listing=True)

    selected = select_publish_batch([realtor, owner], limit=2)
    assert {ad.lalafo_id for ad in selected} == {1, 2}
    assert "Автор:" not in format_apartment(realtor)
    assert author_label(realtor) is None


def test_unknown_author_label_is_stable_and_exact():
    ads = [
        make_ad(owner_listing=False, seller_type="unknown", phone=f"+996700{index:06d}")
        for index in range(40)
    ]
    labels = {author_label(ad) for ad in ads}
    assert labels == {None}
    assert all(author_label(ad) == author_label(ad) for ad in ads)


def test_mixed_batch_keeps_only_owners():
    owners = [
        make_ad(lalafo_id=index, owner_listing=True, phone=f"+996700{index:06d}")
        for index in (1, 2, 6, 7, 8)
    ]
    realtors = [
        make_ad(lalafo_id=index, owner_listing=False, district="ЦУМ", phone=f"+996555{index:06d}")
        for index in (3, 4, 5)
    ]

    selected = select_owners_then_realtors(owners + realtors, limit=4)

    assert len(selected) == 4
    assert all(ad.owner_listing and ad.seller_type == "owner" for ad in selected)


def test_permanently_excluded_source_never_enters_a_publish_batch():
    blocked = make_ad(
        lalafo_id=115809037,
        source_url="https://lalafo.kg/bishkek/ads/example-id-115809037",
        district="ЦУМ",
    )
    allowed = make_ad(lalafo_id=115809038, district="ЦУМ")

    assert select_publish_batch([blocked, allowed], limit=2) == [allowed]


def test_subletting_listing_is_allowed_but_not_labeled():
    ad = make_ad(no_subletting=False, rooms="1")

    assert is_allowed(
        ad, city="Бишкек", max_price=40000, rooms=SOURCE_ALLOWED_ROOMS
    )[0]
    assert "подсел" not in format_apartment(ad).casefold()


def test_subletting_candidate_supply_is_halved_deterministically():
    whole = [
        make_ad(lalafo_id=100 + index, no_subletting=True)
        for index in range(3)
    ]
    shared = [
        make_ad(lalafo_id=200 + index, no_subletting=False)
        for index in range(6)
    ]

    reduced = halve_subletting_candidates(list(reversed(whole + shared)))

    assert sum(ad.no_subletting for ad in reduced) == 3
    assert sum(not ad.no_subletting for ad in reduced) == 3
    assert {ad.lalafo_id for ad in reduced if not ad.no_subletting} == {
        200, 202, 204
    }


def test_public_card_has_short_bot_promotion():
    text = format_public_apartment(make_ad(), bot_username="@arenda312bot")
    assert text.endswith("🔎 Ищешь квартиру? Подай заявку на поиск → https://t.me/arenda312bot/access?startapp=rentify_ad_search")


def test_public_card_can_link_wanted_form_directly():
    text = format_public_apartment(
        make_ad(),
        bot_username="@arenda312bot",
        wanted_deep_link=True,
    )

    assert text.endswith(
        '🔎 Ищешь квартиру? '
        '<a href="https://t.me/arenda312bot/access?startapp=rentify_ad_search">Подай заявку на поиск</a>'
    )


@pytest.mark.parametrize(
    "district",
    [
        "Филармония",
        "ЦУМ",
        "ГУМ",
        "Восток-5 мкр",
        "5 мкр",
        "6 мкр",
        "7 мкр",
        "Дордой Плаза",
        "Бишкек Парк",
        "Караван ТЦ",
        "Центр",
        "Золотой квадрат",
        "Площадь Ала-Тоо",
        "Ош базар",
        "Молодая Гвардия",
        "Аламедин-1",
    ],
)
def test_requested_districts_are_preferred(district):
    assert is_preferred_district(district)


def test_other_numbered_microdistrict_is_not_mistaken_for_fifth():
    assert not is_preferred_district("15 мкр")


def test_quality_prefers_requested_area_and_photos_over_low_price():
    preferred = make_ad(district="Филармония", photo_urls=["1"], price=30_000)
    elsewhere = make_ad(district="Асанбай", photo_urls=["1", "2"], price=20_000)
    assert candidate_quality(preferred) > candidate_quality(elsewhere)

    bargain = make_ad(district="5 мкр", photo_urls=["1"] * 5, price=25_000)
    expensive = make_ad(district="5 мкр", photo_urls=["1"] * 10, price=35_000)
    sparse = make_ad(district="5 мкр", photo_urls=["1"] * 4, price=10_000)
    assert candidate_quality(bargain) > candidate_quality(expensive)
    assert candidate_quality(bargain) > candidate_quality(sparse)


def test_quality_prefers_affordable_central_apartments_with_useful_photos():
    central_bargain = make_ad(district="Филармония", photo_urls=["1"] * 5, price=25_000)
    central_expensive = make_ad(district="ЦУМ", photo_urls=["1"] * 10, price=39_000)
    cheap_outskirts = make_ad(district="Асанбай", photo_urls=["1"] * 10, price=20_000)

    assert is_central_district(central_bargain.district)
    assert candidate_quality(central_bargain) > candidate_quality(central_expensive)
    assert candidate_quality(central_bargain) > candidate_quality(cheap_outskirts)


def test_publish_batch_includes_other_districts_equally():
    preferred = [
        make_ad(lalafo_id=index, district="ЦУМ", phone=f"+996555000{index:03d}")
        for index in range(1, 81)
    ]
    other = [
        make_ad(lalafo_id=100 + index, district="Асанбай", phone=f"+996700000{index:03d}", owner_listing=True)
        for index in range(1, 81)
    ]

    selected = select_publish_batch(preferred + other, 60)

    assert len(selected) == 60
    assert sum(is_central_district(ad.district) for ad in selected) == 30
    assert sum(ad.owner_listing and not is_central_district(ad.district) for ad in selected) == 30


def test_publish_batch_keeps_both_area_groups():
    central = [
        make_ad(lalafo_id=index, district="ЦУМ", phone=f"+996555100{index:03d}")
        for index in range(1, 31)
    ]
    preferred = [
        make_ad(
            lalafo_id=100 + index,
            district="Восток-5 мкр",
            phone=f"+996555200{index:03d}",
            owner_listing=True,
        )
        for index in range(1, 31)
    ]
    other = [
        make_ad(lalafo_id=200 + index, district="Асанбай", phone=f"+996555300{index:03d}")
        for index in range(1, 31)
    ]

    selected = select_publish_batch(central + preferred + other, 25)

    assert len(selected) == 25
    assert sum(is_central_district(ad.district) for ad in selected) == 13
    assert sum(ad.owner_listing and not is_central_district(ad.district) for ad in selected) == 12


def test_publish_batch_rotates_districts_within_other_areas():
    districts = ("Асанбай", "Джал", "Тунгуч")
    candidates = [
        make_ad(lalafo_id=100 + district_index * 10 + index,
                district=district, phone=f"+996700{district_index}{index:05d}")
        for district_index, district in enumerate(districts)
        for index in range(5)
    ]

    selected = select_publish_batch(candidates, 6)

    assert {ad.district for ad in selected} == set(districts)


def test_owner_realtor_refill_does_not_duplicate_cards():
    owners = [
        make_ad(lalafo_id=index, owner_listing=True, phone=f"+996700{index:06d}")
        for index in (1, 2, 3)
    ]

    selected = select_owners_then_realtors(owners, limit=4)

    assert len(selected) == 3
    assert len({ad.lalafo_id for ad in selected}) == 3


def test_publish_batch_fills_available_space_when_one_group_is_small():
    preferred = [make_ad(lalafo_id=1, district="ГУМ")]
    other = [make_ad(lalafo_id=10 + index, district="Джал") for index in range(10)]

    selected = select_publish_batch(preferred + other, 8)

    assert len(selected) == 8
    assert preferred[0] in selected


def test_publish_batch_never_contains_the_same_lalafo_ad_twice():
    duplicate = make_ad(lalafo_id=777, district="Тунгуч", phone="+996700000777")
    candidates = [
        duplicate,
        make_ad(lalafo_id=778, district="ЦУМ", phone="+996700000778"),
        duplicate.model_copy(update={"photo_urls": duplicate.photo_urls * 2}),
    ]

    selected = select_publish_batch(candidates, 3)

    assert [ad.lalafo_id for ad in selected].count(777) == 1
    assert len(selected) == 2
    assert len(next(ad for ad in selected if ad.lalafo_id == 777).photo_urls) == 2


def test_publish_batch_uses_eligible_repeat_to_fill_fresh_shortage():
    duplicate = make_ad(lalafo_id=900, district="Тунгуч", phone="+996700000900")
    selected = select_publish_batch_with_reposts(
        [duplicate, duplicate, make_ad(lalafo_id=901, phone="+996700000901")],
        {900: datetime.now(timezone.utc) - timedelta(days=2)},
        3,
    )

    assert len(selected) == 2
    assert {ad.lalafo_id for ad in selected} == {901, 900}


def test_candidate_deduplication_keeps_the_higher_quality_copy():
    weaker = make_ad(lalafo_id=950, district="Джал", phone="+996700000950")
    stronger = weaker.model_copy(update={"district": "ЦУМ"})

    assert deduplicate_candidates([weaker, stronger]) == [stronger]


def test_managed_profile_card_keeps_original_contact_but_uses_profile_terms():
    original = make_ad(
        lalafo_id=700,
        price=22_000,
        district="Исходный район",
        phone="+996700000700",
        photo_urls=["original-1", "original-2"],
    )
    managed = make_ad(
        lalafo_id=900,
        price=31_000,
        district="Филармония",
        phone="",
        photo_urls=["profile-copy"],
    )

    merged = managed_source_to_ad(original, managed)

    assert merged.lalafo_id == original.lalafo_id
    assert merged.source_url == original.source_url
    assert merged.phone == original.phone
    assert merged.photo_urls == original.photo_urls
    assert merged.price == managed.price
    assert merged.district == managed.district


def test_all_current_managed_profile_cards_are_selected():
    managed = [make_ad(lalafo_id=index) for index in (701, 702, 703)]
    normal = [make_ad(lalafo_id=index) for index in (801, 802, 803)]

    selected = choose_managed_profile_cards(
        managed,
        rng=random.Random(4),
    )
    mixed = insert_randomly(normal, selected, rng=random.Random(2))

    assert len(selected) == 3
    assert len(mixed) == 6
    assert {ad.lalafo_id for ad in selected} == {701, 702, 703}


def test_current_lalafo_account_cards_keep_their_visible_terms():
    assert MANAGED_PROFILE_TERM_OVERRIDES == {
        116308426: (26_000, "Восток-5"),
        116308347: (28_000, "Восток-5"),
        116325992: (32_000, "Филармония"),
        116325997: (32_000, "Восток-5"),
        114621485: (35_000, "ЦУМ"),
    }


def test_publish_batch_uses_fresh_cards_before_any_reposts():
    candidates = [
        make_ad(
            lalafo_id=index,
            district="ЦУМ" if index % 2 else "Джал",
            phone=f"+996555{index:06d}",
        )
        for index in range(1, 61)
    ]
    now = datetime.now(timezone.utc)
    repost_times = {index: now - timedelta(hours=index) for index in range(51, 61)}

    selected = select_publish_batch_with_reposts(candidates, repost_times, 25)

    assert len(selected) == 25
    assert not ({ad.lalafo_id for ad in selected} & set(repost_times))


def test_publish_batch_uses_fresh_cards_when_repeats_are_unavailable():
    candidates = [
        make_ad(lalafo_id=index, phone=f"+996700{index:06d}")
        for index in range(1, 46)
    ]

    selected = select_publish_batch_with_reposts(
        candidates,
        {45: datetime.now(timezone.utc) - timedelta(days=1)},
        25,
    )

    assert len(selected) == 25
    assert sum(ad.lalafo_id == 45 for ad in selected) == 0


def test_publish_batch_fills_shortage_with_eligible_reposts():
    fresh = [
        make_ad(lalafo_id=index, phone=f"+996700{index:06d}")
        for index in range(1, 11)
    ]
    repeats = [
        make_ad(lalafo_id=100 + index, phone=f"+996701{index:06d}")
        for index in range(1, 31)
    ]
    now = datetime.now(timezone.utc)
    repost_times = {
        ad.lalafo_id: now - timedelta(hours=index)
        for index, ad in enumerate(repeats, start=1)
    }

    selected = select_publish_batch_with_reposts(fresh + repeats, repost_times, 25)
    selected_ids = {ad.lalafo_id for ad in selected}

    assert len(selected) == 25
    assert {ad.lalafo_id for ad in fresh}.issubset(selected_ids)
    assert len({ad.lalafo_id for ad in repeats} & selected_ids) == 15


def test_publish_batch_caps_reposts_per_run():
    fresh = [
        make_ad(lalafo_id=index, phone=f"+996702{index:06d}")
        for index in range(1, 11)
    ]
    repeats = [
        make_ad(lalafo_id=100 + index, phone=f"+996703{index:06d}")
        for index in range(1, 31)
    ]
    now = datetime.now(timezone.utc)
    repost_times = {
        ad.lalafo_id: now - timedelta(days=2, minutes=index)
        for index, ad in enumerate(repeats, start=1)
    }

    selected = select_publish_batch_with_reposts(fresh + repeats, repost_times, 40)

    assert len(selected) == 28
    assert len({ad.lalafo_id for ad in selected} & set(repost_times)) == 18


@pytest.mark.parametrize(
    "overrides, expected",
    [
        ({"phone_source_version": 2}, "👤 Собственник"),
        ({"phone_source_version": 0}, "👤 Собственник"),
        ({"phone_source_version": 2, "phone": ""}, "👤 Собственник"),
        ({"phone_source_version": 2, "source_url": "manual://telegram/123"}, "👤 Собственник"),
        ({"phone_source_version": 2, "owner_listing": False}, None),
        ({"phone_source_version": 2, "seller_type": "unknown"}, None),
    ],
)
def test_public_cards_mark_only_confirmed_owners(overrides, expected):
    ad = make_ad(**overrides)
    assert author_label(ad) == expected
    text = format_public_apartment(ad, bot_username="rentttkg")
    assert "Контакты проверены" not in text
    assert "Собственник" not in text
    assert "Риелтор" not in text


@pytest.mark.parametrize("description", ["Арендага квартира берилет", "Арендага батир берилет, 2 комнаталуу", "Квартира арендага берилет"])
def test_kyrgyz_rental_offers_are_not_wanted_ads(description):
    assert not is_substandard_structure(make_ad(source_description=description))


def test_kyrgyz_wanted_ad_still_rejected():
    assert is_substandard_structure(make_ad(source_description="Квартира арендага керек"))


def test_searches_cover_owner_mixed_and_agency_inventory():
    from app.config import (
        INVENTORY_MIXED_DISTRICTS,
        INVENTORY_OWNER_DISTRICTS,
        INVENTORY_SEARCH_URLS,
        LALAFO_DISTRICT_FILTERS,
    )
    from urllib.parse import parse_qs,urlsplit
    owner_ranges=[]
    for url in INVENTORY_SEARCH_URLS:
        if urlsplit(url).path.endswith('/studio/1-bedroom/owner'):
            q=parse_qs(urlsplit(url).query)
            owner_ranges.append((int(q['price[from]'][0]),int(q['price[to]'][0])))
    assert owner_ranges==[(25000,45000),(25000,27999),(28000,31999),(32000,35999),(36000,45000)]
    assert set(INVENTORY_OWNER_DISTRICTS) == {
        slug for slug, _ in LALAFO_DISTRICT_FILTERS
    }
    from app.config import OWNER_ROOM_ROUTES, OWNER_AREA_ROUTES, INVENTORY_PRIORITY_DISTRICTS, EXTRA_ROOM_ROUTES
    extra = len(OWNER_ROOM_ROUTES) + len(OWNER_AREA_ROUTES)
    assert extra == 64 + 5 + len(INVENTORY_OWNER_DISTRICTS)
    assert len(INVENTORY_SEARCH_URLS) == 19 + extra + len(EXTRA_ROOM_ROUTES) + 4 * len(INVENTORY_PRIORITY_DISTRICTS) + len(INVENTORY_OWNER_DISTRICTS) + len(INVENTORY_MIXED_DISTRICTS)
    assert sum('/owner?' in url for url in INVENTORY_SEARCH_URLS) == 5 + extra + len(INVENTORY_OWNER_DISTRICTS)
    assert sum('/agent/real-estate-agency?' in url for url in INVENTORY_SEARCH_URLS) == 5


def test_source_rotation_covers_owner_and_unknown_sources():
    from scripts.scrape_publish import rotate_inventory_sources
    from app.config import INVENTORY_SEARCH_URLS
    primary = next(url for url in INVENTORY_SEARCH_URLS
                   if "/studio/1-bedroom/owner?price[from]=25000&price[to]=45000" in url)
    agencies = {url for url in INVENTORY_SEARCH_URLS if "real-estate-agency" in url}
    rotating = set(INVENTORY_SEARCH_URLS) - {primary} - agencies
    first_rotating = set()
    first_agency = set()
    for cycle in range(len(INVENTORY_SEARCH_URLS)):
        urls = rotate_inventory_sources(INVENTORY_SEARCH_URLS, now=datetime.fromtimestamp(cycle * 180, timezone.utc))
        assert set(urls) == set(INVENTORY_SEARCH_URLS)
        assert urls[0] == primary
        assert set(urls[-len(agencies):]) == agencies
        assert all("/owner?" in url for url in urls[:4])
        first_rotating.update(urls[1:5])
        first_agency.add(urls[-len(agencies)])
    assert first_rotating == rotating
    assert first_agency == agencies

@pytest.mark.parametrize('rooms', ['studio', '1', '2'])
@pytest.mark.parametrize('price,eligible', [(24999, False), (25000, True), (40000, True), (40001, True), (45000, True), (45001, False), (50000, False), (50001, False)])
def test_public_rent_price_boundaries_for_each_room_type(rooms, price, eligible):
    assert listing_policy_eligible(make_ad(rooms=rooms, price=price, owner_listing=True, seller_type='owner')) is (eligible or (rooms == "2" and 45000 < price <= 50000))
