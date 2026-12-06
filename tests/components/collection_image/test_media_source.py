"""Tests for browsing image collections."""

from http import HTTPStatus
from pathlib import Path

import pytest
from pytest_homeassistant.typing import ClientSessionGenerator

from homeassistant.components import media_source
from homeassistant.components.collection_image.const import CONF_MEDIA
from homeassistant.components.media_player import BrowseError
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from .helpers import config_entry_from_uri

COLLECTIONS = "media-source://collection_image"
LOCAL = "media-source://media_source/local"


async def test_browse_collection(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, tmp_path: Path
) -> None:
    """Browse a collection and open a photo through its original source."""
    hass.config.media_dirs["local"] = str(tmp_path)
    photo_bytes = Path(__file__).with_name("test.png").read_bytes()
    for name in ("summer", "spring"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "photo #1.png").write_bytes(photo_bytes)
        (folder / "track.mp3").touch()

    assert await async_setup_component(hass, "media_source", {})
    entry = config_entry_from_uri([f"{LOCAL}/summer", f"{LOCAL}/spring"])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    root = await media_source.async_browse_media(hass, None)
    assert any(child.media_content_id == COLLECTIONS for child in root.children)
    collections = await media_source.async_browse_media(hass, COLLECTIONS)
    assert collections.title == "Collections"
    [collection] = collections.children
    assert collection.title == entry.title
    assert collection.can_expand
    assert not collection.can_play
    assert collection.thumbnail == "/media/local/summer/photo%20%231.png"
    client = await hass_client()
    response = await client.get(collection.thumbnail)
    assert response.status == HTTPStatus.OK
    assert response.content_type == "image/png"
    assert await response.read() == photo_bytes

    current_image = hass.states.get("image.random_image")
    album = await media_source.async_browse_media(hass, collection.media_content_id)
    assert [photo.media_content_id for photo in album.children] == [
        f"{LOCAL}/summer/photo #1.png",
        f"{LOCAL}/spring/photo #1.png",
    ]
    photo = album.children[0]
    assert photo.can_play
    resolved = await media_source.async_resolve_media(
        hass, photo.media_content_id, None
    )
    assert resolved.path == tmp_path / "summer" / "photo #1.png"
    assert hass.states.get("image.random_image") is current_image

    with pytest.raises(media_source.Unresolvable):
        await media_source.async_resolve_media(hass, collection.media_content_id, None)

    hass.config_entries.async_update_entry(
        entry, options={CONF_MEDIA: entry.options[CONF_MEDIA][::-1]}
    )
    collections = await media_source.async_browse_media(hass, COLLECTIONS)
    [collection] = collections.children
    assert collection.thumbnail == "/media/local/spring/photo%20%231.png"

    (tmp_path / "spring" / "photo #1.png").unlink()
    (tmp_path / "summer" / "photo #1.png").unlink()
    collections = await media_source.async_browse_media(hass, COLLECTIONS)
    [collection] = collections.children
    assert collection.thumbnail is None

    assert await hass.config_entries.async_unload(entry.entry_id)
    collections = await media_source.async_browse_media(hass, COLLECTIONS)
    assert collections.children == []
    with pytest.raises(BrowseError, match="The image collection could not be found"):
        await media_source.async_browse_media(hass, collection.media_content_id)


async def test_collection_cover_uses_selected_thumbnail(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Use a picked photo's thumbnail when its source provides one."""
    hass.config.media_dirs["local"] = str(tmp_path)
    (tmp_path / "first.png").touch()
    (tmp_path / "second.png").touch()

    assert await async_setup_component(hass, "media_source", {})
    entry = config_entry_from_uri(LOCAL)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_MEDIA: [
                {
                    "media_content_id": f"{LOCAL}/first.png",
                    "media_content_type": "image/png",
                    "metadata": {"thumbnail": "/api/test/first-thumbnail"},
                },
                {
                    "media_content_id": f"{LOCAL}/second.png",
                    "media_content_type": "image/png",
                },
            ]
        },
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    collections = await media_source.async_browse_media(hass, COLLECTIONS)
    [collection] = collections.children
    assert collection.thumbnail == "/api/test/first-thumbnail"
