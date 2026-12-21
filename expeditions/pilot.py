"""Общие счётчики игровых команд. Храним только день, тип действия и тип предмета или противника."""
from datetime import datetime

from django.db import connection

from catalog.models import MagicEffect
from config.game_time import GAME_ZONE

from .models import PilotMetric


class PilotCounters:
    """Не более одного применения, попытки побега и исхода на одну команду."""

    def __init__(self):
        self.rows: set[tuple[str, int, str]] = set()

    def item(self, action: str, snapshot: dict) -> None:
        # У стартовых вещей нет номера шаблона. Никаких имён, описаний,
        # свободно задаваемых кодов эффектов или ID экземпляров в статистике.
        template = snapshot.get("id")
        if type(template) is not int or not 0 < template < 2**63:
            template = 0
        if action == "USE":
            mana = any(e["code"] == "mana" and int(e["value"]) > 0 for e in snapshot["effects"])
            size = "LARGE" if snapshot.get("size") == "LARGE" else "SMALL"
            variant = ("MANA_" if mana else "HEALTH_") + size
        elif action == "ATTACK" and not template and snapshot.get("illustration") in ("bow", "dagger"):
            variant = snapshot["illustration"].upper()
        else:
            effect = snapshot.get("magic_effect")
            variant = effect if effect in MagicEffect.values else ""
        self.rows.add((action, template, variant))

    def result(self, event: str, monster_id: int) -> None:
        self.rows.add((event, monster_id, ""))

    def save(self, now: datetime) -> None:
        if not self.rows:
            return
        day = now.astimezone(GAME_ZONE).date()
        # Один запрос в конце транзакции хода. Одинаковый порядок блокировки
        # строк и сложение на стороне БД сохраняют параллельные результаты.
        table = connection.ops.quote_name(PilotMetric._meta.db_table)
        values = ", ".join(["(%s, %s, %s, %s, 1)"] * len(self.rows))
        params = [field for row in sorted(self.rows) for field in (day, *row)]
        with connection.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO {table} AS pilot (day, event, template_id, variant, total) VALUES {values} "
                "ON CONFLICT (day, event, template_id, variant) DO UPDATE SET total = pilot.total + 1",
                params,
            )
