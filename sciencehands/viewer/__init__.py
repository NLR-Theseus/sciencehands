"""Read-only viewer for the prompts sent to ScienceHands agents.

Reconstructs each agent session's turns from the persisted OpenHands
conversation event store under ``~/.sciencehands_runs/<session_id>/`` and serves
them over a localhost-only web UI. Nothing here writes to a session.
"""

from sciencehands.viewer.event_reader import (
    SessionSummary,
    Turn,
    discover_sessions,
    load_session_detail,
)

__all__ = [
    "SessionSummary",
    "Turn",
    "discover_sessions",
    "load_session_detail",
]
