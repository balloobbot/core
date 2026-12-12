"""Update helpers for Supervisor."""

import asyncio
import logging

from aiohasupervisor import SupervisorConnectionError, SupervisorError
from aiohasupervisor.models import (
    HomeAssistantUpdateOptions,
    OSUpdate,
    StoreAddonUpdate,
)

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .const import JOBS_COORDINATOR, MAIN_COORDINATOR
from .handler import get_supervisor_client

_LOGGER = logging.getLogger(__name__)

# How long a Core update waits for Supervisor, in seconds
SUPERVISOR_READY_TIMEOUT = 300

_SUPERVISOR_UPDATE_JOB = "supervisor_update"


async def update_addon(
    hass: HomeAssistant,
    addon: str,
    backup: bool,
    addon_name: str | None,
    installed_version: str | None,
) -> None:
    """Update an addon.

    Optionally make a backup before updating.
    """
    client = get_supervisor_client(hass)

    if backup:
        from .backup import backup_addon_before_update  # noqa: PLC0415

        await backup_addon_before_update(hass, addon, addon_name, installed_version)

    try:
        await client.store.update_addon(addon, StoreAddonUpdate(backup=False))
    except SupervisorError as err:
        raise HomeAssistantError(
            f"Error updating {addon_name or addon}: {err}"
        ) from err


async def _async_wait_for_supervisor(
    hass: HomeAssistant, *, restarting: bool = False
) -> None:
    """Wait until Supervisor can take a Core update.

    Supervisor rejects a Core update while its own update is pending, and it
    cannot be reached while it restarts. With automatic Supervisor updates on,
    a pending update installs right away, so the wait is short. The wait ends
    when the coordinator has data from a Supervisor without a pending update,
    or after SUPERVISOR_READY_TIMEOUT. After the timeout, the update request
    reports what is wrong.

    Set restarting when a request just failed to reach Supervisor. The wait
    then needs fresh coordinator data, because the current data is stale.
    """
    if (coordinator := hass.data.get(MAIN_COORDINATOR)) is None or (
        jobs_coordinator := hass.data.get(JOBS_COORDINATOR)
    ) is None:
        return

    def supervisor_busy() -> bool:
        supervisor = coordinator.data.supervisor
        return (
            not coordinator.last_update_success
            or (supervisor.update_available and supervisor.auto_update)
            or any(
                job.name == _SUPERVISOR_UPDATE_JOB and job.done is False
                for job in jobs_coordinator.current_jobs
            )
        )

    if not restarting and not supervisor_busy():
        return

    ready = asyncio.Event()

    @callback
    def check_ready() -> None:
        if not supervisor_busy():
            ready.set()

    unsub = coordinator.async_add_listener(check_ready)
    try:
        async with asyncio.timeout(SUPERVISOR_READY_TIMEOUT):
            await ready.wait()
    except TimeoutError:
        _LOGGER.warning(
            "Supervisor is not ready after %s seconds, "
            "updating Home Assistant Core anyway",
            SUPERVISOR_READY_TIMEOUT,
        )
    finally:
        unsub()


async def update_core(hass: HomeAssistant, version: str | None, backup: bool) -> None:
    """Update core.

    Wait until Supervisor finished its own update. Optionally make a backup
    before updating.
    """
    client = get_supervisor_client(hass)
    options = HomeAssistantUpdateOptions(version=version, backup=False)

    await _async_wait_for_supervisor(hass)

    if backup:
        from .backup import backup_core_before_update  # noqa: PLC0415

        await backup_core_before_update(hass)

    try:
        try:
            await client.homeassistant.update(options)
        except SupervisorConnectionError:
            # Supervisor restarts and the coordinator did not notice it yet
            await _async_wait_for_supervisor(hass, restarting=True)
            await client.homeassistant.update(options)
    except SupervisorError as err:
        raise HomeAssistantError(f"Error updating Home Assistant Core: {err}") from err


async def update_os(hass: HomeAssistant, version: str | None, backup: bool) -> None:
    """Update OS.

    Optionally make a core backup before updating.
    """
    client = get_supervisor_client(hass)

    if backup:
        from .backup import backup_core_before_update  # noqa: PLC0415

        await backup_core_before_update(hass)

    try:
        await client.os.update(OSUpdate(version=version))
    except SupervisorError as err:
        raise HomeAssistantError(
            f"Error updating Home Assistant Operating System: {err}"
        ) from err
