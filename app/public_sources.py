"""Public rental sites supported by scheduled discovery and live revalidation."""
DIESEL = "https://diesel.elcat.kg/index.php?showtopic="
HOUSE = "https://www.house.kg/details/"
PREFIXES = (DIESEL, HOUSE)


def sources():
    from app import diesel, house_feed
    return {"diesel_feed": diesel, "house_feed": house_feed}


async def refresh(client, url):
    if url.startswith(DIESEL):
        return await sources()["diesel_feed"].fetch_topic(client, url)
    if url.startswith(HOUSE):
        return await sources()["house_feed"].fetch_topic(client, url)
    return None
