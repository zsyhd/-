"""Domain exceptions and Telethon v1 error compatibility layer."""

from __future__ import annotations

try:
    from telethon import errors as _telethon_errors

    TelegramFloodWaitError = _telethon_errors.FloodWaitError
    TelegramUserNotParticipantError = _telethon_errors.UserNotParticipantError
    TELETHON_AVAILABLE = True
except ImportError:  # pragma: no cover - used in offline test environments
    TELETHON_AVAILABLE = False

    class TelegramFloodWaitError(Exception):
        """Offline-compatible stand-in matching Telethon's FloodWaitError."""

        def __init__(self, seconds: int, request: object | None = None) -> None:
            self.seconds = int(seconds)
            self.request = request
            super().__init__(
                f"A wait of {self.seconds} seconds is required (FloodWaitError)"
            )

    class TelegramUserNotParticipantError(Exception):
        """Offline-compatible stand-in matching Telethon's UserNotParticipantError."""

        def __init__(self, message: str = "User is not a participant") -> None:
            super().__init__(message)


class ManagerError(Exception):
    """Base error for the membership manager."""


class ConfigError(ManagerError):
    """Raised when required configuration is missing or invalid."""


class AuthorizationError(ManagerError):
    """Raised when a caller is not permitted to use the bot."""


class SelectionError(ManagerError):
    """Raised when user selection input is invalid or ambiguous."""


class ConfirmationError(ManagerError):
    """Raised when a confirmation token is missing, invalid, expired, or reused."""


class OperationInProgressError(ManagerError):
    """Raised when a leave operation is already running."""


class DialogFetchError(ManagerError):
    """Raised when dialogs cannot be retrieved safely from Telegram."""

    def __init__(self, message: str, wait_seconds: int | None = None) -> None:
        self.wait_seconds = wait_seconds
        super().__init__(message)
