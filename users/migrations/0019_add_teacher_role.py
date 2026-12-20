from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def seed_teacher_role(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    roles = apps.get_model("users", "Role").objects.using(schema_editor.connection.alias)
    roles.get_or_create(code="TEACHER")


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0018_session_version"),
    ]

    operations = [
        migrations.AlterField(
            model_name="role",
            name="code",
            field=models.CharField(
                choices=[
                    ("ADMIN", "Администратор"),
                    ("TEACHER", "Учитель"),
                    ("STUDENT", "Ученик"),
                    ("GUEST", "Гость"),
                ],
                max_length=16,
                unique=True,
            ),
        ),
        migrations.RunPython(seed_teacher_role, migrations.RunPython.noop),
    ]
