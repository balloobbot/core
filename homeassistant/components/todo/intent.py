"""Intents for the todo integration."""

from typing import cast, override

import probatio

from homeassistant.const import TargetKey
from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent

from .const import (
    DATA_COMPONENT,
    DOMAIN,
    TodoItemStatus,
    TodoService,
    TodoServiceArgument,
)

INTENT_LIST_ADD_ITEM = "HassListAddItem"
INTENT_LIST_COMPLETE_ITEM = "HassListCompleteItem"
INTENT_LIST_REMOVE_ITEM = "HassListRemoveItem"


async def async_setup_intents(hass: HomeAssistant) -> None:
    """Set up the todo intent handlers."""
    intent.async_register(hass, ListAddItemIntentHandler())
    intent.async_register(hass, ListCompleteItemIntentHandler())
    intent.async_register(hass, ListRemoveItemIntentHandler())


class ListBaseIntentHandler(intent.IntentHandler):
    """Base class for to-do intent handlers."""

    slot_schema = {
        probatio.Required("item"): intent.non_empty_string,
        probatio.Required("name"): intent.non_empty_string,
    }
    platforms = {DOMAIN}

    service: TodoService

    @override
    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        """Handle the intent."""
        hass = intent_obj.hass

        slots = self.async_validate_slots(intent_obj.slots)
        item = slots["item"]["value"].strip()
        list_name = slots["name"]["value"]

        # Find matching list
        match_constraints = intent.MatchTargetsConstraints(
            name=list_name, domains=[DOMAIN], assistant=intent_obj.assistant
        )
        match_result = intent.async_match_targets(hass, match_constraints)
        if not match_result.is_match:
            raise intent.MatchFailedError(
                result=match_result, constraints=match_constraints
            )

        entity_id = match_result.states[0].entity_id
        if hass.data[DATA_COMPONENT].get_entity(entity_id) is None:
            raise intent.IntentHandleError(
                f"No to-do list: {list_name}", "list_not_found"
            )

        target: dict[str, str] = {TargetKey.ENTITY_ID: entity_id}
        if self.service == TodoService.ADD_ITEM:
            data: dict[str, str] = {
                TodoServiceArgument.ITEM: item[:1].upper() + item[1:]
            }
        else:
            # Voice matches summaries case-insensitively. The services match exactly.
            result = await hass.services.async_call(
                DOMAIN,
                TodoService.GET_ITEMS,
                {TodoServiceArgument.STATUS: TodoItemStatus.NEEDS_ACTION}
                if self.service == TodoService.UPDATE_ITEM
                else None,
                target=target,
                context=intent_obj.context,
                blocking=True,
                return_response=True,
            )
            uid = None
            for candidate in cast(dict, result)[entity_id]["items"]:
                if (
                    item == candidate.get("uid")
                    or item.casefold() == candidate.get("summary", "").casefold()
                ):
                    uid = candidate.get("uid")
                    break
            if not uid:
                raise intent.IntentHandleError(
                    f"Item '{item}' not found on list", "item_not_found"
                )
            data = {TodoServiceArgument.ITEM: uid}
            if self.service == TodoService.UPDATE_ITEM:
                data[TodoServiceArgument.STATUS] = TodoItemStatus.COMPLETED

        await hass.services.async_call(
            DOMAIN,
            self.service,
            data,
            target=target,
            context=intent_obj.context,
            blocking=True,
        )

        # Build intent response
        response: intent.IntentResponse = intent_obj.create_response()
        response.async_set_results(
            [
                intent.IntentResponseTarget(
                    type=intent.IntentResponseTargetType.ENTITY,
                    name=list_name,
                    id=entity_id,
                )
            ]
        )
        return response


class ListAddItemIntentHandler(ListBaseIntentHandler):
    """Handle ListAddItem intents."""

    intent_type = INTENT_LIST_ADD_ITEM
    description = "Add item to a todo list"
    service = TodoService.ADD_ITEM


class ListCompleteItemIntentHandler(ListBaseIntentHandler):
    """Handle ListCompleteItem intents."""

    intent_type = INTENT_LIST_COMPLETE_ITEM
    description = "Complete item on a todo list"
    service = TodoService.UPDATE_ITEM


class ListRemoveItemIntentHandler(ListBaseIntentHandler):
    """Handle LisRemoveItemIntent intents."""

    intent_type = INTENT_LIST_REMOVE_ITEM
    description = "Remove one or more items from a todo list"
    service = TodoService.REMOVE_ITEM
