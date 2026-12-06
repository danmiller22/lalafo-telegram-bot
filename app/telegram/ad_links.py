"""Direct Telegram launch links for the separate advertising screens."""

MINI_APP_SHORT_NAME = "access"
AD_START_PARAMS = {"rental": "rentify_ad_rental", "search": "rentify_ad_search"}


def ad_mini_app_url(bot_username: str, kind: str) -> str:
    return f"https://t.me/{bot_username.lstrip('@')}/{MINI_APP_SHORT_NAME}?startapp={AD_START_PARAMS[kind]}"
