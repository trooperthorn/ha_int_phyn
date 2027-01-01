from typing import TypeGuard

from aiophyn.errors import AuthenticationError
from botocore.exceptions import ClientError
from homeassistant import exceptions as ha_exc

#: Sign-in service answers that only the user can fix.
LOGIN_REJECTED_CODES = frozenset({
    "NotAuthorizedException",
    "PasswordResetRequiredException",
    "UserNotConfirmedException",
    "UserNotFoundException",
})


def is_login_rejected(error: object) -> TypeGuard[AuthenticationError]:
    """Return True when the sign-in service rejected the username or password.

    aiophyn raises ``AuthenticationError`` for any error answer from the
    sign-in service, throttling included, and also when the API refuses a
    request twice with a login it renewed in between. Only a rejected login is
    worth prompting for; the rest can pass on their own.
    """
    if not isinstance(error, AuthenticationError):
        return False
    cause = error.__cause__
    return (
        isinstance(cause, ClientError)
        and cause.response["Error"]["Code"] in LOGIN_REJECTED_CODES
    )


class HaCannotConnect(ha_exc.HomeAssistantError):
    """Error to indicate we cannot connect."""
class HaAuthError(ha_exc.HomeAssistantError):
    """Error to indicate authentication failure."""
class HaAlreadyConfigured(ha_exc.HomeAssistantError):
    """Error to indicate that the account is already configured"""
