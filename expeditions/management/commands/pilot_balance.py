import json
from collections import defaultdict
from datetime import date, datetime, time, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Sum
from django.utils import timezone

from catalog.models import MonsterReward
from config.game_time import GAME_ZONE
from expeditions.models import PilotMetric


OUTCOMES = {"DEATH": "deaths", "ESCAPE": "escapes", "FAILED_ESCAPE": "failed_escapes"}


def _day(raw: str | None, default: date) -> date:
    if raw is None:
        return default
    try:
        result = date.fromisoformat(raw)
        if result.isoformat() == raw and date.min < result < date.max:
            return result
    except ValueError:
        pass
    raise CommandError("Укажите дату в формате ГГГГ-ММ-ДД.")


def _counts():
    return {"wins": 0, "deaths": 0, "escapes": 0, "failed_escapes": 0}


def _summary(counts):
    finished = counts["wins"] + counts["deaths"] + counts["escapes"]
    attempts = counts["escapes"] + counts["failed_escapes"]
    return {
        **counts, "finished": finished, "escape_attempts": attempts,
        "win_pct": round(100 * counts["wins"] / finished, 1) if finished else None,
    }


def report(start: date, end: date) -> dict:
    # Обе выборки агрегируются в БД. Из журнала наград нужны только номера
    # шаблонов и число побед, включая победы над удалёнными монстрами.
    monsters = defaultdict(_counts)
    wins = MonsterReward.objects.filter(
        is_private=False,
        created_at__gte=datetime.combine(start, time.min, GAME_ZONE),
        created_at__lt=datetime.combine(end + timedelta(days=1), time.min, GAME_ZONE),
    ).values("monster_id").annotate(n=Count("*"))
    for row in wins:
        monsters[row["monster_id"]]["wins"] = row["n"]

    items = []
    counters = PilotMetric.objects.filter(day__range=(start, end)).values(
        "event", "template_id", "variant",
    ).annotate(uses=Sum("total")).order_by("event", "template_id", "variant")
    for row in counters:
        if key := OUTCOMES.get(row["event"]):
            monsters[row["template_id"]][key] += row["uses"]
        else:
            items.append(row)
    totals = {key: sum(m[key] for m in monsters.values()) for key in _counts()}
    return {
        "start": start.isoformat(), "end": end.isoformat(), "totals": _summary(totals),
        "monsters": [{"monster_id": pk, **_summary(monsters[pk])} for pk in sorted(monsters)],
        "items": items,
    }


class Command(BaseCommand):
    help = "Итоги боёв и использование предметов на пилоте за выбранные игровые дни."

    def add_arguments(self, parser):
        parser.add_argument("--start", help="Первый день, ГГГГ-ММ-ДД. Без параметра показывается один день.")
        parser.add_argument("--end", help="Последний день включительно, по умолчанию сегодня.")
        parser.add_argument("--json", action="store_true", help="Машиночитаемый отчёт.")

    def handle(self, *args, **options):
        end = _day(options["end"], timezone.localdate(timezone=GAME_ZONE))
        start = _day(options["start"], end)
        if start > end:
            raise CommandError("Начало периода не может быть позже его окончания.")
        data = report(start, end)
        if options["json"]:
            self.stdout.write(json.dumps(data, ensure_ascii=False))
            return
        self.stdout.write(f"Итоги пилота за {start} — {end}")
        self.stdout.write("ID монстра\tБои\tПобеды\tПоражения\tПобеги\tПопытки побега\tПобеды, %")
        for row in [*data["monsters"], data["totals"]]:
            self.stdout.write("\t".join(map(str, (
                row.get("monster_id", "Всего"), row["finished"], row["wins"], row["deaths"],
                row["escapes"], row["escape_attempts"], row["win_pct"] if row["win_pct"] is not None else "—",
            ))))
        self.stdout.write("Действие\tID предмета\tВариант\tПрименения")
        for item in data["items"]:
            self.stdout.write("\t".join(map(str, (
                item["event"], item["template_id"] or "—", item["variant"] or "—", item["uses"],
            ))))
