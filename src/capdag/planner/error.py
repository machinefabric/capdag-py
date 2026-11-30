"""Planner error types matching Rust's PlannerError enum."""

from __future__ import annotations


class PlannerError(Exception):
    """Base class for all planner errors."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class InvalidInputError(PlannerError):
    """Invalid input provided to the planner."""
    pass


class InternalError(PlannerError):
    """Internal planner logic error — indicates a bug."""
    pass


class NotFoundError(PlannerError):
    """Requested resource not found."""
    pass


class FabricRegistryError(PlannerError):
    """Error from the capability registry."""
    pass


class ExecutionError(PlannerError):
    """Error during plan execution."""
    pass


class InvalidPathError(PlannerError):
    """Invalid capability chain path."""
    pass


class SourceNotAFileTypeError(PlannerError):
    """A plan was asked to begin on content that is no file type, a media
    definition that lists no file extensions. Names the source."""

    def __init__(self, source) -> None:
        self.source = source
        super().__init__(
            f"'{source}' is not a file type: a plan begins on a media type that lists file extensions"
        )
