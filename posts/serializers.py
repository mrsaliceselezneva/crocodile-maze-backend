from typing import Any

from rest_framework import serializers

from core.management_api import StrictModelSerializer, StrictSerializer
from users.serializers import PositivePageField

from .models import Post


class PostQuerySerializer(StrictSerializer):
    page = PositivePageField(min_value=1, default=1)
    page_size = PositivePageField(min_value=1, max_value=100, default=10)


class LatestPostSerializer(serializers.Serializer):
    id = serializers.IntegerField(min_value=1)
    title = serializers.CharField()
    page = serializers.IntegerField(min_value=1, help_text="Страница в ленте по 10 записей.")


class UnreadPostsSerializer(serializers.Serializer):
    ids = serializers.ListField(child=serializers.IntegerField(min_value=1))
    latest = LatestPostSerializer(allow_null=True)


class ReadPostsSerializer(StrictSerializer):
    ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=2**63 - 1), min_length=1, max_length=100,
    )

    def validate_ids(self, value: list[int]) -> list[int]:
        if any(type(pk) is not int for pk in self.initial_data["ids"]):
            raise serializers.ValidationError("Передайте целые номера публикаций.")
        return list(dict.fromkeys(value))


class PostRevisionQuerySerializer(StrictSerializer):
    revision = PositivePageField(
        min_value=1, max_value=2**31 - 1, help_text="Версия записи из последнего ответа сервера.",
    )


class PostSerializer(serializers.ModelSerializer):
    author = serializers.CharField(source="author.username", read_only=True, allow_null=True)

    class Meta:
        model = Post
        fields = ("id", "title", "body", "author", "created_at", "is_rules", "revision")
        read_only_fields = fields


class PostPageSerializer(serializers.Serializer):
    count = serializers.IntegerField(min_value=0)
    results = PostSerializer(many=True)


class NewPostSerializer(StrictModelSerializer):
    class Meta:
        model = Post
        fields = ("title", "body")

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        if isinstance(data, dict):
            for field in self.fields:
                if field in data and not isinstance(data[field], str):
                    raise serializers.ValidationError({field: ["Ожидается текст."]})
        return super().to_internal_value(data)
