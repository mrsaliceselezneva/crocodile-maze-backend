from django.conf import settings
from django.db import models


class Post(models.Model):
    title = models.CharField("Заголовок", max_length=150)
    body = models.TextField("Текст", max_length=10_000)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="posts",
        verbose_name="Автор",
    )
    created_at = models.DateTimeField("Опубликовано", auto_now_add=True)
    is_rules = models.BooleanField("Правила лабиринта", default=False)
    notify = models.BooleanField("Уведомлять о публикации", default=True, db_default=True)
    student_notice_at = models.DateTimeField("Время уведомления учеников", null=True, blank=True)
    revision = models.PositiveIntegerField("Версия", default=1)

    class Meta:
        ordering = ["-is_rules", "-created_at", "-id"]
        indexes = [models.Index(fields=ordering, name="posts_feed_order")]
        verbose_name = "Публикация"
        verbose_name_plural = "Публикации"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(title__regex=r"\S", body__regex=r"\S"), name="posts_nonempty",
            ),
            models.UniqueConstraint(
                fields=["is_rules"], condition=models.Q(is_rules=True), name="posts_single_rules",
            ),
        ]


class PostRead(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="post_reads")
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="reads")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "post"], name="posts_read_once"),
        ]
