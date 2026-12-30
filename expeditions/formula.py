"""Дневные бонусы в десятых долях шага, без округления отдельных наград."""
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta

from config.game_time import GAME_ZONE

TARGETS = (0, 7, 10, 15)
MILESTONES = (30, 90, 180, 365)


def _day(instant: datetime) -> int:
    return instant.astimezone(GAME_ZONE).date().toordinal()


@dataclass
class Totals:
    temporary: int = 0
    streak: int = 0
    best: int = 0
    points: int = 0

    @property
    def multiplier(self) -> int:
        # Каждый постоянный бонус выдаётся один раз, даже если серия прервалась.
        return 10 + self.temporary + sum(i for i, days in enumerate(MILESTONES, 1) if self.best >= days)

    def close_day(self, solved: int) -> None:
        self.points += self.multiplier * solved
        self.streak = self.streak + 1 if solved else 0
        self.best = max(self.best, self.streak)
        target = TARGETS[min(solved, 3)]
        self.temporary += (target > self.temporary) - (target < self.temporary)


def _calculate(bonus: dict, now: datetime, accepted: list[datetime]) -> tuple[Totals, int, int]:
    today = _day(now)
    # 72 часа могут пересекать четыре игровые даты. Сохраняем состояние перед
    # ними, чтобы поздний OK мог изменить награды следующих дней в этом окне.
    start = today - 3
    totals = Totals(**bonus.get("before", {}))
    days = dict(bonus.get("days", {}))
    for instant in accepted:
        day = _day(instant)
        if start <= day <= today:
            days[str(day)] = days.get(str(day), 0) + 1

    cursor = bonus.get("start", start)
    # Длительный простой за пределами четырёх сохранённых дат — только пропуски.
    for day in range(cursor, min(start, cursor + 4)):
        totals.close_day(days.pop(str(day), 0))
    if cursor + 4 < start:
        totals.streak = 0
        totals.temporary = max(0, totals.temporary - (start - cursor - 4))
    bonus.update(start=start, before=asdict(totals), days=days)
    for day in range(start, today - 1):
        totals.close_day(days.get(str(day), 0))
    issued = totals.points // 10
    totals.close_day(days.get(str(today - 1), 0))
    last_earned = totals.points // 10 - issued
    count = days.get(str(today), 0)
    totals.points += count * totals.multiplier
    return totals, count, last_earned


def rewards_for(bonus: dict, accepted: list[datetime], now: datetime) -> int:
    totals, _, _ = _calculate(bonus, now, accepted)
    issued = bonus.get("points", 0) // 10
    bonus["points"] = totals.points
    return totals.points // 10 - issued


def correct_rewards(bonus: dict, accepted: list[datetime], end: datetime) -> int:
    """Вернуть доплату за всё окно, а в профиле оставить итог последних суток."""
    previous, _, _ = _calculate(bonus.copy(), end, [])
    if previous.points != bonus.get("points"):
        raise ValueError("История начислений расходится с сохранённым итогом.")
    totals, _, last_earned = _calculate(bonus, end, accepted)
    bonus.update(points=totals.points, earned=last_earned)
    return totals.points // 10 - previous.points // 10


def bonus_status(bonus: dict, now: datetime) -> dict[str, int]:
    totals, count, _ = _calculate(bonus.copy(), now, [])
    streak = totals.streak + int(count > 0)
    return {
        "multiplier_tenths": totals.multiplier, "remainder_tenths": totals.points % 10,
        "streak": streak, "today": count, "record_days": max(totals.best, streak),
    }


def settled_status(bonus: dict, settled: date | None) -> dict[str, int]:
    # До конца проверки нельзя понижать множитель, считая вчерашний день пропуском.
    # До перехода на ночной расчёт дата последнего подсчёта была четвёртой в окне.
    if settled:
        effective = settled + timedelta(days=1)
    elif "start" in bonus:
        effective = date.fromordinal(bonus["start"] + 3)
    else:
        effective = datetime.now(GAME_ZONE).date()
    summary = bonus_status(bonus, datetime.combine(effective, time.min, GAME_ZONE))
    summary.pop("today")
    summary["yesterday"] = bonus.get("days", {}).get(str(settled.toordinal()), 0) if settled else 0
    return summary
