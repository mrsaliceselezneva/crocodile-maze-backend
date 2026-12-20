from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularSwaggerView,
)
from rest_framework.routers import SimpleRouter

from catalog.views import ItemViewSet, MonsterViewSet
from users.management_views import UserManagementViewSet

admin_api = SimpleRouter(use_regex_path=False)
admin_api.register("users", UserManagementViewSet, basename="admin-user")
admin_api.register("items", ItemViewSet, basename="admin-item")
admin_api.register("monsters", MonsterViewSet, basename="admin-monster")

urlpatterns = [
    path("admin/", admin.site.urls),
    path(
        "api/docs/",
        SpectacularSwaggerView.as_view(url_name="schema"),
        name="swagger-ui",
    ),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("", include("core.urls")),
    path("api/auth/", include("users.urls")),
    path("api/admin/", include(admin_api.urls)),
]
