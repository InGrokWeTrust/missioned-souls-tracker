"""Shared channel exclusions: exact IDs and conventional music Topic names.

The narrow name suffix policy does not change broad video-title matching.
"""

EXCLUDED_CHANNEL_IDS = frozenset({
    "UCtEs-cB4K1XFnXgLrIWW1Zg",  # HCJB Music Reaction
    "UCcP_2YD7lJBLXvG0BiccK_A",  # Release - Topic; operator-approved exclusion after persistent uploads 404
    "UCfJrJQQDXUtN15Hl8giHA0A",  # Missioned souls - Topic; persistent uploads 404
    "UC_3F20laOQoBGwjTPUjcreQ",  # Allex Rodrigues; operator-approved removal after repeated uploads 404
    "UCucnXR4qmpfnEsPUMSnE_Gw",  # Tristan Reacts; operator-reported banned channel, repeated uploads 404
})


def is_excluded_channel(channel_id, channel_title=None):
    """Exclude exact IDs or the conventional nonempty Artist - Topic suffix."""
    if channel_id in EXCLUDED_CHANNEL_IDS:
        return True
    if not isinstance(channel_title, str):
        return False
    name = channel_title.strip().casefold()
    suffix = " - topic"
    return name.endswith(suffix) and bool(name[:-len(suffix)].strip())
