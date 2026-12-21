"""Явная загрузка игровых шаблонов. Ничего не изменяет при миграции и старте сервера."""
from pathlib import Path

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from catalog.models import ItemTemplate, MonsterTemplate
from catalog.serializers import ItemWriteSerializer, MonsterWriteSerializer
from catalog.starter_catalog import ITEMS, MONSTERS


ART = Path(__file__).resolve().parents[2] / "art"


class Command(BaseCommand):
    help = "Добавить недостающие шаблоны с рисунками. Существующие и архивные записи не менять."

    def handle(self, *args, **options):
        created = []
        try:
            with transaction.atomic():
                items = {
                    key: self.install(ItemTemplate, ItemWriteSerializer, key, data, created)
                    for key, data in ITEMS.items()
                }
                n_items = len(created)
                for key, data in MONSTERS.items():
                    fields = data.copy()
                    drop = items.get(fields.pop("drop"))
                    if drop:
                        fields["drop_item_id"] = drop.pk
                    self.install(MonsterTemplate, MonsterWriteSerializer, key, fields, created)
        except Exception:
            # В отличие от записей в PostgreSQL, файлы не откатываются автоматически.
            for image in created:
                image.storage.delete(image.name)
            raise
        self.stdout.write(f"Добавлено предметов {n_items}, противников {len(created) - n_items}.")

    @staticmethod
    def install(model, serializer, key, data, created):
        name = data["name"]
        rows = list(model.objects.select_for_update().filter(name__iexact=name)[:2])
        if len(rows) > 1:
            raise CommandError(f"В каталоге несколько шаблонов «{name}». Уточните названия.")
        if rows:
            return rows[0]
        writer = serializer(data=data)
        if not writer.is_valid():
            raise CommandError(f"Не удалось создать «{name}». {writer.errors}")
        template = writer.save()
        filename = f"{key}.png"
        template.image.save(filename, ContentFile((ART / filename).read_bytes()), save=False)
        created.append(template.image)
        template.save(update_fields=["image"])
        return template
