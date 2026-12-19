from typing import cast

from drf_spectacular.contrib.rest_framework_simplejwt import SimpleJWTScheme
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.request import Request
from rest_framework_simplejwt.authentication import AuthUser, JWTAuthentication
from rest_framework_simplejwt.tokens import Token

from .models import User


def check_session_version(user: User, token: Token) -> None:
    # Токены, выпущенные до миграции, действуют до первой блокировки или смены пароля.
    if token.get("session_version", 0) != user.session_version:
        raise AuthenticationFailed("Сеанс завершён. Войди снова.")


class SessionJWTAuthentication(JWTAuthentication):
    def authenticate(self, request: Request) -> tuple[AuthUser, Token] | None:
        result: tuple[AuthUser, Token] | None = super().authenticate(request)
        if result:
            user, token = result
            check_session_version(cast(User, user), token)
        return result


class SessionJWTScheme(SimpleJWTScheme):
    target_class = "users.authentication.SessionJWTAuthentication"
