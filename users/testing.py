from django.apps.registry import Apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase
from rest_framework_simplejwt.tokens import AccessToken

from .models import Role, User


def bearer_client(user: User) -> Client:
    return Client(headers={"Authorization": f"Bearer {AccessToken.for_user(user)}"})


class RoleTransactionTestCase(TransactionTestCase):
    @classmethod
    def tearDownClass(cls) -> None:
        # После flush восстанавливаем роли из миграций для других тестов и --keepdb.
        try:
            Role.objects.bulk_create(
                [Role(code=code) for code in Role.Code.values], ignore_conflicts=True
            )
        finally:
            super().tearDownClass()


class UserMigrationTestCase(TestCase):
    def migrate_to(self, name: str) -> Apps:
        # TestCase объединяет все шаги в одну транзакцию. Перед DDL в PostgreSQL
        # выполняем отложенные проверки внешних ключей предыдущего шага.
        connection.check_constraints()
        return MigrationExecutor(connection).migrate([("users", name)]).apps
