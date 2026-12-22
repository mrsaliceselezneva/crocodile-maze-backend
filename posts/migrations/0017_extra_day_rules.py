from importlib import import_module

from django.db import migrations


ORIGINAL = import_module("posts.migrations.0016_defeat_rules").RULES
RULES = ORIGINAL.replace(
    "Первый на финише побеждает. В полночь карта закроется и для всей группы, включая победителя, откроется следующая.",
    "Первый на финише побеждает. Остальные могут доиграть до конца следующего дня. "
    "Во вторую полночь после первого финиша карта закроется и для всей группы, включая победителя, откроется следующая.",
)


def update_rules(apps, schema_editor):
    posts = apps.get_model("posts", "Post").objects.using(schema_editor.connection.alias)
    posts.filter(
        is_rules=True, author_id=None, title="Правила лабиринта", body=ORIGINAL, revision=14,
    ).update(body=RULES, revision=15)


class Migration(migrations.Migration):
    dependencies = [("posts", "0016_defeat_rules")]
    operations = [migrations.RunPython(update_rules, migrations.RunPython.noop)]
