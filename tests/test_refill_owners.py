import pytest
from app.config import Settings, OWNER_ROOM_ROUTES
from tests.helpers import make_ad
from scripts import refill_owners


@pytest.mark.asyncio
async def test_new_only_across_pages_and_runs(repositories, monkeypatch):
    apartments, _, sessions = repositories

    class Source:
        async def search(self, url, page):
            return {"_meta": {"currentPage": page, "pageCount": 2},
                    "items": [{"id": i, "status_id": 2} for i in ([1, 2] if page == 1 else [3, 4])]}

        async def detail(self, i):
            return make_ad(lalafo_id=i, owner_listing=i != 2, price=46000 if i == 3 else 32000,
                           rooms="2" if i == 1 else "1")

    monkeypatch.setattr(refill_owners, "parsed_public_ad", lambda ad: ad)
    for new in (1, 0):
        stats = {"pages": 0, "new_owner_listings": 0}
        await refill_owners.collect(Source(), sessions, Settings(), stats)
        assert stats["pages"] == 2 * len(OWNER_ROOM_ROUTES)
        assert stats["new_owner_listings"] == stats["new_queued"] == new
        assert stats["owners_queued"] == 1
    assert (await apartments.get_by_lalafo(4)).seller_type == "owner"
