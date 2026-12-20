from django.db import transaction
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.management_api import ACCESS_ERRORS, INVALID
from users.authentication import SessionJWTAuthentication
from users.models import Role, User
from users.serializers import DetailErrorSerializer

from .models import Post
from .serializers import NewPostSerializer, PostPageSerializer, PostQuerySerializer, PostSerializer


class CanUsePosts(BasePermission):
    def has_permission(self, request: Request, view: APIView) -> bool:
        user = request.user
        if not user.is_authenticated:
            return False
        if request.method in SAFE_METHODS:
            return user.role.code in (Role.Code.STUDENT, Role.Code.TEACHER, Role.Code.ADMIN)
        return user.role.code == Role.Code.ADMIN


@method_decorator(never_cache, name="dispatch")
@extend_schema(tags=["Публикации"])
class PostsView(APIView):
    authentication_classes = [SessionJWTAuthentication]
    permission_classes = [CanUsePosts]
    parser_classes = [JSONParser]

    @extend_schema(
        summary="Лента публикаций, сначала новые",
        parameters=[PostQuerySerializer],
        responses={
            200: PostPageSerializer, 400: INVALID, 401: ACCESS_ERRORS[401],
            403: OpenApiResponse(DetailErrorSerializer, description="Гостям лента недоступна."),
        },
    )
    def get(self, request: Request) -> Response:
        query = PostQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        size = query.validated_data["page_size"]
        offset = (query.validated_data["page"] - 1) * size
        posts = Post.objects.select_related("author").only(
            "title", "body", "author__username", "created_at", "is_rules"
        )
        count = posts.count()
        rows = posts[offset:offset + size] if offset < count else []
        return Response(PostPageSerializer({"count": count, "results": rows}).data)

    @extend_schema(
        summary="Опубликовать сообщение от имени администратора",
        request=NewPostSerializer, responses={201: PostSerializer, 400: INVALID, **ACCESS_ERRORS},
    )
    @transaction.atomic
    def post(self, request: Request) -> Response:
        form = NewPostSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        author = User.objects.select_for_update(of=("self",)).filter(
            pk=request.user.pk, role__code=Role.Code.ADMIN, is_active=True,
            session_version=request.user.session_version,
        ).only("username").first()
        if author is None:
            raise PermissionDenied("Нет доступа к публикации.")
        post = form.save(author=author)
        return Response(PostSerializer(post).data, status=201)
