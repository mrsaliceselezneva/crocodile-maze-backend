from importlib import import_module

from django.db import migrations


ORIGINAL = import_module("posts.migrations.0012_dragon_hoard").RULES
RULES = ORIGINAL.replace(
    "На главной дракон растёт по рекорду. На каждом из этих четырёх рубежей он меняет облик.",
    "На любой странице нажми на крокодила, чтобы увидеть дракона. "
    "Он растёт по рекорду и меняет облик на каждом рубеже.",
)


def update_rules(apps, schema_editor):
    posts = apps.get_model("posts", "Post").objects.using(schema_editor.connection.alias)
    posts.filter(
        is_rules=True, author_id=None, title="Правила лабиринта", body=ORIGINAL, revision=10,
    ).update(body=RULES, revision=11)


class Migration(migrations.Migration):
    dependencies = [("posts", "0012_dragon_hoard")]
    operations = [migrations.RunPython(update_rules, migrations.RunPython.noop)]
