"""Small, dependency-free parser for the bot's short music commands."""


def parse_track_request(search: str) -> tuple[str, bool]:
    """Return (query, soundcloud_only) for the ش ي / ش س command forms."""
    search = search.strip()
    if search == "س" or search.startswith("س "):
        return search[1:].strip(), True
    if search == "ي" or search.startswith("ي "):
        return search[1:].strip(), False
    return search, False
