"""Decision-point trajectory-forking benchmark framework.

Core IR, transforms, grading, and provider backends are domain-agnostic.
Domain adapters (starting with `dominion`) map game/agent archives into
canonical decision cases, normalize model actions, and render clean-state views.
"""

from .ir import (
    CASE_SCHEMA_VERSION,
    DecisionCase,
    FileRef,
    Message,
    ObservedAction,
    Rubric,
    RubricEntry,
    ToolCall,
    ToolResult,
    load_case,
    save_case,
    validate_case,
)

__all__ = [
    "CASE_SCHEMA_VERSION",
    "DecisionCase",
    "FileRef",
    "Message",
    "ObservedAction",
    "Rubric",
    "RubricEntry",
    "ToolCall",
    "ToolResult",
    "load_case",
    "save_case",
    "validate_case",
]
