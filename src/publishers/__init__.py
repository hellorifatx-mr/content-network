from . import facebook, instagram, pinterest, tiktok, youtube
from . import instagram_story, facebook_story          # Page 23

REGISTRY = {
    "facebook": facebook,
    "instagram": instagram,
    "pinterest": pinterest,
    "tiktok": tiktok,
    "youtube": youtube,
    "instagram_story": instagram_story,
    "facebook_story": facebook_story,
}


def get(platform):
    mod = REGISTRY.get(platform)
    if not mod:
        raise KeyError(f"no publisher module for platform '{platform}'")
    return mod
