from django.urls import path

from .game_views import GameActionView, GameImageView, GameListView, GameMoveView, GameStartView, GameStateView, SquadView
from .invitations_views import InvitationAnswerView, InvitationListView
from .reward_views import RewardView
from .stats_views import StudentStatsView

urlpatterns = [
    path("invitations/", InvitationListView.as_view(), name="game-invitations"),
    path("invitations/<int:pk>/", InvitationAnswerView.as_view(), name="game-invitation-answer"),
    path("rewards/", RewardView.as_view(), name="game-rewards"),
    path("stats/", StudentStatsView.as_view(), name="game-stats"),
    path("", GameListView.as_view(), name="game-list"),
    path("<int:pk>/", GameStateView.as_view(), name="game-state"),
    path("<int:pk>/start/", GameStartView.as_view(), name="game-start"),
    path("<int:pk>/move/", GameMoveView.as_view(), name="game-move"),
    path("<int:pk>/action/", GameActionView.as_view(), name="game-action"),
    path("<int:pk>/squad/", SquadView.as_view(), name="game-squad"),
    path("<int:pk>/enemy-image/", GameImageView.as_view(), name="game-enemy-image"),
    path("<int:pk>/offer-image/<int:item_id>/", GameImageView.as_view(), name="game-offer-image"),
]
