from django.urls import path

from .game_views import GameListView, GameMoveView, GameStateView
from .reward_views import RewardView, SyncView

urlpatterns = [
    path("rewards/", RewardView.as_view(), name="game-rewards"),
    path("rewards/sync/", SyncView.as_view(), name="game-sync"),
    path("", GameListView.as_view(), name="game-list"),
    path("<int:pk>/", GameStateView.as_view(), name="game-state"),
    path("<int:pk>/move/", GameMoveView.as_view(), name="game-move"),
]
