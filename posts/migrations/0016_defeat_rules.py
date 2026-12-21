from importlib import import_module

from django.db import migrations


ORIGINAL = import_module("posts.migrations.0015_magic_rules").RULES
RULES = ORIGINAL.replace(
    "После поражения нажми «Вернуться к костру» или «Вернуться на старт». "
    "Здоровье и мана восстановятся. Вещи, награды и разведанные проходы сохранятся.",
    "После поражения на экране итогов нажми «Вернуться к костру» или, если не сохранялся, «Вернуться на старт». "
    "Ты бесплатно вернёшься с полным запасом здоровья и маны. "
    "Шаги, вещи, награды и разведанные проходы сохранятся.\n"
    "С момента поражения до ближайшей полуночи нельзя ходить ни на одной карте. "
    "Если нажмёшь кнопку после полуночи, сможешь ходить сразу.",
)


def update_rules(apps, schema_editor):
    posts = apps.get_model("posts", "Post").objects.using(schema_editor.connection.alias)
    posts.filter(
        is_rules=True, author_id=None, title="Правила лабиринта", body=ORIGINAL, revision=13,
    ).update(body=RULES, revision=14)


class Migration(migrations.Migration):
    dependencies = [("posts", "0015_magic_rules")]
    operations = [migrations.RunPython(update_rules, migrations.RunPython.noop)]
