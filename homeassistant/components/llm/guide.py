"""Guides that an LLM reads when it needs them."""

from dataclasses import dataclass
from pathlib import Path
from typing import override

import probatio

from homeassistant.core import HomeAssistant
from homeassistant.helpers.llm import (
    LLMContext,
    Tool,
    ToolAnnotations,
    ToolInput,
    ToolResult,
)

from .const import DOMAIN


@dataclass(slots=True, frozen=True)
class LLMGuide:
    """A guide on a topic, contributed by a platform.

    The description tells the LLM when to read the guide. The path is the
    Markdown file with the content.
    """

    topic: str
    description: str
    path: Path


class GetGuideTool(Tool):
    """Tool for getting the guide on a topic."""

    name = "llm__get_guide"
    title = "Get guide"
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN

    def __init__(self, guides: list[LLMGuide]) -> None:
        """Init the class."""
        self._guides = {guide.topic: guide for guide in guides}
        topics = "\n".join(
            f"- {guide.topic}: {guide.description}" for guide in self._guides.values()
        )
        self.description = (
            "Get the guide on a topic: how the configuration is built, the rules "
            "to follow, and examples. Read the guide on a topic before you create "
            f"or change something of that kind. The topics are:\n{topics}"
        )
        self.parameters = probatio.Schema(
            {probatio.Required("topic"): probatio.In(list(self._guides))}
        )

    @override
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: ToolInput,
        llm_context: LLMContext,
    ) -> ToolResult:
        """Return the guide on the topic."""
        topic: str = self.parameters(tool_input.tool_args)["topic"]
        guide = await hass.async_add_executor_job(
            self._guides[topic].path.read_text, "utf-8"
        )
        return ToolResult(data={"topic": topic, "guide": guide})
