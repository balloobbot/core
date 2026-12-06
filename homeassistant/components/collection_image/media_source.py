"""Expose image collections in the media browser."""

from contextlib import aclosing
from typing import override
from urllib.parse import quote

from homeassistant.components.media_player import BrowseError, MediaClass
from homeassistant.components.media_source import (
    URI_SCHEME,
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
    async_resolve_media,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import CONF_MEDIA, DOMAIN
from .media import async_iter_collection_images


async def async_get_media_source(hass: HomeAssistant) -> MediaSource:
    """Set up the Collections media source."""
    return CollectionMediaSource(DOMAIN)


def _collection_folder(
    entry: ConfigEntry, *, thumbnail: str | None = None
) -> BrowseMediaSource:
    return BrowseMediaSource(
        domain=DOMAIN,
        identifier=entry.entry_id,
        media_class=MediaClass.DIRECTORY,
        media_content_type="",
        title=entry.title,
        can_expand=True,
        can_play=False,
        children_media_class=MediaClass.IMAGE,
        thumbnail=thumbnail,
    )


async def _async_collection_thumbnail(
    hass: HomeAssistant, entry: ConfigEntry
) -> str | None:
    async with aclosing(async_iter_collection_images(hass, entry)) as images:
        first_image = await anext(images, None)
    if first_image is None:
        return None

    source, photo = first_image
    if photo.thumbnail:
        return photo.thumbnail

    selection = entry.options[CONF_MEDIA][source]
    if selection["media_content_id"] == photo.media_content_id:
        thumbnail = selection.get("metadata", {}).get("thumbnail")
        if isinstance(thumbnail, str) and (
            thumbnail.startswith(("https://", "http://"))
            or (thumbnail.startswith("/") and not thumbnail.startswith("//"))
        ):
            return thumbnail

    # Entity media IDs resolve to streams, not still images.
    if photo.media_content_id.startswith(
        (f"{URI_SCHEME}camera/", f"{URI_SCHEME}image/")
    ):
        return None

    try:
        media = await async_resolve_media(hass, photo.media_content_id, None)
    except HomeAssistantError:
        return None
    if not media.mime_type.startswith("image/"):
        return None
    # The local media source returns a URL with a raw file name.
    return (
        quote(media.url)
        if media.path is not None and media.url.startswith("/media/")
        else media.url
    )


class CollectionMediaSource(MediaSource):
    """Provide folders for configured image collections."""

    name = "Collections"

    @override
    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        """Browse collections or the images in a collection."""
        entries = item.hass.config_entries.async_loaded_entries(DOMAIN)
        if not item.identifier:
            return BrowseMediaSource(
                domain=DOMAIN,
                identifier=None,
                media_class=MediaClass.APP,
                media_content_type="",
                title=self.name,
                can_expand=True,
                can_play=False,
                children_media_class=MediaClass.DIRECTORY,
                children=[
                    _collection_folder(
                        entry,
                        thumbnail=await _async_collection_thumbnail(item.hass, entry),
                    )
                    for entry in entries
                ],
            )

        for entry in entries:
            if entry.entry_id == item.identifier:
                folder = _collection_folder(entry)
                folder.children = [
                    child
                    async for _, child in async_iter_collection_images(item.hass, entry)
                ]
                return folder
        raise BrowseError(
            translation_domain=DOMAIN, translation_key="collection_not_found"
        )

    @override
    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Only the images inside a collection are playable."""
        raise Unresolvable(
            translation_domain=DOMAIN, translation_key="collection_not_playable"
        )
