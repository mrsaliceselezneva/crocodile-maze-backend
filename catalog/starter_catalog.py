"""Общие шаблоны для наполнения каталога и проверки баланса без записи в базу."""
from .models import GUIDANCE_COST, ItemEffect, ItemTemplate, MonsterAttack, MonsterTemplate
from .stats import attack_stats


def _item(name, description, category, rarity, power, *, stats=(), part="", large=False, health=0,
          mana=0, magic="", cost=0):
    return dict(
        name=name, description=description, category=category, rarity=rarity,
        damage=power if category == "WEAPON" else None,
        defense=power if category != "WEAPON" else None,
        allowed_stats=list(stats), armor_part=part,
        size="LARGE" if large else "SMALL", action_type="FULL" if large else "QUICK",
        effects=[{"code": key, "value": n} for key, n in (("health", health), ("mana", mana)) if n],
        magic_effect=magic, mana_cost=cost,
    )


def _spell(name, description, rarity, damage, cost, magic="", *, large=False):
    return dict(
        name=name, description=description, category="SPELL", rarity=rarity, damage=damage,
        defense=None, allowed_stats=["intellect"], armor_part="", effects=[],
        size="LARGE" if large else "SMALL", action_type="QUICK", magic_effect=magic, mana_cost=cost,
    )


ITEMS = {
    "willow": _item("Ивовая палочка", "Капля янтаря в развилке ветки хранит искру.", "WEAPON", "COMMON", 1,
                    stats=("intellect",)),
    "hammer": _item("Каменный молот", "Высечен из обломка крепостной стены.", "WEAPON", "UNCOMMON", 3,
                    stats=("strength",), large=True),
    "sabre": _item("Сабля следопыта", "Зелёная лента на эфесе помнит тропы лесной стражи.", "WEAPON", "RARE", 2,
                   stats=("dexterity", "strength")),
    "storm": _item("Посох грозы", "В синем кристалле грохочет далёкий гром.", "WEAPON", "RARE", 4,
                   stats=("intellect",), large=True, magic="THUNDER", cost=2),
    "wicker": _item("Плетёный щит", "Прутья гнутся под ударом и пружинят.", "SHIELD", "COMMON", 2),
    "oak": _item("Дубовый щит", "Доски из старого дуба скреплены железным ободом.", "SHIELD", "UNCOMMON", 3),
    "helmet": _item("Медный шлем", "Лист на виске выдаёт работу лесного кузнеца.", "ARMOR", "COMMON", 1, part="HELMET"),
    "jacket": _item("Кожаная куртка", "Лёгкая броня для долгих переходов.", "ARMOR", "UNCOMMON", 2, part="BODY"),
    "boots": _item("Сапоги лесника", "Мягкая кожа и крепкая подошва берегут силы в пути.", "ARMOR", "UNCOMMON", 1,
                   part="BOOTS", health=1),
    "cuirass": _item("Кираса стража", "Пластины синей стали защищают от плеч до колен.", "ARMOR", "RARE", 3,
                     part="BODY", large=True, health=1),
    "fang": _item("Змеиный клык", "На лезвии выступает капля яда.", "WEAPON", "UNCOMMON", 1,
                  stats=("dexterity",), magic="POISON", cost=1),
    "axe": _item("Секира вулкана", "Жар раскалённой кромки ослабляет защиту.", "WEAPON", "RARE", 4,
                 stats=("strength",), large=True, magic="FIRE", cost=1),
    "iceguard": _item("Щит стужи", "По краю щита бежит изморозь.", "SHIELD", "RARE", 3,
                      magic="COLD", cost=1),
    "stormplate": _item("Латы грозы", "При получении урона кристалл отвечает раскатом грома.", "ARMOR",
                        "EPIC", 3, part="BODY", large=True, magic="THUNDER", cost=2),
    "hat": _item("Шляпа звездочёта", "Под полями спрятан запас маны.", "ARMOR", "UNCOMMON", 1,
                 part="HELMET", mana=1),
    "ember": _spell("Искра", "Огонёк выжигает брешь в защите.", "COMMON", 1, 1, "FIRE"),
    "rime": _spell("Иней", "Лёгкая изморозь сковывает движения.", "COMMON", 1, 1, "COLD"),
    "venom": _spell("Капля яда", "Кислая капля разъедает плоть.", "COMMON", 1, 2, "POISON"),
    "spark": _spell("Разряд", "Резкий треск может оглушить цель.", "UNCOMMON", 1, 2, "THUNDER"),
    "star": _spell("Падающая звезда", "Звёздный осколок бьёт точно в цель.", "UNCOMMON", 2, 2),
    "phoenix": _spell("Крыло феникса", "Огненная волна обжигает броню.", "RARE", 3, 4, "FIRE", large=True),
    "glacier": _spell("Ледяные пики", "Осколки льда замедляют цель.", "RARE", 3, 4, "COLD", large=True),
    "viper": _spell("Укус гадюки", "Призрачная змея оставляет ядовитую рану.", "RARE", 2, 3,
                    "POISON", large=True),
    "tempest": _spell("Грозовой фронт", "Удар молнии может лишить противника хода.", "EPIC", 3, 4,
                      "THUNDER", large=True),
    "moon": _spell("Лунный серп", "Вспышка лунного света наносит прямой урон.", "EPIC", 5, 5, large=True),
    "echo": _spell("Эхо удара", "Следующий удар оружием повторяется с новым броском d20.",
                   "EPIC", 0, 4, "ECHO", large=True),
    "weakness": _spell("Слабость", "До конца следующего хода враг теряет 2 силы.",
                       "COMMON", 0, 1, "WEAKNESS"),
    "silence": _spell("Туман разума", "До конца следующего хода враг теряет 3 интеллекта.",
                      "UNCOMMON", 0, 2, "SILENCE"),
    "curse": _spell("Проклятие", "До конца следующего хода враг теряет по 3 силы, ловкости и интеллекта.",
                    "LEGENDARY", 0, 3, "CURSE", large=True),
    "luck": _spell("Удача", "Следующий бросок героя получает +4.", "COMMON", 0, 1, "LUCK"),
    "crit": _spell("Критическая удача", "На следующем броске героя выпадет 20.",
                   "LEGENDARY", 0, 5, "CRIT", large=True),
    "fumble": _spell("Критическая неудача", "На следующем броске противника выпадет 1.",
                     "EPIC", 0, 3, "FUMBLE", large=True),
    "jinx": _spell("Неудача", "Следующий бросок врага получает −4.", "UNCOMMON", 0, 1, "JINX"),
    "fear": _spell("Страх", "Следующим действием враг не может атаковать.", "RARE", 0, 2, "FEAR"),
    "drain": _spell("Кража жизни", "Отдай 1 здоровье. Верни столько, сколько потерял враг.",
                    "UNCOMMON", 2, 2, "DRAIN"),
    "raise": _spell("Поднять скелета", "Подними у останков. Теряешь 1 HP за призыв, каждый день, вход в бой и действие скелета.",
                    "UNCOMMON", 0, 5, "RAISE"),
    "bone": _spell("Костяной щит", "Отдай 1 здоровье. Щит примет до 2 урона от первого попадания на следующем ходу врага.",
                   "COMMON", 0, 1, "BONE"),
    "call_ent": _spell("Призыв энта", "Друидский свиток. Энт бьёт, защищает и несёт две ячейки вещей. Забирает шаг в день.",
                       "RARE", 0, 5, "ENT"),
    "call_wolf": _spell("Призыв волка", "Друидский свиток. Волк атакует и может испугать слабого врага. Не требует ухода.",
                        "RARE", 0, 5, "WOLF"),
    "call_golem": _spell("Призыв каменного голема", "Голем бьёт на 2 и даёт 2 защиты за 1 ману.",
                         "RARE", 0, 5, "GOLEM"),
    "call_forged": _spell("Создание Кованого", "Навсегда отдай меч и щит. Кованый берёт их силу и тратит 1 ману в день и при входе в бой.",
                          "EPIC", 0, 0, "FORGED"),
    "call_banshee": _spell("Призыв баньши", "Призови после победы. Баньши пугает и может спасти от гибели. Каждое спасение увеличивает ежедневную цену на 1 HP.",
                           "EPIC", 0, 5, "BANSHEE"),
    "guidance": _spell("Путеводная звезда",
                       "Даже под каменными сводами эта звезда видит выход. Через час она погаснет, и её можно зажечь снова.",
                       "LEGENDARY", 0, GUIDANCE_COST, "GUIDANCE", large=True),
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
    "imp": _enemy("Огонёк", "Хранит жар забытого костра.", "MOBILE", 2, 4, 0, (1, 2, 2), 3,
                  [("FIRE", 1, 2), ("DAMAGE", 1, 1)]),
    "scorpion": _enemy("Изумрудный скорпион", "Раскрывает клешни, пряча ядовитое жало.",
                       "MOBILE", 2, 6, 1, (2, 3, 1), 5, [("POISON", 1, 2), ("DAMAGE", 2, 2)]),
    "wraith": _enemy("Призрак стужи", "Выслеживает путников по тёплому дыханию.", "SMART", 3, 8, 2,
                     (1, 3, 4), 6, [("COLD_DAMAGE", 2, 2), ("DAMAGE", 1, 1)]),
    "grimoire": _enemy("Голодный гримуар", "Из сундука слышен шелест страниц.", "MIMIC", 0, 7, 2,
                       (3, 2, 3), 5, [("POISON", 1, 2), ("FIRE", 2, 2)], drop="fang"),
    "thunderlord": _enemy("Владыка бури", "Собирает молнии в тяжёлом навершии булавы.",
                          "BOSS", 3, 19, 4, (5, 4, 13), 14,
                          [("FIRE", 2, 2), ("DAMAGE", 2, 2), ("DEFENSE", 3, 2), ("COLD_DAMAGE", 1, 1)],
                          drop="tempest", points=5),
    "ranger": _enemy("Лисий стрелок", "Чуткий охотник в зелёном плаще следит за развилкой.",
                     "SMART", 3, 10, 3, (3, 5, 2), 7, [("POISON", 2, 2), ("DEFENSE", 2, 1), ("DAMAGE", 1, 1)]),
    "necromancer": _enemy("Некромант", "Зелёный огонь на посохе вспыхивает, когда чародей крадёт твоё здоровье.",
                          "SMART", 3, 7, 1, (1, 2, 5), 8,
                          [("DRAIN", 2, 2), ("POISON", 1, 2), ("DEFENSE", 2, 1)]),
    "satchel": _enemy("Сумка-проглот", "Хлопает клапаном и кусает за пальцы тех, кто ищет золото.",
                      "MIMIC", 0, 3, 0, (1, 2, 1), 2, [("DAMAGE", 1, 1)], drop="willow"),
    "icebox": _enemy("Ледяной ларец", "Заковывает добычу в лёд, пока крышка покрывается новым слоем инея.",
                     "MIMIC", 0, 5, 2, (1, 1, 3), 5, [("COLD_DAMAGE", 2, 2), ("DEFENSE", 1, 1)], drop="storm"),
    "brazier": _enemy("Хищная жаровня", "Раздувает угли и тянется к путнику огненным языком.",
                      "MIMIC", 0, 7, 1, (3, 1, 3), 6, [("FIRE", 2, 2), ("DAMAGE", 1, 1)], drop="axe"),
}


def build_items() -> list[ItemTemplate]:
    items = []
    for pk, data in enumerate(ITEMS.values(), 1):
        fields = data.copy()
        effects = fields.pop("effects")
        spell = fields["category"] == "SPELL"
        item = ItemTemplate(pk=pk, **fields, is_equippable=not spell, is_usable=spell,
                            equipment_slot="" if spell else "body" if fields["armor_part"] else "hands")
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
