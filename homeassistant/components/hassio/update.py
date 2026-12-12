"""Update platform for Supervisor."""

import logging
import re
from typing import Any, override

from aiohasupervisor import SupervisorConnectionError, SupervisorError
from aiohasupervisor.models import Job
from awesomeversion import AwesomeVersion, AwesomeVersionStrategy

from homeassistant.components.update import (
    UpdateEntity,
    UpdateEntityDescription,
    UpdateEntityFeature,
    UpdateEntityStateAttribute,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event

from .const import (
    ADDONS_COORDINATOR,
    ATTR_VERSION_LATEST,
    DATA_AUTO_UPDATE,
    DOMAIN,
    JOBS_COORDINATOR,
    MAIN_COORDINATOR,
)
from .coordinator import AddonData, HassioMainDataUpdateCoordinator, JobSubscription
from .entity import (
    HassioAddonEntity,
    HassioCoreEntity,
    HassioOSEntity,
    HassioSupervisorEntity,
)
from .update_helper import update_addon, update_core, update_os

_LOGGER = logging.getLogger(__name__)

ENTITY_DESCRIPTION = UpdateEntityDescription(
    translation_key="update",
    key=ATTR_VERSION_LATEST,
)

OS_UPDATE_REBOOT_NOTICE = (
    "A reboot is required after install for the update to take effect."
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Supervisor update based on a config entry."""
    coordinator = hass.data[MAIN_COORDINATOR]

    supervisor_update = SupervisorSupervisorUpdateEntity(
        coordinator=coordinator,
        entity_description=ENTITY_DESCRIPTION,
    )
    # The Supervisor entity comes first: it must handle a coordinator update
    # before the Core entity checks if the Supervisor update finished.
    entities: list[UpdateEntity] = [
        supervisor_update,
        SupervisorCoreUpdateEntity(
            coordinator=coordinator,
            entity_description=ENTITY_DESCRIPTION,
            supervisor_update=supervisor_update,
        ),
    ]

    if coordinator.is_hass_os:
        entities.append(
            SupervisorOSUpdateEntity(
                coordinator=coordinator,
                entity_description=ENTITY_DESCRIPTION,
            )
        )

    addons_coordinator = hass.data[ADDONS_COORDINATOR]
    entities.extend(
        SupervisorAddonUpdateEntity(
            addon=addon,
            coordinator=addons_coordinator,
            entity_description=ENTITY_DESCRIPTION,
        )
        for addon in addons_coordinator.data.addons.values()
    )

    async_add_entities(entities)


class SupervisorAddonUpdateEntity(HassioAddonEntity, UpdateEntity):
    """Update entity to handle updates for the Supervisor add-ons.

    The ``addon_manager_update`` job emits a ``done=True`` WS event as soon as
    Supervisor finishes the container work, a few milliseconds before the
    ``/store/addons/<slug>/update`` HTTP call returns. If we clear
    ``_attr_in_progress`` on that event while the coordinator data still
    carries the pre-update version, the UI briefly flips back to
    "Update available" before ``async_install`` can refresh. ``_update_ongoing``
    survives both the WS done event and the base ``UpdateEntity`` reset, so
    the installing state remains until the coordinator confirms a new
    ``installed_version``.
    """

    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.BACKUP
        | UpdateEntityFeature.RELEASE_NOTES
        | UpdateEntityFeature.PROGRESS
    )
    _update_ongoing: bool = False
    _version_before_update: str | None = None

    @property
    def _addon_data(self) -> AddonData:
        """Return the add-on data."""
        return self.coordinator.data.addons[self._addon_slug]

    @property
    @override
    def auto_update(self) -> bool:
        """Return true if auto-update is enabled for the add-on."""
        return self._addon_data.auto_update

    @property
    @override
    def title(self) -> str | None:
        """Return the title of the update."""
        return self._addon_data.addon.name

    @property
    @override
    def latest_version(self) -> str | None:
        """Latest version available for install."""
        return self._addon_data.addon.version_latest

    @property
    @override
    def installed_version(self) -> str | None:
        """Version installed and in use."""
        return self._addon_data.addon.version

    @property
    @override
    def in_progress(self) -> bool | None:
        """Return combined progress from the update job and refresh phase."""
        if self._update_ongoing:
            return True
        return self._attr_in_progress

    @property
    @override
    def entity_picture(self) -> str | None:
        """Return the icon of the add-on if any."""
        if not self.available:
            return None
        if self._addon_data.addon.icon:
            return f"/api/hassio/addons/{self._addon_slug}/icon"
        return None

    @override
    async def async_release_notes(self) -> str | None:
        """Return the release notes for the update."""
        if (
            changelog := await self.coordinator.get_changelog(self._addon_slug)
        ) is None:
            return None

        if self.latest_version is None or self.installed_version is None:
            return changelog

        regex_pattern = re.compile(
            rf"^#* {re.escape(self.latest_version)}\n"
            rf"(?:^(?!#* {re.escape(self.installed_version)}).*\n)*",
            re.MULTILINE,
        )
        match = regex_pattern.search(changelog)
        return match.group(0) if match else changelog

    @override
    async def async_install(
        self,
        version: str | None = None,
        backup: bool = False,
        **kwargs: Any,
    ) -> None:
        """Install an update."""
        self._version_before_update = self.installed_version
        self._update_ongoing = True
        self._attr_in_progress = True
        self.async_write_ha_state()
        try:
            await update_addon(
                self.hass, self._addon_slug, backup, self.title, self.installed_version
            )
        except HomeAssistantError:
            self._update_ongoing = False
            self._version_before_update = None
            self._attr_in_progress = False
            self._attr_update_percentage = None
            self.async_write_ha_state()
            raise
        await self.coordinator.async_refresh()

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        """Clear the ongoing flag once the installed version has changed."""
        if (
            self._update_ongoing
            and self.installed_version != self._version_before_update
        ):
            self._update_ongoing = False
            self._version_before_update = None
        super()._handle_coordinator_update()

    @callback
    def _update_job_changed(self, job: Job) -> None:
        """Process update for this entity's update job."""
        if job.done is False:
            self._attr_in_progress = True
            self._attr_update_percentage = job.progress
        else:
            self._attr_in_progress = False
            self._attr_update_percentage = None
        self.async_write_ha_state()

    @override
    async def async_added_to_hass(self) -> None:
        """Subscribe to progress updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.hass.data[JOBS_COORDINATOR].subscribe(
                JobSubscription(
                    self._update_job_changed,
                    name="addon_manager_update",
                    reference=self._addon_slug,
                )
            )
        )


class SupervisorOSUpdateEntity(HassioOSEntity, UpdateEntity):
    """Update entity to handle updates for the Home Assistant Operating System."""

    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.SPECIFIC_VERSION
        | UpdateEntityFeature.BACKUP
        | UpdateEntityFeature.RELEASE_NOTES
    )
    _attr_title = "Home Assistant Operating System"

    @property
    @override
    def latest_version(self) -> str | None:
        """Return the latest version."""
        assert self.coordinator.data.os is not None
        return self.coordinator.data.os.version_latest

    @property
    @override
    def installed_version(self) -> str | None:
        """Return the installed version."""
        assert self.coordinator.data.os is not None
        return (
            self.coordinator.data.os.version_pending or self.coordinator.data.os.version
        )

    @property
    @override
    def entity_picture(self) -> str | None:
        """Return the icon of the entity."""
        return "/api/brands/integration/homeassistant/icon.png?placeholder=no"

    @property
    @override
    def release_url(self) -> str | None:
        """URL to the full release notes of the latest version available."""
        version = AwesomeVersion(self.latest_version)
        if version.dev or version.strategy == AwesomeVersionStrategy.UNKNOWN:
            return "https://github.com/home-assistant/operating-system/commits/dev"
        return (
            f"https://github.com/home-assistant/operating-system/releases/tag/{version}"
        )

    @override
    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Install an update."""
        await update_os(self.hass, version, backup)
        await self.coordinator.async_refresh()

    @override
    async def async_release_notes(self) -> str | None:
        """Return reboot notice as an ha-alert box."""
        return f"<ha-alert alert-type='info'>{OS_UPDATE_REBOOT_NOTICE}</ha-alert>\n"


class SupervisorSupervisorUpdateEntity(HassioSupervisorEntity, UpdateEntity):
    """Update entity to handle updates for the Home Assistant Supervisor.

    The Supervisor update API blocks for the entire container download, then
    Supervisor restarts itself. The base UpdateEntity always resets
    ``_attr_in_progress`` after ``async_install`` returns, but at that point the
    restart is still ongoing. ``_update_ongoing`` survives that reset so the UI
    keeps showing the installing state until the coordinator refreshes with the
    new version after Supervisor comes back.
    """

    _attr_supported_features = (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
    )
    _attr_title = "Home Assistant Supervisor"
    _update_ongoing: bool = False
    _version_before_update: str | None = None

    @property
    @override
    def in_progress(self) -> bool | None:
        """Return combined progress from the update job and restart phase."""
        if self._update_ongoing:
            return True
        return self._attr_in_progress

    @property
    @override
    def latest_version(self) -> str | None:
        """Return the latest version."""
        return self.coordinator.data.supervisor.version_latest

    @property
    @override
    def installed_version(self) -> str:
        """Return the installed version."""
        return self.coordinator.data.supervisor.version

    @property
    @override
    def auto_update(self) -> bool:
        """Return true if auto-update is enabled for supervisor."""
        return self.coordinator.data.supervisor.auto_update

    @property
    @override
    def release_url(self) -> str | None:
        """URL to the full release notes of the latest version available."""
        version = AwesomeVersion(self.latest_version)
        if version.dev or version.strategy == AwesomeVersionStrategy.UNKNOWN:
            return "https://github.com/home-assistant/supervisor/commits/main"
        return f"https://github.com/home-assistant/supervisor/releases/tag/{version}"

    @property
    @override
    def entity_picture(self) -> str | None:
        """Return the icon of the entity."""
        return "/api/brands/integration/hassio/icon.png?placeholder=no"

    @override
    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Install an update."""
        self._version_before_update = self.installed_version
        self._update_ongoing = True
        self._attr_in_progress = True
        self.async_write_ha_state()
        try:
            await self.coordinator.supervisor_client.supervisor.update()
        except SupervisorError as err:
            self._update_ongoing = False
            self._version_before_update = None
            self._attr_in_progress = False
            self.async_write_ha_state()
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="supervisor_update_error",
                translation_placeholders={"error": str(err)},
            ) from err

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        """Clear the ongoing flag once the installed version has changed."""
        if (
            self._update_ongoing
            and self.installed_version != self._version_before_update
        ):
            self._update_ongoing = False
            self._version_before_update = None
        super()._handle_coordinator_update()

    @callback
    def _update_job_changed(self, job: Job) -> None:
        """Process update for this entity's update job."""
        if job.done is False:
            # Also covers updates not initiated via async_install (CLI,
            # Supervisor self-update): capture the baseline so the installing
            # state survives the Supervisor restart phase.
            if not self._update_ongoing:
                self._version_before_update = self.installed_version
                self._update_ongoing = True
            self._attr_in_progress = True
            self._attr_update_percentage = job.progress
        else:
            self._attr_in_progress = False
            self._attr_update_percentage = None
        self.async_write_ha_state()

    @override
    async def async_added_to_hass(self) -> None:
        """Subscribe to progress updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.hass.data[JOBS_COORDINATOR].subscribe(
                JobSubscription(self._update_job_changed, name="supervisor_update")
            )
        )


class SupervisorCoreUpdateEntity(HassioCoreEntity, UpdateEntity):
    """Update entity to handle updates for Home Assistant Core.

    Supervisor rejects a Core update while it updates itself, and it cannot
    be reached while it restarts. An install requested in that time is kept in
    ``_queued_install`` and starts when the coordinator has fresh data from the
    restarted Supervisor. The queue is in memory only.
    """

    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.SPECIFIC_VERSION
        | UpdateEntityFeature.BACKUP
        | UpdateEntityFeature.PROGRESS
    )
    _attr_title = "Home Assistant Core"
    _unsub_skipped_version: CALLBACK_TYPE | None = None
    # The version and backup arguments of the install that waits for Supervisor
    _queued_install: tuple[str | None, bool] | None = None

    def __init__(
        self,
        coordinator: HassioMainDataUpdateCoordinator,
        entity_description: UpdateEntityDescription,
        supervisor_update: SupervisorSupervisorUpdateEntity,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator, entity_description)
        self._supervisor_update = supervisor_update

    @property
    def _supervisor_busy(self) -> bool:
        """Return if Supervisor updates itself or cannot be reached."""
        return (
            self._supervisor_update.in_progress is True
            or not self.coordinator.last_update_success
        )

    @property
    @override
    def in_progress(self) -> bool | None:
        """Return if an install runs or waits for Supervisor."""
        if self._queued_install is not None:
            return True
        return self._attr_in_progress

    @property
    @override
    def latest_version(self) -> str | None:
        """Return the latest version."""
        return self.coordinator.data.core.version_latest

    @property
    @override
    def installed_version(self) -> str | None:
        """Return the installed version."""
        return self.coordinator.data.core.version

    @property
    @override
    def entity_picture(self) -> str | None:
        """Return the icon of the entity."""
        return "/api/brands/integration/homeassistant/icon.png?placeholder=no"

    @property
    @override
    def release_url(self) -> str | None:
        """URL to the full release notes of the latest version available."""
        version = AwesomeVersion(self.latest_version)
        if version.dev:
            return "https://github.com/home-assistant/core/commits/dev"
        subdomain = "rc" if version.beta else "www"
        return f"https://{subdomain}.home-assistant.io/latest-release-notes/"

    @override
    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Install an update."""
        if self._supervisor_busy:
            self._queued_install = (version, backup)
            self.async_write_ha_state()
            return
        self._attr_in_progress = True
        self.async_write_ha_state()
        try:
            await update_core(self.hass, version, backup)
        except HomeAssistantError as err:
            if not isinstance(err.__cause__, SupervisorConnectionError):
                raise
            # Supervisor restarts and the coordinator did not notice it yet.
            # The update request comes after the backup, so that is done.
            self._queued_install = (version, False)

    async def _async_install_queued(self, version: str | None, backup: bool) -> None:
        """Run the install that waited for Supervisor."""
        try:
            await self.async_install_with_progress(version, backup)
        except HomeAssistantError as err:
            _LOGGER.error("Queued update of Home Assistant Core failed: %s", err)

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        """Start the queued install once Supervisor is back."""
        if self._queued_install is not None and not self._supervisor_busy:
            version, backup = self._queued_install
            self._queued_install = None
            self.coordinator.config_entry.async_create_task(
                self.hass, self._async_install_queued(version, backup)
            )
        super()._handle_coordinator_update()

    @callback
    def _update_job_changed(self, job: Job) -> None:
        """Process update for this entity's update job."""
        if job.done is False:
            self._attr_in_progress = True
            self._attr_update_percentage = job.progress
        else:
            self._attr_in_progress = False
            self._attr_update_percentage = None
        self.async_write_ha_state()

    @override
    async def async_added_to_hass(self) -> None:
        """Subscribe to progress updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.hass.data[JOBS_COORDINATOR].subscribe(
                JobSubscription(
                    self._update_job_changed, name="home_assistant_core_update"
                )
            )
        )
        self._async_track_skipped_version()
        self.async_on_remove(self._async_untrack_skipped_version)

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Follow the renamed entity with the skipped version listener."""
        super().async_entity_id_changed(old_entity_id)
        self._async_untrack_skipped_version()
        self._async_track_skipped_version()

    @callback
    def _async_track_skipped_version(self) -> None:
        """Listen to this entity's own state for skipped versions."""
        self._unsub_skipped_version = async_track_state_change_event(
            self.hass, self.entity_id, self._skipped_version_changed
        )

    @callback
    def _async_untrack_skipped_version(self) -> None:
        """Stop listening for skipped versions."""
        if self._unsub_skipped_version is not None:
            self._unsub_skipped_version()
            self._unsub_skipped_version = None

    @callback
    def _skipped_version_changed(self, event: Event[EventStateChangedData]) -> None:
        """Keep the skip list of automatic updates in line with this entity."""
        if (new_state := event.data["new_state"]) is None:
            return

        auto_update = self.hass.data[DATA_AUTO_UPDATE]
        if (
            skipped_version := new_state.attributes.get(
                UpdateEntityStateAttribute.SKIPPED_VERSION
            )
        ) is not None:
            auto_update.async_skip_version(skipped_version)
            return

        if (old_state := event.data["old_state"]) is None or (
            previously_skipped := old_state.attributes.get(
                UpdateEntityStateAttribute.SKIPPED_VERSION
            )
        ) is None:
            return

        # This entity also forgets a skip once a newer version is offered or
        # the skipped one got installed. Only a skip cleared while that
        # version is still the pending update is the user changing their mind.
        if (
            new_state.attributes.get(UpdateEntityStateAttribute.LATEST_VERSION)
            == previously_skipped
            and new_state.attributes.get(UpdateEntityStateAttribute.INSTALLED_VERSION)
            != previously_skipped
        ):
            auto_update.async_unskip_version(previously_skipped)
