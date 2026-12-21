from importlib import import_module

from django.db import migrations


ORIGINAL = import_module("posts.migrations.0011_group_loot_rules").RULES
RULES = ORIGINAL.replace(
    "Они растут за 1, 3, 7, 14, 30, 90, 180 и 365 дней подряд.",
    "В начале под драконом голый камень. За каждый день серии до седьмого включительно "
    "сокровищ становится больше. Дальше сокровищница остаётся полной, а серия растёт.",
)


def update_rules(apps, schema_editor):
    posts = apps.get_model("posts", "Post").objects.using(schema_editor.connection.alias)
    posts.filter(
        is_rules=True, author_id=None, title="Правила лабиринта", body=ORIGINAL, revision=9,
    ).update(body=RULES, revision=10)


class Migration(migrations.Migration):
    dependencies = [("posts", "0011_group_loot_rules")]
    operations = [migrations.RunPython(update_rules, migrations.RunPython.noop)]
