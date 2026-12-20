import logging
from io import BytesIO
from mimetypes import guess_type
from typing import Any
from uuid import uuid4

from django.core.files.uploadedfile import UploadedFile
from django.db.models.fields.files import FieldFile
from django.http import FileResponse, Http404
from django.utils.datastructures import MultiValueDict
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from PIL import Image
from rest_framework import serializers
from rest_framework.exceptions import NotAcceptable
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.request import Request

from core.management_api import StrictSerializer

from .models import ItemTemplate, MonsterTemplate
from .services import delete_unused_image_on_commit

MAX_BYTES = 5 * 1024 * 1024
MAX_SIDE = 4096
EXTENSIONS = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}
logger = logging.getLogger(__name__)


class ImageNegotiation(DefaultContentNegotiation):
    def get_accept_list(self, request: Request) -> list[str]:
        # FileResponse сам выставляет MIME-тип. DRF выбирает renderer только для ошибок.
        if request.method in {"GET", "HEAD"}:
            return ["application/json"]
        return super().get_accept_list(request)


@extend_schema_field(OpenApiTypes.BINARY)
class ImageFileField(serializers.FileField):
    pass


class ImageUploadSerializer(StrictSerializer):
    image = ImageFileField(help_text="PNG, JPEG или WebP до 5 МиБ и 4096 × 4096 пикселей.")

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        if isinstance(data, MultiValueDict) and len(data.getlist("image")) > 1:
            raise serializers.ValidationError({"image": ["Загрузите одно изображение."]})
        return super().to_internal_value(data)

    def validate_image(self, upload: UploadedFile) -> UploadedFile:
        upload.seek(0)
        content = upload.read(MAX_BYTES + 1)
        upload.seek(0)
        if len(content) > MAX_BYTES:
            raise serializers.ValidationError("Размер файла не должен превышать 5 МиБ.")

        try:
            with Image.open(BytesIO(content), formats=tuple(EXTENSIONS)) as image:
                if max(image.size) > MAX_SIDE:
                    raise serializers.ValidationError("Размер изображения превышает 4096 × 4096.")
                image_format = image.format or ""
                image.verify()
            # Для JPEG verify() не декодирует пиксели и пропускает оборванные файлы.
            with Image.open(BytesIO(content), formats=(image_format,)) as image:
                image.load()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise serializers.ValidationError(
                "Загрузите корректное изображение PNG, JPEG или WebP."
            ) from exc

        upload.name = f"{uuid4().hex}.{EXTENSIONS[image_format]}"
        return upload


def read_image(image: FieldFile, request: Request) -> FileResponse:
    if not image.name:
        raise Http404
    mime, _ = guess_type(image.name)
    if not mime or not request.accepts(mime):
        raise NotAcceptable("Запрошенный формат изображения недоступен.")
    try:
        stream = image.storage.open(image.name, "rb")
    except FileNotFoundError as exc:
        raise Http404 from exc
    return FileResponse(
        stream,
        content_type=mime,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


def replace_image(item: ItemTemplate | MonsterTemplate, upload: UploadedFile | None) -> None:
    """Вызывается под блокировкой строки шаблона в транзакции представления."""
    storage = item.image.storage
    previous = item.image.name or ""
    if upload is None:
        if not previous:
            return
        item.image = ""
    else:
        assert upload.name
        item.image.save(upload.name, upload, save=False)

    try:
        item.save(update_fields=["image", "updated_at"])
    except Exception:
        new_name = item.image.name
        item.image = previous
        if new_name and new_name != previous:
            try:
                storage.delete(new_name)
            except Exception:
                logger.exception("Не удалось удалить несохранённое изображение %s", new_name)
        raise

    if previous and previous != item.image.name:
        delete_unused_image_on_commit(storage, previous, using=item._state.db)
