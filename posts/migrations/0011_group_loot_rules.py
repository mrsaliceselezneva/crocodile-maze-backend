from importlib import import_module

from django.db import migrations


ORIGINAL = import_module("posts.migrations.0010_adventure_rules").RULES
RULES = ORIGINAL.replace("одна палатка за 6 золотых", "одна палатка за 10 золотых").replace(
    "На одной карте ты можешь выбить оружие у мимиков только один раз. Отказ от находки тоже считается. "
    "Потом за победу остаётся золото.",
    "Каждый мимик отдаёт оружие один раз на всю группу за прохождение лабиринта. "
    "Если оружие не выпало, можно попытаться снова после полуночи. "
    "Если выпало, даже при отказе от находки за этого мимика дальше дают только золото. "
    "В другом сундуке свой шанс.",
).replace(
    "При пропуске дракон сохраняет свой возраст.",
    "Сокровища показывают текущую серию. Они растут за 1, 3, 7, 14, 30, 90, 180 и 365 дней подряд. "
    "При пропуске сокровища исчезнут, а дракон сохранит свой возраст. "
    "Золото в кошельке от серии не зависит.",
)


def update_rules(apps, schema_editor):
    posts = apps.get_model("posts", "Post").objects.using(schema_editor.connection.alias)
    posts.filter(
        is_rules=True, author_id=None, title="Правила лабиринта", body=ORIGINAL, revision=8,
    ).update(body=RULES, revision=9)


class Migration(migrations.Migration):
    dependencies = [("posts", "0010_adventure_rules")]
    operations = [migrations.RunPython(update_rules, migrations.RunPython.noop)]
