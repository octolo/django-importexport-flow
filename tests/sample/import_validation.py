"""Custom field processes used by the validation demonstration import."""

from django.core.exceptions import ValidationError


def lowercase_slug(value: str) -> str:
    """Return a lowercase identifier without changing its separators."""
    return value.lower()


def validate_available_slug(value: str) -> None:
    """Reject identifiers reserved by the sample application.

    Raises:
        ValidationError: If the identifier is reserved.
    """
    if value.casefold() in {"admin", "reserved"}:
        raise ValidationError("This identifier is reserved by the sample application.")
