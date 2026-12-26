"""Разовая выдача текущего стартового набора всем ученикам с резервной копией."""

import json
import os
from collections import defaultdict
from pathlib import Path
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from uuid import uuid4
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from users.models import Role, User

from ...models import CompanionItem, Inventory, InventoryItem, PendingLoot
from ...starter import STARTER, starter_items


def save_backup(directory: Path, changes: list[dict]) -> Path:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = timezone.localtime()
    path = directory / f"students-{now:%Y%m%dT%H%M%S%z}-{uuid4().hex}.prepared.zip"
    media = {}
    manifest = {"version": 1, "created_at": now.isoformat(), "changes": changes, "images": media}
    # Временный файл закрыт для остальных пользователей, итоговое имя появляется
    # только после записи всех картинок и проверки целостности архива.
    with NamedTemporaryFile(dir=directory, delete=False) as tmp:
        try:
            with ZipFile(tmp, "w", compression=ZIP_DEFLATED) as archive:
                for change in changes:
                    old = change["before"]
                    if old is None:
                        continue
                    for key, model in (("items", InventoryItem), ("pending", PendingLoot), ("companion", CompanionItem)):
                        storage = model._meta.get_field("image").storage
                        for row in old[key]:
                            name = row["image"]
                            if not name or name in media:
                                continue
                            # Не используем имена из БД в путях архива.
                            media[name] = f"images/{len(media) + 1}"
                            with storage.open(name, "rb") as source, archive.open(media[name], "w") as out:
                                copyfileobj(source, out)
                archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
            tmp.flush()
            os.fsync(tmp.fileno())
            with ZipFile(tmp) as archive:
                if archive.testzip() is not None:
                    raise BadZipFile("Ошибка проверки резервной копии.")
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return path


def rows_for(model, owners, apply):
    rows = model.objects.filter(inventory_id__in=owners).order_by("inventory_id", "id")
    if apply:
        rows = rows.select_for_update()
    grouped = defaultdict(list)
    for row in rows.values():
        grouped[row["inventory_id"]].append(row)
    return grouped


def is_starter(rows: list[dict]) -> bool:
    return (
        len(rows) == len(STARTER)
        and not any(row["image"] for row in rows)
        and {row["slot"]: row["snapshot"] for row in rows} == dict(STARTER)
    )


class Command(BaseCommand):
    help = "Показать план замены вещей всех учеников стартовым набором и очистки добычи."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Применить изменения одной транзакцией.")
        parser.add_argument("--backup-dir", type=Path, help="Каталог резервных копий для --apply.")

    def handle(self, *args, **options):
        apply, directory = options["apply"], options["backup_dir"]
        if apply and not directory:
            raise CommandError("Для применения укажите --backup-dir.")
        archive = None
        with transaction.atomic(durable=True):
            # Как в игре, порядок блокировок — игроки, затем инвентари.
            # NO KEY UPDATE совместим с проверкой FK при первом открытии рюкзака.
            users = User.objects.filter(role__code=Role.Code.STUDENT).order_by("pk")
            if apply:
                users = users.select_for_update(of=("self",), no_key=True)
            owners = list(users.values_list("pk", flat=True))
            inventories = Inventory.objects.filter(pk__in=owners).order_by("pk")
            if apply:
                inventories = inventories.select_for_update()
            existing = {row.pk: row for row in inventories}
            new = {}
            if apply:
                for pk in owners:
                    if pk not in existing:
                        row, created = Inventory.objects.select_for_update().get_or_create(owner_id=pk)
                        (new if created else existing)[pk] = row
            items = rows_for(InventoryItem, owners, apply)
            pending = rows_for(PendingLoot, owners, apply)
            carried = rows_for(CompanionItem, owners, apply)
            changes = []
            for pk in owners:
                replace = pk not in existing or not is_starter(items[pk])
                if not replace and not pending[pk] and not carried[pk]:
                    continue
                old = existing.get(pk)
                before = None if old is None else {
                    "issued_at": timezone.localtime(old.issued_at).isoformat(), "coins": old.coins,
                    "items": items[pk], "pending": pending[pk], "companion": carried[pk],
                }
                change = {"student_id": pk, "before": before}
                changes.append(change)
                if apply:
                    inventory = old or new[pk]
                    if pending[pk]:
                        inventory.pending.all().delete()
                    if carried[pk]:
                        inventory.companion_items.all().delete()
                    if replace:
                        inventory.items.all().delete()
                        InventoryItem.objects.bulk_create(starter_items(inventory))
                    change["after"] = {
                        "issued_at": timezone.localtime(inventory.issued_at).isoformat(), "coins": inventory.coins,
                        "items": list(inventory.items.values()), "pending": [], "companion": [],
                    }
            if apply and changes:
                # Обработчики удаления фотографий сработают только после commit.
                try:
                    archive = save_backup(Path(directory), changes)
                except (OSError, BadZipFile) as exc:
                    raise CommandError(f"Резервная копия не создана. Изменения отменены. {exc}") from exc

        if archive:
            # При сбое commit сохранится подготовленный архив без отметки применения.
            applied = archive.with_name(archive.name.replace(".prepared.", ".applied."))
            try:
                archive.rename(applied)
                archive = applied
            except OSError:
                self.stderr.write("Сброс применён, но переименовать резервную копию не удалось.")
            self.stdout.write(f"Резервная копия — {archive}")
        self.stdout.write(
            f"{'Применено' if apply else 'План без изменений в БД'}. "
            f"Учеников {len(owners)}, к замене {len(changes)}, из них новых {len(owners) - len(existing)}, "
            f"без изменений {len(owners) - len(changes)}, отложенных предметов {sum(map(len, pending.values()))}, "
            f"предметов у компаньонов {sum(map(len, carried.values()))}."
        )
