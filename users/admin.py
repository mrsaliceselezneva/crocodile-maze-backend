from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.http import HttpRequest

from .models import User, UserAvatar


class UserAvatarInline(admin.StackedInline):
    model = UserAvatar
    extra = 0
    can_delete = False
    readonly_fields = (
        "dice_type",
        "color",
        "eyewear",
        "facial_hair",
        "headwear",
        "frame",
        "follow_cursor",
        "idle_animation",
    )

    def has_add_permission(self, request: HttpRequest, obj: User | None = None) -> bool:
        return False


@admin.register(User)
class MazeUserAdmin(UserAdmin):
    inlines = (UserAvatarInline,)

    def get_fieldsets(self, request: HttpRequest, obj: User | None = None) -> tuple:
        return (
            *super().get_fieldsets(request, obj),
            ("Роль в Crocodile Maze", {"fields": ("role",)}),
        )
