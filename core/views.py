from django.db import DatabaseError
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe
from drf_spectacular.utils import extend_schema
from rest_framework.decorators import api_view
from rest_framework.response import Response

from users.models import Role, User

from .serializers import GameInfoSerializer


@require_safe
@never_cache
def ready(request):
    """Проверка рабочей БД и первого администратора без выдачи данных наружу."""
    try:
        available = User.objects.filter(is_active=True, role__code=Role.Code.ADMIN).exists()
    except DatabaseError:
        available = False
    return JsonResponse({"ready": available}, status=200 if available else 503)


def home(request):
    return JsonResponse(
        {"message": "Crocodile Maze backend работает"},
        json_dumps_params={"ensure_ascii": False},
    )


@extend_schema(
    summary="Информация об игре",
    description="Возвращает основную информацию об игре Crocodile Maze",
    responses=GameInfoSerializer,
)
@api_view(["GET"])
def game_info(request):
    return Response({
        "name": "Лабиринт Крокодила",
        "message": "API работает"
    })
