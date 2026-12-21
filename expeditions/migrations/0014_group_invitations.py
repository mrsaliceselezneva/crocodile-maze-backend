from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("expeditions", "0013_shared_monsters"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="studygroup",
            name="teacher",
            field=models.ForeignKey(
                null=True, on_delete=models.SET_NULL, related_name="teaching_groups", to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="assignment",
            name="group",
            field=models.ForeignKey(
                null=True, on_delete=models.SET_NULL, related_name="assignments", to="expeditions.studygroup",
            ),
        ),
        migrations.AddConstraint(
            model_name="assignment",
            constraint=models.CheckConstraint(
                condition=models.Q(ended_at__isnull=False) | models.Q(group__isnull=False),
                name="assignment_active_has_group",
            ),
        ),
        migrations.AlterField(
            model_name="stepgrant",
            name="group",
            field=models.ForeignKey(null=True, on_delete=models.SET_NULL, to="expeditions.studygroup"),
        ),
        migrations.CreateModel(
            name="GroupInvitation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("group", models.ForeignKey(
                    on_delete=models.CASCADE, related_name="invitations", to="expeditions.studygroup",
                )),
                ("student", models.ForeignKey(
                    on_delete=models.CASCADE, related_name="group_invitations", to=settings.AUTH_USER_MODEL,
                )),
                ("teacher", models.ForeignKey(
                    on_delete=models.CASCADE, related_name="sent_invitations", to=settings.AUTH_USER_MODEL,
                )),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["group", "student"], name="group_invitation_unique_student"),
                    models.CheckConstraint(
                        condition=~models.Q(teacher=models.F("student")), name="group_invitation_distinct_users",
                    ),
                ],
            },
        ),
    ]
