"""Общие шаблоны для наполнения каталога и проверки баланса без записи в базу."""
from .models import ItemEffect, ItemTemplate, MonsterAttack, MonsterTemplate
from .stats import attack_stats


def _item(name, description, category, rarity, power, *, stats=(), part="", large=False, health=0):
    return dict(
        name=name, description=description, category=category, rarity=rarity,
        damage=power if category == "WEAPON" else None,
        defense=power if category != "WEAPON" else None,
        allowed_stats=list(stats), armor_part=part,
        size="LARGE" if large else "SMALL", action_type="FULL" if large else "QUICK",
        effects=[{"code": "health", "value": health}] if health else [],
    )


ITEMS = {
    "willow": _item("Ивовая палочка", "Капля янтаря в развилке ветки хранит искру.", "WEAPON", "COMMON", 1,
                    stats=("intellect",)),
    "hammer": _item("Каменный молот", "Высечен из обломка крепостной стены.", "WEAPON", "UNCOMMON", 3,
                    stats=("strength",), large=True),
    "sabre": _item("Сабля следопыта", "Зелёная лента на эфесе помнит тропы лесной стражи.", "WEAPON", "RARE", 2,
                   stats=("dexterity", "strength")),
    "storm": _item("Посох грозы", "В синем кристалле грохочет далёкий гром.", "WEAPON", "RARE", 4,
                   stats=("intellect",), large=True),
    "wicker": _item("Плетёный щит", "Прутья гнутся под ударом и пружинят.", "SHIELD", "COMMON", 2),
    "oak": _item("Дубовый щит", "Доски из старого дуба скреплены железным ободом.", "SHIELD", "UNCOMMON", 3),
    "helmet": _item("Медный шлем", "Лист на виске выдаёт работу лесного кузнеца.", "ARMOR", "COMMON", 1, part="HELMET"),
    "jacket": _item("Кожаная куртка", "Лёгкая броня для долгих переходов.", "ARMOR", "UNCOMMON", 2, part="BODY"),
    "boots": _item("Сапоги лесника", "Мягкая кожа и крепкая подошва берегут силы в пути.", "ARMOR", "UNCOMMON", 1,
                   part="BOOTS", health=1),
    "cuirass": _item("Кираса стража", "Пластины синей стали защищают от плеч до колен.", "ARMOR", "RARE", 3,
                     part="BODY", large=True, health=1),
}


def _enemy(name, description, behavior, radius, health, defense, stats, coins, attacks, *, drop=None, points=0):
    strength, dexterity, intellect = stats
    return dict(
        name=name, description=description, kind="MIMIC" if behavior == "MIMIC" else "MONSTER",
        intelligence="STATIC" if behavior == "MIMIC" else behavior, radius=radius,
        health=health, defense=defense, strength=strength, dexterity=dexterity, intellect=intellect,
        coins=coins, points=points, drop=drop,
        attacks=[dict(effect=effect, value=value, speed=speed) for effect, value, speed in attacks],
    )


MONSTERS = {
    "slime": _enemy("Мшистый слизень", "Выдаёт себя за кочку, пока не подойдёшь вплотную.",
                    "STATIC", 0, 2, 0, (1, 1, 1), 2, [("DAMAGE", 1, 2)]),
    "crab": _enemy("Краб у ручья", "Защищается панцирем и щёлкает клешнями.",
                   "STATIC", 0, 3, 1, (1, 1, 1), 2, [("DAMAGE", 1, 2), ("DEFENSE", 1, 2)]),
    "snake": _enemy("Лесной уж", "Скользит вдоль влажных стен в поисках добычи.",
                    "MOBILE", 1, 2, 0, (1, 2, 1), 2, [("POISON", 1, 2)]),
    "bat": _enemy("Пещерная мышь", "Молниеносно вылетает из-под свода.",
                  "MOBILE", 2, 3, 0, (1, 2, 1), 3, [("DAMAGE", 1, 1)]),
    "beetle": _enemy("Ледяной жук", "Под кристальным панцирем клубится холод.",
                     "STATIC", 0, 4, 1, (1, 1, 2), 3, [("COLD_DAMAGE", 2, 2)]),
    "wolf": _enemy("Волк дозора", "Глухое рычание предупреждает о близости патруля.",
                   "MOBILE", 2, 4, 0, (2, 2, 1), 4, [("DAMAGE", 2, 2), ("DAMAGE", 1, 1)]),
    "owl": _enemy("Огненная сова", "Взмах пылающих крыльев залечивает её раны.",
                  "SMART", 2, 5, 1, (1, 2, 3), 5, [("FIRE", 2, 2), ("HEAL", 1, 2)]),
    "gatekeeper": _enemy("Каменный привратник", "На груди горит руна забытой двери.",
                         "SMART", 3, 10, 2, (3, 1, 1), 6, [("DAMAGE", 2, 2), ("DEFENSE", 2, 1), ("DAMAGE", 1, 1)]),
    "jewel": _enemy("Шкатулка с зубами", "Драгоценный камень на крышке следит за твоими руками.",
                    "MIMIC", 0, 3, 0, (1, 1, 1), 2, [("DAMAGE", 1, 1)], drop="hammer"),
    "chest": _enemy("Сундук охотника", "Из-под крышки доносится тихое сопение.",
                    "MIMIC", 0, 5, 1, (2, 2, 1), 4, [("POISON", 1, 1), ("DAMAGE", 2, 2)], drop="sabre"),
    "forge": _enemy("Хранитель горна", "В доспехах великана до сих пор гудит кузнечный горн.",
                    "BOSS", 2, 6, 2, (4, 2, 10), 8, [("DAMAGE", 2, 2), ("FIRE", 2, 2), ("DEFENSE", 2, 2)],
                    drop="cuirass", points=2),
    "frost": _enemy("Королева инея", "Её ледяная корона звенит с каждым шагом.",
                    "BOSS", 3, 14, 3, (2, 4, 12), 10, [("COLD_DAMAGE", 2, 2), ("DAMAGE", 1, 1), ("HEAL", 1, 2)],
                    drop="storm", points=3),
}


def build_items() -> list[ItemTemplate]:
    items = []
    for pk, data in enumerate(ITEMS.values(), 1):
        fields = data.copy()
        effects = fields.pop("effects")
        item = ItemTemplate(pk=pk, **fields, is_equippable=True,
                            equipment_slot="body" if fields["armor_part"] else "hands")
        item._prefetched_objects_cache = {"effects": [ItemEffect(item=item, **e) for e in effects]}
        items.append(item)
    return items


def build_monsters() -> list[MonsterTemplate]:
    drops = dict(zip(ITEMS, build_items(), strict=True))
    monsters = []
    for pk, data in enumerate(MONSTERS.values(), 1):
        fields = data.copy()
        attacks = fields.pop("attacks")
        drop = drops.get(fields.pop("drop"))
        monster = MonsterTemplate(pk=pk, **fields, drop_item=drop)
        monster.drop_effect_count = len(drop.effects.all()) if drop else 0
        monster._prefetched_objects_cache = {"attacks": [
            MonsterAttack(pk=i, monster=monster, **a, allowed_stats=attack_stats(a))
            for i, a in enumerate(attacks, 1)
        ]}
        monsters.append(monster)
    return monsters
