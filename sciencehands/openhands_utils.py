import os
from datetime import datetime, timezone

from openhands.sdk.conversation.visualizer import DefaultConversationVisualizer
from openhands.sdk.conversation.visualizer.default import build_event_block
from openhands.sdk.event import MessageEvent
from openhands.sdk.event.base import Event
from rich.console import Console
from rich.text import Text


# Custom visualizer that logs to both console and file
class FileLoggingVisualizer(DefaultConversationVisualizer):
    """Visualizer that logs agent steps to both console and file."""

    def __init__(self, log_file: str, **kwargs):
        super().__init__(**kwargs)
        self.log_file = log_file
        # Append (not truncate): when a cosolver is resumed/restarted (after a
        # crash or `sciencehands stop`) the runner re-creates this visualizer, so
        # opening in "w" would wipe every earlier agent step. Append instead, and
        # mark where each new run begins so the boundary stays readable.
        had_content = os.path.exists(log_file) and os.path.getsize(log_file) > 0
        self.file_console = Console(
            file=open(log_file, "a"), width=120, force_terminal=False
        )
        if had_content:
            self.file_console.rule(
                f"session (re)started {datetime.now(timezone.utc).isoformat(timespec='seconds')}"
            )

    def _create_event_block(self, event: Event):
        # Replace OpenHands' "Message from User" header with "Message from Team" — in
        # ScienceHands user turns are daemon-injected GitHub triggers, not live humans.
        if (
            isinstance(event, MessageEvent)
            and event.llm_message is not None
            and event.llm_message.role == "user"
        ):
            content = event.visualize
            if not content.plain.strip():
                return None
            if self._highlight_patterns:
                content = self._apply_highlighting(content)
            return build_event_block(content, "Message from Team", "gold3")
        return super()._create_event_block(event)

    def on_event(self, event: Event) -> None:
        """Log events to both console and file."""
        # Log to console (default behavior)
        super().on_event(event)

        # Also create the event block and log to file
        output = self._create_event_block(event)
        if output:
            self.file_console.print(output)
