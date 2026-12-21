from django.core.checks import Error, Tags, register
from django.db import DatabaseError, connections


@register(Tags.database, deploy=True)
def check_database_locale(app_configs, databases=None, **kwargs):
    """Поиск и уникальность имён в проекте зависят от регистра кириллицы."""
    if not databases or "default" not in databases:
        return []
    try:
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT lower('ЯЁ'), upper('тест')")
            if cursor.fetchone() == ("яё", "ТЕСТ"):
                return []
    except DatabaseError:
        return [Error("Не удалось проверить соединение с базой игры.", id="maze.E001")]
    return [Error(
        "База не различает регистр кириллицы.",
        hint="Для новой базы выберите UTF-8 и локаль с поддержкой кириллицы, например en_US.UTF-8.",
        id="maze.E002",
    )]
