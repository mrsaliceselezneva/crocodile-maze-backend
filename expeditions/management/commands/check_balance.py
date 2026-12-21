import json
from dataclasses import asdict
from itertools import product

from django.core.management.base import BaseCommand, CommandError

from catalog.starter_catalog import build_items, build_monsters
from expeditions.balance import PROFILES, ROUND_LIMIT, simulate


class Command(BaseCommand):
    help = "Проверить стартовый каталог в одиночных боях без подключения к БД."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--runs", type=int, default=1000, help="Бои на каждый сценарий, по умолчанию 1000.")
        parser.add_argument("--seed", type=int, default=42, help="Начальное число для одинаковых серий бросков.")
        parser.add_argument(
            "--learned-after", type=int, default=0,
            help="Сколько тренировочных боёв провести для SMART и BOSS перед каждым сценарием.",
        )
        parser.add_argument("--hero", choices=[p.key for p in PROFILES], help="Один профиль героя.")
        parser.add_argument("--monster", help="Часть названия противника без учёта регистра.")
        parser.add_argument("--initiative", choices=("hero", "monster"), help="Кто начинает бой.")
        parser.add_argument("--tactic", choices=("attack", "potion", "magic"), help="Атаки, зелье либо зелье и свиток.")
        parser.add_argument("--json", action="store_true", help="Вывести данные для обработки в JSON.")

    def handle(self, *args, **options):
        runs, seed = options["runs"], options["seed"]
        if runs < 1:
            raise CommandError("Число боёв должно быть положительным.")
        learned_after = options["learned_after"]
        if learned_after < 0:
            raise CommandError("Число тренировочных боёв не может быть отрицательным.")
        name = (options["monster"] or "").strip().casefold()
        enemies = [m for m in build_monsters() if name in m.name.casefold()]
        if not enemies:
            raise CommandError("Противник с таким названием не найден.")
        heroes = [p for p in PROFILES if not options["hero"] or p.key == options["hero"]]
        initiative = [options["initiative"]] if options["initiative"] else ["hero", "monster"]
        tactics = [options["tactic"]] if options["tactic"] else ["attack", "potion", "magic"]
        items = build_items()
        rows = []
        if not options["json"]:
            self.stdout.write(f"По {runs} боёв на сценарий, seed {seed}, предел {ROUND_LIMIT} раундов.")
            if learned_after:
                self.stdout.write(f"Тренировочных боёв перед серией для SMART и BOSS — {learned_after}.")
            self.stdout.write("Для неподвижных противников первый ход монстра показан только для сравнения.")
            self.stdout.write(
                "Противник\tГерой\tПервый\tТактика\tПобеды %\tРаундов (мед.)"
                "\tДольше 10 раундов %\tНезавершённых\tHP при победе (мед.)\tЗелий"
            )
        for monster, hero, first, tactic in product(enemies, heroes, initiative, tactics):
            result = simulate(
                monster, hero, items, runs=runs, seed=seed, monster_first=first == "monster",
                use_potion=tactic != "attack", use_magic=tactic == "magic", learned_after=learned_after,
            )
            if options["json"]:
                rows.append(asdict(result))
            else:
                self.stdout.write("\t".join(map(str, (
                    monster.name, hero.title, "монстр" if first == "monster" else "герой",
                    {"magic": "со свитком", "potion": "с зельем", "attack": "атака"}[tactic],
                    result.win_pct, result.median_rounds,
                    result.long_pct, result.timeouts, result.median_hp_on_win or "—", result.potions_used,
                ))))
        if options["json"]:
            self.stdout.write(json.dumps({
                "runs": runs, "seed": seed, "round_limit": ROUND_LIMIT, "learned_after": learned_after,
                "profiles": [asdict(p) for p in heroes], "results": rows,
            }, ensure_ascii=False))
