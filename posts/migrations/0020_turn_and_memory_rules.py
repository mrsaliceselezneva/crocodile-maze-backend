from importlib import import_module

from django.db import migrations


ORIGINAL = import_module("posts.migrations.0019_stat_bonuses_rules").RULES
RULES = ORIGINAL.replace(
    "После быстрой карты можно «Завершить ход».",
    "После быстрой карты можно «Пропустить оставшийся ход».",
).replace(
    "После поражения на экране итогов нажми «Вернуться к костру» или, если не сохранялся, «Вернуться на старт». "
    "Ты бесплатно вернёшься с полным запасом здоровья и маны. Шаги, вещи, награды и разведанные проходы сохранятся.",
    "После поражения нажми «Вернуться к костру» или «Вернуться на старт». "
    "Ты бесплатно вернёшься с полным запасом здоровья и маны. Шаги, вещи, награды и интеллект сохранятся. "
    "Мини-карта покажет только твою клетку.",
)


def update_rules(apps, schema_editor):
    posts = apps.get_model("posts", "Post").objects.using(schema_editor.connection.alias)
    posts.filter(
        is_rules=True, author_id=None, title="Правила лабиринта", body=ORIGINAL, revision=17,
    ).update(body=RULES, revision=18)


class Migration(migrations.Migration):
    dependencies = [("posts", "0019_stat_bonuses_rules")]
    operations = [migrations.RunPython(update_rules, migrations.RunPython.noop)]
