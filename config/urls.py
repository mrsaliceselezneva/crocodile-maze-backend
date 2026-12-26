from django.conf import settings
from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularSwaggerView,
)
from rest_framework.routers import SimpleRouter

from catalog.views import ItemViewSet, MonsterViewSet
from expeditions.group_views import GroupViewSet
from inventory.views import CompanionImageView, CompanionTransferView, DiscardView, InventoryImageView, InventoryView, MoveView
from maze.views import MazeViewSet
from posts.views import PostDetailView, PostsView, ReadPostsView, UnreadPostsView
from users.management_views import UserManagementViewSet

admin_api = SimpleRouter(use_regex_path=False)
admin_api.register("groups", GroupViewSet, basename="admin-group")
admin_api.register("mazes", MazeViewSet, basename="admin-maze")
admin_api.register("users", UserManagementViewSet, basename="admin-user")
admin_api.register("items", ItemViewSet, basename="admin-item")
admin_api.register("monsters", MonsterViewSet, basename="admin-monster")

urlpatterns = [
    path("", include("core.urls")),
    path("api/auth/", include("users.urls")),
    path("api/posts/", PostsView.as_view(), name="posts"),
    path("api/posts/unread/", UnreadPostsView.as_view(), name="posts-unread"),
    path("api/posts/read/", ReadPostsView.as_view(), name="posts-read"),
    path("api/posts/<int:pk>/", PostDetailView.as_view(), name="post-detail"),
    path("api/inventory/", InventoryView.as_view(), name="inventory"),
    path("api/inventory/move/", MoveView.as_view(), name="inventory-move"),
    path("api/inventory/discard/", DiscardView.as_view(), name="inventory-discard"),
    path("api/inventory/companion/", CompanionTransferView.as_view(), name="inventory-companion"),
    path("api/inventory/companion/<int:pk>/image/", CompanionImageView.as_view(), name="companion-image"),
    path("api/inventory/<int:pk>/image/", InventoryImageView.as_view(), name="inventory-image"),
    path("api/game/", include("expeditions.game_urls")),
    path("api/admin/", include(admin_api.urls)),
]

if settings.ENABLE_INTERNAL_TOOLS:
    urlpatterns += [
        path("admin/", admin.site.urls),
        path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
        path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    ]
