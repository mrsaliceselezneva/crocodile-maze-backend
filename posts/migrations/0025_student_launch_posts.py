from datetime import datetime, timedelta, timezone

from django.db import migrations, models
from django.utils.timezone import now


# Дата публикации памяток в игровом часовом поясе. Не зависит от дня запуска миграции.
DAY_START = datetime(2026, 12, 23, tzinfo=timezone(timedelta(hours=4)))


def notify_students(apps, schema_editor):
    posts = apps.get_model("posts", "Post").objects.using(schema_editor.connection.alias)
    # Посты после запуска уведомлений уже обрабатываются штатно. Отметки чтения сохраняем.
    posts.filter(
        is_rules=False, notify=False, student_notice_at__isnull=True,
        created_at__gte=DAY_START, created_at__lt=DAY_START + timedelta(days=1),
    ).update(student_notice_at=now())


class Migration(migrations.Migration):
    dependencies = [("posts", "0024_post_notifications")]

    operations = [
        migrations.AddField(
            model_name="post",
            name="student_notice_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="Время уведомления учеников"),
        ),
        migrations.RunPython(notify_students, migrations.RunPython.noop),
    ]
