from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def rename_codes(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    db = schema_editor.connection.alias
    avatars = apps.get_model("users", "UserAvatar").objects.using(db)
    avatars.filter(accessory="curled_mustache").update(accessory="wizard_beard")
    avatars.filter(frame="bronze").update(frame="gold")
    avatars.filter(frame="amber").update(frame="stone")
    # При откате только этой миграции привязка из 0015 остаётся в базе.
    bindings = apps.get_model("users", "PersonalAvatarBinding").objects.using(db)
    avatars.filter(user_id__in=bindings.values("owner_id")).update(frame="moss")


def restore_codes(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    avatars = apps.get_model("users", "UserAvatar").objects.using(schema_editor.connection.alias)
    avatars.filter(accessory="wizard_beard").update(accessory="curled_mustache")
    avatars.filter(frame__in=("gold", "moss")).update(frame="bronze")
    avatars.filter(frame="stone").update(frame="amber")


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0015_personal_avatar_binding"),
    ]

    operations = [
        migrations.RunPython(rename_codes, restore_codes),
    ]
