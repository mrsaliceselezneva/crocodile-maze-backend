from django.urls import path

from .views import (
    approve_registration_request,
    avatar_settings,
    csrf_cookie_view,
    current_user,
    login_view,
    logout_view,
    refresh_view,
    register_view,
    registration_request_list,
)

urlpatterns = [
    path("me/", current_user, name="current-user"),
    path("me/avatar-settings/", avatar_settings, name="avatar-settings"),
    path("login/", login_view, name="login"),
    path("refresh/", refresh_view, name="refresh"),
    path("csrf/", csrf_cookie_view, name="csrf-cookie"),
    path("logout/", logout_view, name="logout"),
    path("register/", register_view, name="register"),
    path("registration-requests/", registration_request_list, name="registration-request-list"),
    path(
        "registration-requests/<int:user_id>/approve/",
        approve_registration_request,
        name="approve-registration-request",
    ),
]
