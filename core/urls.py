from django.urls import path

from .views import game_info, home, ready

urlpatterns = [
    path("api/health/", home, name="health"),
    path("api/ready/", ready, name="ready"),
    path("api/game-info/", game_info),
]
