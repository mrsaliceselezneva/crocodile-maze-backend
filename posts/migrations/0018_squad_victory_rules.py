from importlib import import_module

from django.db import migrations


ORIGINAL = import_module("posts.migrations.0017_extra_day_rules").RULES
RULES = ORIGINAL.replace(
    "Первый на финише побеждает. Остальные могут доиграть до конца следующего дня. "
    "Во вторую полночь после первого финиша карта закроется и для всей группы, включая победителя, откроется следующая.",
    "Первый на финише побеждает. Если первым финиширует отряд, победа засчитывается каждому его участнику. "
    "Дата и время победы у всех участников отряда одинаковые.\n"
    "Остальные могут доиграть до конца следующего дня. "
    "Тем, кто финиширует позже, засчитывается только личное прохождение. "
    "Во вторую полночь после первого финиша карта закроется и для всей группы откроется следующая.",
)


def update_rules(apps, schema_editor):
    posts = apps.get_model("posts", "Post").objects.using(schema_editor.connection.alias)
    posts.filter(
        is_rules=True, author_id=None, title="Правила лабиринта", body=ORIGINAL, revision=15,
    ).update(body=RULES, revision=16)


class Migration(migrations.Migration):
    dependencies = [("posts", "0017_extra_day_rules")]
    operations = [migrations.RunPython(update_rules, migrations.RunPython.noop)]
