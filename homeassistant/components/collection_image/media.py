"""Browse the images in a collection."""

from collections.abc import AsyncGenerator
import logging

from homeassistant.components.media_player import BrowseError, BrowseMedia, MediaClass
from homeassistant.components.media_source import async_browse_media
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_MEDIA

_LOGGER = logging.getLogger(__name__)


async def async_iter_collection_images(
    hass: HomeAssistant, entry: ConfigEntry
) -> AsyncGenerator[tuple[int, BrowseMedia]]:
    """Yield images in order with the index of their configured media item."""
    for source, directory in enumerate(entry.options[CONF_MEDIA]):
        media_id = directory["media_content_id"]
        media_type = directory.get("media_content_type", "")
        # Media sources cannot browse a single image.
        if media_type.startswith("image/"):
            yield (
                source,
                BrowseMedia(
                    media_class=MediaClass.IMAGE,
                    media_content_id=media_id,
                    media_content_type=media_type,
                    title=media_id,
                    can_play=True,
                    can_expand=False,
                ),
            )
            continue

        try:
            folder = await async_browse_media(hass, media_id)
        except BrowseError as err:
            _LOGGER.warning("%s: %s", entry.title, err)
            continue

        children = [
            child
            for child in folder.children or ()
            if child.media_class == MediaClass.IMAGE
        ]
        if not children:
            _LOGGER.warning("%s: No valid images in %s", entry.title, media_id)
        for child in children:
            yield source, child
