from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.management_api import ACCESS_ERRORS, CONFLICT, DETAIL_ERRORS, INVALID, StateConflict
from users.authentication import SessionJWTAuthentication
from users.models import Role, User
from users.permissions import IsMazeAdmin
from users.serializers import DetailErrorSerializer

from .models import Post, PostRead
from .serializers import (
    NewPostSerializer, PostPageSerializer, PostQuerySerializer, PostRevisionQuerySerializer,
    PostSerializer, ReadPostsSerializer, UnreadPostsSerializer,
)


def _lock_admin(request: Request) -> User:
    user = User.objects.select_for_update(of=("self",), no_key=True).filter(
        pk=request.user.pk, role__code=Role.Code.ADMIN, is_active=True,
        session_version=request.user.session_version,
    ).only("username").first()
    if user is None:
        raise PermissionDenied("Нет доступа к публикации.")
    return user


class CanReadPosts(BasePermission):
    def has_permission(self, request: Request, view: APIView) -> bool:
        user = request.user
        return user.is_authenticated and user.role.code in (Role.Code.STUDENT, Role.Code.TEACHER, Role.Code.ADMIN)


class CanUsePosts(CanReadPosts):
    def has_permission(self, request: Request, view: APIView) -> bool:
        return super().has_permission(request, view) and (
            request.method in SAFE_METHODS or request.user.role.code == Role.Code.ADMIN
        )


def _unread(user: User):
    eligible = Q(notify=True, created_at__gte=user.date_joined)
    if user.role.code == Role.Code.STUDENT:
        eligible |= Q(student_notice_at__gte=user.date_joined)
    return Post.objects.filter(eligible, is_rules=False).exclude(author=user).exclude(reads__user=user)


@method_decorator(never_cache, name="dispatch")
@extend_schema(tags=["Публикации"])
class UnreadPostsView(APIView):
    authentication_classes = [SessionJWTAuthentication]
    permission_classes = [CanReadPosts]

    @extend_schema(summary="Новые посты для текущего пользователя", responses={200: UnreadPostsSerializer, **ACCESS_ERRORS})
    def get(self, request: Request) -> Response:
        # Не загружаем тексты публикаций при опросе из меню.
        rows = list(_unread(request.user).values_list("pk", "created_at", "title"))
        latest = None
        if rows:
            pk, created_at, title = rows[0]
            before = Post.objects.filter(
                Q(is_rules=True) | Q(created_at__gt=created_at) | Q(created_at=created_at, pk__gt=pk)
            ).count()
            latest = {"id": pk, "title": title, "page": before // 10 + 1}
        return Response({"ids": [row[0] for row in rows], "latest": latest})


@method_decorator(never_cache, name="dispatch")
@extend_schema(tags=["Публикации"])
class ReadPostsView(APIView):
    authentication_classes = [SessionJWTAuthentication]
    permission_classes = [CanReadPosts]
    parser_classes = [JSONParser]

    @extend_schema(summary="Отметить просмотренные записи", request=ReadPostsSerializer,
                   responses={204: None, 400: INVALID, **ACCESS_ERRORS})
    @transaction.atomic
    def post(self, request: Request) -> Response:
        form = ReadPostsSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        # Только показанные клиенту ID. Публикация, появившаяся между GET и POST, останется новой.
        ids = _unread(request.user).filter(pk__in=form.validated_data["ids"]).order_by("pk").select_for_update(
            no_key=True,
        ).values_list("pk", flat=True)
        PostRead.objects.bulk_create(
            [PostRead(user=request.user, post_id=pk) for pk in ids], ignore_conflicts=True,
        )
        return Response(status=204)


@method_decorator(never_cache, name="dispatch")
@extend_schema(tags=["Публикации"])
class PostsView(APIView):
    authentication_classes = [SessionJWTAuthentication]
    permission_classes = [CanUsePosts]
    parser_classes = [JSONParser]

    @extend_schema(
        summary="Лента публикаций, сначала правила, затем новые записи",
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
            "title", "body", "author__username", "created_at", "is_rules", "revision"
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
        post = form.save(author=_lock_admin(request))
        return Response(PostSerializer(post).data, status=201)


@method_decorator(never_cache, name="dispatch")
@extend_schema(tags=["Публикации"])
class PostDetailView(APIView):
    authentication_classes = [SessionJWTAuthentication]
    permission_classes = [IsMazeAdmin]
    parser_classes = [JSONParser]

    def _locked_post(self, request: Request, pk: int) -> Post:
        if len(request.query_params.getlist("revision")) > 1:
            raise ValidationError({"revision": ["Укажите версию один раз."]})
        query = PostRevisionQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        _lock_admin(request)
        post = get_object_or_404(Post.objects.select_for_update(), pk=pk)
        if post.revision != query.validated_data["revision"]:
            raise StateConflict("Запись уже изменили. Обновите ленту и проверьте новую версию.")
        return post

    @extend_schema(
        summary="Изменить публикацию или правила",
        description="Передайте заголовок, текст или оба поля. Автор, дата и место в ленте сохраняются.",
        parameters=[PostRevisionQuerySerializer], request=NewPostSerializer,
        responses={200: PostSerializer, 400: INVALID, 409: CONFLICT, **DETAIL_ERRORS},
    )
    @transaction.atomic
    def patch(self, request: Request, pk: int) -> Response:
        post = self._locked_post(request, pk)
        form = NewPostSerializer(post, data=request.data, partial=True)
        form.is_valid(raise_exception=True)
        updated = form.save(revision=post.revision + 1)
        return Response(PostSerializer(updated).data)

    @extend_schema(
        summary="Удалить публикацию или правила",
        parameters=[PostRevisionQuerySerializer],
        responses={204: None, 400: INVALID, 409: CONFLICT, **DETAIL_ERRORS},
    )
    @transaction.atomic
    def delete(self, request: Request, pk: int) -> Response:
        post = self._locked_post(request, pk)
        post.delete()
        return Response(status=204)
