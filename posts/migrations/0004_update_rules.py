from importlib import import_module

from django.db import migrations


ORIGINAL = import_module("posts.migrations.0002_rules").RULES.strip()
RULES = ORIGINAL.replace(
    "У торговца можно покупать и продавать вещи.",
    "У торговца можно покупать вещи за золото. У каждого торговца один запас на всех игроков. "
    "Каждый день в полночь по местному времени (UTC+4) он пополняет запас до двух зелий здоровья "
    "и трёх случайных предметов, по одному каждого вида.",
).replace(
    "На компьютере работают и стрелки клавиатуры.",
    "На компьютере работают и стрелки клавиатуры. После шага ты смотришь в сторону движения. "
    "Верхняя стрелка ведёт вперёд, а нижняя разворачивает тебя и возвращает на предыдущую клетку.",
).replace(
    "Костёр восстанавливает здоровье и становится точкой возврата. "
    "После поражения ты вернёшься с полным здоровьем к последнему костру или на старт.",
    "У костра здоровье полностью восстанавливается. Сразу выбери, сохраниться ли здесь. "
    "Если откажешься, прежняя точка возврата останется. После поражения ты вернёшься с полным "
    "здоровьем к сохранённому костру или на старт, если ещё не сохранялся.",
)


def update_rules(apps, schema_editor):
    posts = apps.get_model("posts", "Post").objects.using(schema_editor.connection.alias)
    posts.filter(
        is_rules=True, author_id=None, title="Правила лабиринта", body=ORIGINAL, revision=1,
    ).update(body=RULES, revision=2)


class Migration(migrations.Migration):
    dependencies = [("posts", "0003_post_revision_and_order")]
    # При откате сохраняем опубликованный текст и его версию.
    operations = [migrations.RunPython(update_rules, migrations.RunPython.noop)]
