from importlib import import_module

from django.db import migrations


ORIGINAL = import_module("posts.migrations.0023_maze_guides").RULES
RULES = ORIGINAL.replace(
    "У костра здоровье полностью восстанавливается. Мана тоже. Можно сохраниться. "
    "Если откажешься, прежняя точка возврата останется.",
    "Костёр сразу восполнит всю ману. Встреть полночь на его клетке, чтобы вернуть всё здоровье. "
    "Сохранение меняет только точку возврата.",
)


def update_rules(apps, schema_editor):
    posts = apps.get_model("posts", "Post").objects.using(schema_editor.connection.alias)
    posts.filter(
        is_rules=True, author_id=None, title="Правила лабиринта", body=ORIGINAL, revision=21,
    ).update(body=RULES, revision=22)


class Migration(migrations.Migration):
    dependencies = [("posts", "0025_student_launch_posts")]
    operations = [migrations.RunPython(update_rules, migrations.RunPython.noop)]
