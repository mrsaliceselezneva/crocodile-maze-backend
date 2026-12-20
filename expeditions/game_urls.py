from django.urls import path

from .game_views import GameActionView, GameImageView, GameListView, GameMoveView, GameStateView
from .reward_views import RewardView, SyncView

urlpatterns = [
    path("rewards/", RewardView.as_view(), name="game-rewards"),
    path("rewards/sync/", SyncView.as_view(), name="game-sync"),
    path("", GameListView.as_view(), name="game-list"),
    path("<int:pk>/", GameStateView.as_view(), name="game-state"),
    path("<int:pk>/move/", GameMoveView.as_view(), name="game-move"),
    path("<int:pk>/action/", GameActionView.as_view(), name="game-action"),
    path("<int:pk>/enemy-image/", GameImageView.as_view(), name="game-enemy-image"),
    path("<int:pk>/offer-image/<int:item_id>/", GameImageView.as_view(), name="game-offer-image"),
]
