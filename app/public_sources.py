"""Public rental sites supported by scheduled discovery and live revalidation."""
DIESEL = "https://diesel.elcat.kg/index.php?showtopic="
HOUSE = "https://www.house.kg/details/"
STROKA = "https://stroka.kg/ad/"
MYHOUSE = "https://myhouse.kg/bishkek/rent/apartment/"
PREFIXES = (DIESEL, HOUSE, STROKA, MYHOUSE)


def sources():
    from app import diesel, house_feed, stroka, myhouse
    return {"diesel_feed": diesel, "house_feed": house_feed, "stroka_feed": stroka, "myhouse_feed": myhouse}


async def refresh(client, url):
    if url.startswith(DIESEL):
        return await sources()["diesel_feed"].fetch_topic(client, url)
    if url.startswith(HOUSE):
        return await sources()["house_feed"].fetch_topic(client, url)
    if url.startswith(STROKA):
        return await sources()["stroka_feed"].fetch_topic(client, url)
    if url.startswith(MYHOUSE):
        return await sources()["myhouse_feed"].fetch_topic(client, url)
    return None
