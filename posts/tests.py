from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from importlib import import_module
from threading import Barrier

from django.apps import apps
from django.db import IntegrityError, connection, connections, transaction
from django.test import Client, TestCase, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from drf_spectacular.generators import SchemaGenerator

from users.models import Role, User
from users.testing import RoleTransactionTestCase, bearer_client

from .models import Post

POSTS = "/api/posts/"
JSON = "application/json"
NEWS = import_module("posts.migrations.0021_maneuvers_and_history")
ADVENTURES = import_module("posts.migrations.0022_adventures")
GUIDES = import_module("posts.migrations.0023_maze_guides")
CAMP_DAY = import_module("posts.migrations.0026_camp_day_rules")


class PostTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # После flush в TransactionTestCase при --keepdb миграции повторно не запускаются.
        if not Post.objects.filter(is_rules=True).exists():
            import_module("posts.migrations.0002_rules").publish_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0004_update_rules").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0005_combat_rules").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0006_game_rules").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0007_shared_encounters").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0008_merchant_rules").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0009_progression_rules").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0010_adventure_rules").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0011_group_loot_rules").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0012_dragon_hoard").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0013_dragon_logo").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0014_boss_rules").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0015_magic_rules").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0016_defeat_rules").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0017_extra_day_rules").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0018_squad_victory_rules").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0019_stat_bonuses_rules").update_rules(apps, connection.schema_editor())
            import_module("posts.migrations.0020_turn_and_memory_rules").update_rules(apps, connection.schema_editor())
            NEWS.update_rules(apps, connection.schema_editor())
            ADVENTURES.update_rules(apps, connection.schema_editor())
            GUIDES.update_rules(apps, connection.schema_editor())
            CAMP_DAY.update_rules(apps, connection.schema_editor())
        # Остальные тесты ленты работают с одной закреплённой записью.
        for news in (NEWS, ADVENTURES):
            Post.objects.filter(is_rules=False, author_id=None, title=news.TITLE, body=news.BODY).delete()
        for title, body in GUIDES.GUIDES:
            Post.objects.filter(is_rules=False, author_id=None, title=title, body=body).delete()
        cls.users = {
            code: User.objects.create_user(username=code.lower(), role=Role.objects.get(code=code))
            for code in ("STUDENT", "TEACHER", "ADMIN", "GUEST")
        }

    def setUp(self):
        self.client = bearer_client(self.users["ADMIN"])

    def test_seeded_rules_have_no_author_and_are_readable_by_permitted_roles(self):
        for role in ("STUDENT", "TEACHER", "ADMIN"):
            response = bearer_client(self.users[role]).get(POSTS)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertIn("no-store", response.headers["Cache-Control"])
            page = response.json()
            self.assertEqual(page["count"], 1)
            [rules] = page["results"]
            self.assertEqual(set(rules), {"id", "title", "body", "author", "created_at", "is_rules", "revision"})
            self.assertEqual(rules["revision"], 22)
            for detail in (
                "На картах с дверями ищи ключ с тем же знаком. Он доступен до двери.",
                "Отряду хватит одного, после прохода он будет у всех.",
                "Если отряды включены, видны аватары всех на твоей клетке.",
                "Нажми на аватар, чтобы узнать хендл и пригласить свободного игрока в отряд.",
                "Без лидера все подтверждают шаг или открытие сундука.",
                "Двумя голосами выберите лидера, и он будет ходить и открывать сундуки за всех.",
                "Остальные голосуют стрелками и оставляют личные пометки лидеру.",
                "Вне боя передай вещь с согласия товарища.",
                "На ответ 5 минут. Последнее оружие отдать нельзя.",
                "Подвижный враг оставляет следы на пройденных клетках.",
                "Их число — корень из радиуса с округлением вниз.",
                "Некромант крадёт здоровье при ударе. Свитки некромантии тратят ману и 1 ед. здоровья.",
                "«Кража жизни» вернёт столько здоровья, сколько потерял враг.",
                "«Костяной щит» поглотит до 2 урона от первого попадания на следующем ходу врага.",
                "На месте гибели игрока вся группа видит скелет до конца этой карты.",
                "Здесь вне боя используй «Поднять скелета». Он ударит до трёх раз в конце твоих ходов.",
                "Каждый удар наносит 2 урона за 1 ед. твоего здоровья. Кости на карте останутся.",
                "Бонусы за базовые характеристики",
                "Каждые 10 единиц силы дают одну ячейку рюкзака сверх трёх.",
                "Каждые 10 единиц ловкости дают один шаг в день без баллов.",
                "Новый шаг получаешь сразу при достижении 10, 20 и т. д., затем в полночь.",
                "Мини-карта показывает текущую клетку и ещё одну пройденную за каждые 10 интеллекта.",
                "Пройденный путь зелёный, развилки бледно-зелёные.",
                "В книге четыре ячейки", "Заклинания тратят ману без затрат действий",
                "Страх запрещает атаку на одно действие", "«Пропустить ход» можно сразу",
                "После быстрой карты можно «Пропустить оставшийся ход».",
                "место шлема или ботинок", "Критическая удача даёт тебе 20",
                "Для маны так же", "Отдельно выпадает один свиток",
                "бесплатно вернёшься с полным запасом здоровья и маны",
                "Шаги, вещи, награды и интеллект сохранятся.",
                "Мини-карта покажет только твою клетку.",
                "С момента поражения до ближайшей полуночи нельзя ходить ни на одной карте.",
                "Если нажмёшь кнопку после полуночи, сможешь ходить сразу.",
                "Если первым финиширует отряд, победа и время финиша общие для всех его участников.",
                "Остальные могут доиграть до конца следующего дня для личного зачёта.",
                "Во вторую полночь после первого финиша карта закроется",
            ):
                self.assertIn(detail, rules["body"])
            self.assertIn("Босс патрулирует без погони", rules["body"])
            self.assertIn("четыре действия за ход", rules["body"])
            self.assertIn("предмет, золото и баллы развития", rules["body"])
            self.assertGreater(rules["id"], 0)
            self.assertTrue(rules["is_rules"])
            self.assertEqual(rules["title"], "Правила лабиринта")
            self.assertIsNone(rules["author"])
            self.assertTrue(rules["body"].strip())
            self.assertIn("После шага ты смотришь в сторону движения.", rules["body"])
            self.assertIn("Верхняя стрелка ведёт вперёд", rules["body"])
            self.assertIn("нижняя разворачивает тебя и возвращает на предыдущую клетку", rules["body"])
            self.assertIn("У торговца можно покупать вещи за золото.", rules["body"])
            self.assertIn("У каждого торговца один запас на всех игроков.", rules["body"])
            self.assertIn("В полночь торговцы обновляют ассортимент независимо друг от друга", rules["body"])
            self.assertIn("либо два маленьких зелья, либо два больших", rules["body"])
            self.assertIn("В полночь игра начинает начислять шаги", rules["body"])
            self.assertIn("у всей группы общие противники, включая мимиков", rules["body"])
            self.assertIn("исчезает для всех и возвращается в полночь", rules["body"])
            self.assertIn("войти на эту клетку нельзя", rules["body"])
            self.assertIn("Иногда сундук отдаёт оружие без боя", rules["body"])
            for outdated in ("по Москве", "московск", "местному времени", "UTC", "всё же войти", "свой бой"):
                self.assertNotIn(outdated, rules["body"])
            self.assertNotIn("двух зелий здоровья и трёх случайных предметов", rules["body"])
            self.assertNotIn("«Завершить ход»", rules["body"])
            self.assertNotIn("разведанные проходы сохранятся", rules["body"])
            self.assertIn("одну ячейку, стоит 4 золотых и восстанавливает 2 единицы здоровья", rules["body"])
            self.assertIn("Большое — две ячейки рюкзака, 8 золотых и 5 единиц здоровья", rules["body"])
            self.assertIn("оружие, броня или щиты, торговец трижды выбирает", rules["body"])
            self.assertIn("по вещи. Возможны повторы.", rules["body"])
            for phrase in ("остаются зелья и палатка", "одна палатка за 10 золотых", "В рюкзаке три ячейки",
                           "На любой странице нажми на крокодила, чтобы увидеть дракона.",
                           "Он растёт по рекорду и меняет облик на каждом рубеже.",
                           "один раз на всю группу", "10 × 20 даёт 3 шага",
                           "для всей группы откроется следующая"):
                self.assertIn(phrase, rules["body"])
            self.assertNotIn("На главной дракон", rules["body"])
            self.assertIn("Покупай поштучно. Редкость, урон, защита и эффекты повышают цену.", rules["body"])
            self.assertIn("Дорогие вещи попадаются реже.", rules["body"])
            self.assertIn("В бою это одно быстрое действие", rules["body"])
            self.assertIn("зелье вернёт её и израсходуется целиком", rules["body"])
            self.assertIn("При интеллекте 3, 5, 7 и дальше каждые два уровня зелья", rules["body"])
            self.assertIn("При силе 3, 5, 7 и дальше каждые два уровня щит", rules["body"])
            self.assertIn("награды за все пропущенные дни по порядку", rules["body"])
            self.assertIn("Костёр сразу восполнит всю ману.", rules["body"])
            self.assertIn("Встреть полночь на его клетке, чтобы вернуть всё здоровье.", rules["body"])
            self.assertIn("Сохранение меняет только точку возврата.", rules["body"])
            self.assertNotIn("У костра здоровье полностью восстанавливается.", rules["body"])
            self.assertIn("Если учитель пригласил тебя в группу", rules["body"])
            self.assertIn("5 единиц здоровья, а сила, ловкость и интеллект равны 1", rules["body"])
            self.assertIn("наведи курсор на баланс или аватар, на телефоне нажми", rules["body"])
            self.assertIn("В панели профиля видны свободные баллы развития", rules["body"])
            self.assertIn("1–4 улучшение стоит 5 баллов, при 5–9 — 6 баллов, при 10–14 — 7 баллов", rules["body"])
            self.assertIn("С 5 до 6 здоровья или маны нужно 6 баллов, с 10 до 11 — 7.", rules["body"])
            self.assertIn("Раны и бонусы от вещей на цену не влияют", rules["body"])
            for outdated in ("«Баланс и начисления»", "За 10 баллов", "с 1 до 6", "с 10 до 20"):
                self.assertNotIn(outdated, rules["body"])
            self.assertIn("кубик с 20 гранями (d20)", rules["body"])
            self.assertIn("критический удар с двойным уроном", rules["body"])
            self.assertIn("Побег стоит два действия.", rules["body"])
            self.assertIn("Защита при успехе даёт +3 на весь ответный ход", rules["body"])
            self.assertIn("Уклонение при успехе снижает урон первого удара на 2", rules["body"])
            self.assertIn("Промах тратит попытку", rules["body"])
            self.assertIn("60% при равной силе", rules["body"])
            self.assertIn("65% при равной ловкости", rules["body"])
            self.assertIn("40%, если твой интеллект равен силе врага", rules["body"])
            self.assertIn("в рюкзаке — на 2 и 3 соответственно", rules["body"])
            self.assertNotIn("уклониться — 60%", rules["body"])
            self.assertNotIn("ловкость помогает стрелять из лука, уклоняться и убегать", rules["body"].lower())
            self.assertIn("больше 72 часов", rules["body"])
            self.assertIn("5 шагов и 5 баллов", rules["body"])
            self.assertIn("365 дней ещё +0,4", rules["body"])
            self.assertIn("За каждый день серии до седьмого", rules["body"])
            self.assertIn("Шаги от администратора не дают баллов", rules["body"])
            self.assertIn("Выбери карту нажатием, свайпом или стрелками", rules["body"])
            self.assertIn("нажми кнопку под веером", rules["body"])
            self.assertIn("Два удара кинжалом — два броска", rules["body"])
            self.assertIn("Твоё здоровье показано числами, а здоровье монстра — сердцами", rules["body"])
            self.assertIn("Больше двух третей — три сердца", rules["body"])
            self.assertIn("«Вернуться к костру»", rules["body"])
            self.assertIn("«Вернуться на старт»", rules["body"])
            self.assertIn("Умный монстр учится на боях с тобой", rules["body"])
            self.assertNotIn("и наносит два урона", rules["body"])
            self.assertNotIn("прода", rules["body"])
            self.assertLessEqual(len(rules["body"]), 10_000)
            self.assertEqual(datetime.fromisoformat(rules["created_at"]).utcoffset(), timedelta(hours=4))
        with self.assertRaises(IntegrityError), transaction.atomic():
            Post.objects.create(title="Другие правила", body="Текст", is_rules=True)

    def test_rules_migration_only_rewrites_untouched_system_post(self):
        for revision, previous, current in (
            (1, "0002_rules", "0004_update_rules"),
            (2, "0004_update_rules", "0005_combat_rules"),
            (3, "0005_combat_rules", "0006_game_rules"),
            (4, "0006_game_rules", "0007_shared_encounters"),
            (5, "0007_shared_encounters", "0008_merchant_rules"),
            (6, "0008_merchant_rules", "0009_progression_rules"),
            (7, "0009_progression_rules", "0010_adventure_rules"),
            (8, "0010_adventure_rules", "0011_group_loot_rules"),
            (9, "0011_group_loot_rules", "0012_dragon_hoard"),
            (10, "0012_dragon_hoard", "0013_dragon_logo"),
            (11, "0013_dragon_logo", "0014_boss_rules"),
            (12, "0014_boss_rules", "0015_magic_rules"),
            (13, "0015_magic_rules", "0016_defeat_rules"),
            (14, "0016_defeat_rules", "0017_extra_day_rules"),
            (15, "0017_extra_day_rules", "0018_squad_victory_rules"),
            (16, "0018_squad_victory_rules", "0019_stat_bonuses_rules"),
            (17, "0019_stat_bonuses_rules", "0020_turn_and_memory_rules"),
            (18, "0020_turn_and_memory_rules", "0021_maneuvers_and_history"),
            (19, "0021_maneuvers_and_history", "0022_adventures"),
            (20, "0022_adventures", "0023_maze_guides"),
            (21, "0023_maze_guides", "0026_camp_day_rules"),
        ):
            migration = import_module(f"posts.migrations.{current}")
            seed = import_module(f"posts.migrations.{previous}").RULES.strip()
            original = {
                "title": "Правила лабиринта", "body": seed, "author_id": None,
                "revision": revision, "is_rules": True,
            }
            for edits in (
                {"title": "Договорённости"}, {"body": seed + "\nМои правки"},
                {"revision": revision + 1}, {"author_id": self.users["ADMIN"].pk}, {"is_rules": False},
            ):
                with self.subTest(migration=current, fields=list(edits)):
                    expected = {**original, **edits}
                    Post.objects.update(**expected)
                    migration.update_rules(apps, connection.schema_editor())
                    self.assertEqual(Post.objects.values(*expected).get(), expected)
            Post.objects.update(**original)
            before = Post.objects.values().get()
            migration.update_rules(apps, connection.schema_editor())
            migration.update_rules(apps, connection.schema_editor())
            self.assertEqual(Post.objects.values().get(), {
                **before, "body": migration.RULES, "revision": revision + 1,
            })
        Post.objects.all().delete()
        for name in (
            "0004_update_rules", "0005_combat_rules", "0006_game_rules",
            "0007_shared_encounters", "0008_merchant_rules", "0009_progression_rules", "0010_adventure_rules", "0011_group_loot_rules",
            "0012_dragon_hoard", "0013_dragon_logo", "0014_boss_rules", "0015_magic_rules", "0016_defeat_rules",
            "0017_extra_day_rules", "0018_squad_victory_rules", "0019_stat_bonuses_rules", "0020_turn_and_memory_rules",
            "0021_maneuvers_and_history", "0022_adventures", "0023_maze_guides", "0026_camp_day_rules",
        ):
            import_module(f"posts.migrations.{name}").update_rules(apps, connection.schema_editor())
            self.assertFalse(Post.objects.exists())

    def test_maneuvers_announcement_is_separate_visible_once_and_preserves_edits(self):
        user_post = Post.objects.create(title=NEWS.TITLE, body="Заметки", author=self.users["ADMIN"])
        NEWS.publish_news(apps, connection.schema_editor())
        NEWS.publish_news(apps, connection.schema_editor())
        rules, news, personal = bearer_client(self.users["STUDENT"]).get(POSTS).json()["results"]
        self.assertTrue(rules["is_rules"])
        self.assertEqual((personal["id"], personal["body"]), (user_post.pk, "Заметки"))
        self.assertFalse(news["is_rules"])
        self.assertIsNone(news["author"])
        self.assertEqual(news["title"], "Защита, уклонение и побег. История начислений")
        self.assertLessEqual(len(news["body"]), 10_000)
        for phrase in ("кинжалом", "«Защита»", "«Уклонение»", "Побег", "«%»", "«История баллов»", "Codeforces"):
            self.assertIn(phrase, news["body"])
        entry = Post.objects.filter(pk=news["id"])
        entry.update(body="Поправка", revision=2)
        NEWS.publish_news(apps, connection.schema_editor())
        self.assertEqual(Post.objects.count(), 3)
        self.assertEqual(entry.values_list("body", "revision").get(), ("Поправка", 2))

    def test_adventures_news_keeps_previous_announcement_and_maneuver_rules(self):
        old_news = Post.objects.create(title=NEWS.TITLE, body=NEWS.BODY)
        ADVENTURES.publish_news(apps, connection.schema_editor())
        ADVENTURES.publish_news(apps, connection.schema_editor())
        feed = bearer_client(self.users["STUDENT"]).get(POSTS).json()
        rules, news, previous = feed["results"]
        self.assertEqual((previous["id"], previous["body"]), (old_news.pk, NEWS.BODY))
        for key in ("Бросок кубика", "Уклонение и побег"):
            self.assertIn(NEWS.SECTIONS[key], rules["body"])
        self.assertFalse(news["is_rules"])
        self.assertIsNone(news["author"])
        self.assertEqual(news["title"], "Двери и ключи, следы монстров и некромантия")
        for phrase in ("Отряды", "«Передать»", "«Выбрать лидера»", "«Костяной щит»", "«Поднять скелета»",
                       "«Кража жизни»", "«Двери и ключи»", "«Разрешить отряды»"):
            self.assertIn(phrase, news["body"])
        Post.objects.filter(pk=news["id"]).update(body="Правки учителя", revision=2)
        ADVENTURES.publish_news(apps, connection.schema_editor())
        self.assertEqual(Post.objects.count(), 3)
        self.assertEqual(Post.objects.get(pk=news["id"]).body, "Правки учителя")

    def test_two_guides_are_separate_and_keep_rules_and_previous_news(self):
        NEWS.publish_news(apps, connection.schema_editor())
        ADVENTURES.publish_news(apps, connection.schema_editor())
        previous = list(Post.objects.values())
        GUIDES.publish_guides(apps, connection.schema_editor())
        GUIDES.publish_guides(apps, connection.schema_editor())
        self.assertEqual(list(Post.objects.filter(pk__in=[row["id"] for row in previous]).values()), previous)
        for role in ("STUDENT", "TEACHER", "ADMIN"):
            page = bearer_client(self.users[role]).get(POSTS).json()
            self.assertEqual(page["count"], 5)
            rules, movement, monsters, adventures, news = page["results"]
            self.assertTrue(rules["is_rules"])
            self.assertEqual((adventures["title"], news["title"]), (ADVENTURES.TITLE, NEWS.TITLE))
            for guide in (movement, monsters):
                self.assertIsNone(guide["author"])
                self.assertFalse(guide["is_rules"])
                self.assertEqual(guide["revision"], 1)
                self.assertLessEqual(len(guide["body"]), 10_000)
            self.assertEqual(movement["title"], GUIDES.MOVEMENT_TITLE)
            self.assertEqual(monsters["title"], GUIDES.MONSTERS_TITLE)
            for text in ("Нажми →", "Нажми ↑", "Нажми ←", "Нажми ↓", "10 единиц интеллекта",
                         "Один переход стоит один шаг", "ключ с таким же рисунком"):
                self.assertIn(text, movement["body"])
            for text in ("Неподвижный монстр", "Подвижный монстр", "Умный монстр", "Босс",
                         "четыре действия", "квадратный корень", "сундук с мимиком", "без боя", "Чем дороже оружие"):
                self.assertIn(text, monsters["body"])
            self.assertIn("20 монет — 1%", monsters["body"])

    def test_guide_publication_preserves_personal_posts_and_edited_system_copy(self):
        private_author = self.users["ADMIN"]
        personal = Post.objects.create(title=GUIDES.MOVEMENT_TITLE, author=private_author, body="Свои примеры")
        edited = Post.objects.create(title=GUIDES.MONSTERS_TITLE, body="Новые правила группы", revision=2)
        GUIDES.publish_guides(apps, connection.schema_editor())
        GUIDES.publish_guides(apps, connection.schema_editor())
        self.assertEqual(Post.objects.count(), 4)
        self.assertEqual(Post.objects.get(pk=personal.pk).body, "Свои примеры")
        self.assertEqual(Post.objects.get(pk=edited.pk).body, "Новые правила группы")
        self.assertTrue(Post.objects.filter(author_id=None, body=GUIDES.MOVEMENT_BODY).exists())

    def test_authentication_and_admin_only_publication(self):
        session = Client()
        session.force_login(self.users["ADMIN"])
        for client, expected in (
            (Client(), 401), (session, 401), (bearer_client(self.users["GUEST"]), 403),
        ):
            self.assertEqual(client.get(POSTS).status_code, expected)
            self.assertEqual(client.post(POSTS, {}, content_type=JSON).status_code, expected)
        for role in ("STUDENT", "TEACHER"):
            client = bearer_client(self.users[role])
            result = client.post(POSTS, {"title": "Новости", "body": "Всем привет"}, content_type=JSON)
            self.assertEqual(result.status_code, 403)
        User.objects.filter(pk=self.users["ADMIN"].pk).update(role=self.users["TEACHER"].role)
        self.assertEqual(self.client.post(POSTS, {}, content_type=JSON).status_code, 403)
        self.assertEqual(Post.objects.count(), 1)

    def test_author_is_session_user_and_text_preserves_line_breaks(self):
        result = self.client.post(POSTS, {
            "title": "  Новая карта ", "body": "  Группа 7А\n\nОткрыли лабиринт.  ",
        }, content_type=JSON)
        self.assertEqual(result.status_code, 201, result.content)
        data = result.json()
        self.assertEqual(data["title"], "Новая карта")
        self.assertEqual(data["body"], "Группа 7А\n\nОткрыли лабиринт.")
        self.assertEqual(data["author"], self.users["ADMIN"].username)
        self.assertFalse(data["is_rules"])
        self.assertEqual(Post.objects.get(pk=data["id"]).author_id, self.users["ADMIN"].pk)
        page = bearer_client(self.users["STUDENT"]).get(POSTS).json()
        self.assertEqual(page["count"], 2)
        self.assertTrue(page["results"][0]["is_rules"])
        self.assertEqual(page["results"][1], data)
        self.assertEqual(data["revision"], 1)

    def test_only_title_and_body_accepted_with_strict_lengths_and_types(self):
        valid = {"title": "а" * 150, "body": "я" * 10_000}
        for data in (
            {}, {"title": "Новости"}, {"body": "Текст"}, {**valid, "title": "а" * 151},
            {**valid, "body": "я" * 10_001}, {**valid, "title": 5}, {**valid, "body": 3.14},
            {**valid, "title": " \t"}, {**valid, "body": " \n "}, {**valid, "body": None},
            {**valid, "author": "other"}, {**valid, "author_id": self.users["ADMIN"].pk},
            {**valid, "id": 100}, {**valid, "created_at": "2027-01-01"}, {**valid, "is_rules": True},
            {**valid, "revision": 1},
        ):
            with self.subTest(fields=list(data)):
                self.assertEqual(self.client.post(POSTS, data, content_type=JSON).status_code, 400)
        self.assertEqual(Post.objects.count(), 1)
        self.assertEqual(self.client.post(POSTS, valid, content_type=JSON).status_code, 201)

    def test_pagination_newest_first_and_no_per_author_queries(self):
        for index in range(12):
            Post.objects.create(title=str(index), body="Текст", author=self.users["ADMIN"])
        Post.objects.update(created_at=Post.objects.first().created_at)
        with CaptureQueriesContext(connection) as calls:
            page = self.client.get(POSTS).json()
        self.assertEqual(page["count"], 13)
        self.assertTrue(page["results"][0]["is_rules"])
        self.assertEqual([row["title"] for row in page["results"][1:]], [str(i) for i in range(11, 2, -1)])
        with self.assertNumQueries(len(calls)):
            second = self.client.get(POSTS, {"page": 2, "page_size": 10}).json()
        self.assertEqual([row["title"] for row in second["results"]], ["2", "1", "0"])
        self.assertEqual(self.client.get(POSTS, {"page": 3}).json(), {"count": 13, "results": []})
        for params in ({"page_size": 0}, {"page_size": 101}, {"page": "1.0"}, {"page": -1}, {"unknown": "x"}):
            self.assertEqual(self.client.get(POSTS, params).status_code, 400)

    def test_rules_can_be_renamed_rewritten_as_plain_text_and_removed(self):
        original = self.client.get(POSTS).json()["results"][0]
        url = f"{POSTS}{original['id']}/"
        # У обычной записи может быть прежний заголовок правил.
        other = self.client.post(
            POSTS, {"title": original["title"], "body": "Новости"}, content_type=JSON,
        ).json()
        text = {"title": "Начинаем!", "body": "Любой текст\n\n# Без разбора <b>тегов</b>"}
        result = self.client.patch(url + f"?revision={original['revision']}", text, content_type=JSON)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json(), {**original, **text, "revision": original["revision"] + 1})
        page = self.client.get(POSTS, {"page_size": 1}).json()
        self.assertEqual(page, {"count": 2, "results": [result.json()]})
        self.assertEqual(self.client.get(POSTS, {"page_size": 1, "page": 2}).json()["results"], [other])
        current_url = url + f"?revision={result.json()['revision']}"
        deleted = self.client.delete(current_url)
        self.assertEqual((deleted.status_code, deleted.content), (204, b""))
        self.assertEqual(self.client.get(POSTS).json(), {"count": 1, "results": [other]})
        self.assertEqual(self.client.patch(current_url, text, content_type=JSON).status_code, 404)
        self.assertEqual(self.client.delete(current_url).status_code, 404)

    def test_other_admin_can_edit_and_delete_without_changing_author_or_losing_edits(self):
        admin = User.objects.create_user(username="editor", role=self.users["ADMIN"].role)
        editor = bearer_client(admin)
        original = self.client.post(POSTS, {"title": "Новости", "body": "Текст"}, content_type=JSON).json()
        url = f"{POSTS}{original['id']}/"
        first = editor.patch(url + "?revision=1", {"body": "  Новый текст  "}, content_type=JSON)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), {**original, "body": "Новый текст", "revision": 2})
        stale = self.client.patch(url + "?revision=1", {"title": "Итоги"}, content_type=JSON)
        self.assertEqual(stale.status_code, 409)
        self.assertIn("detail", stale.json())
        self.assertEqual(self.client.delete(url + "?revision=1").status_code, 409)
        self.assertEqual(self.client.get(POSTS).json()["results"][1], first.json())
        self.assertEqual(editor.delete(url + "?revision=2").status_code, 204)
        self.assertTrue(Post.objects.get().is_rules)

    def test_only_admin_can_change_or_delete_posts(self):
        post = Post.objects.get()
        url = f"{POSTS}{post.pk}/?revision={post.revision}"
        for role in (None, "STUDENT", "TEACHER", "GUEST"):
            client = bearer_client(self.users[role]) if role else Client()
            status = 403 if role else 401
            self.assertEqual(client.patch(url, {"title": "Новое"}, content_type=JSON).status_code, status)
            self.assertEqual(client.delete(url).status_code, status)
        User.objects.filter(pk=self.users["ADMIN"].pk).update(role=self.users["TEACHER"].role)
        self.assertEqual(self.client.patch(url, {"title": "Новое"}, content_type=JSON).status_code, 403)
        self.assertEqual(self.client.delete(url).status_code, 403)
        self.assertEqual(Post.objects.get().revision, post.revision)

    def test_revision_and_patch_validation_do_not_modify_the_post(self):
        original = self.client.get(POSTS).json()
        post = Post.objects.get()
        url = f"{POSTS}{post.pk}/"
        for params in ("", "?revision=", "?revision=0", "?revision=1.0", "?revision=1&revision=1",
                       "?revision=1&extra=1", "?revision=2147483648"):
            with self.subTest(params=params):
                result = self.client.patch(url + params, {"title": "Изменить"}, content_type=JSON)
                self.assertEqual(result.status_code, 400)
                self.assertEqual(self.client.delete(url + params).status_code, 400)
        for data in (
            {}, {"title": "  "}, {"body": "\t"}, {"title": "я" * 151}, {"body": "а" * 10_001},
            {"title": 123}, {"body": None}, {"title": "Новое", "is_rules": False},
            {"author_id": self.users["ADMIN"].pk}, {"author": "admin"}, {"revision": 2},
            {"created_at": "2027-01-01"}, {"id": 1},
        ):
            with self.subTest(fields=list(data)):
                result = self.client.patch(url + f"?revision={post.revision}", data, content_type=JSON)
                self.assertEqual(result.status_code, 400)
        self.assertEqual(self.client.get(POSTS).json(), original)

    def test_schema_has_list_create_patch_and_delete(self):
        paths = SchemaGenerator().get_schema(public=True)["paths"]
        operations = paths[POSTS]
        self.assertEqual(set(operations), {"get", "post"})
        for verb, status in (("get", "200"), ("post", "201")):
            self.assertEqual(operations[verb]["security"], [{"jwtAuth": []}])
            self.assertTrue({status, "400", "401", "403"} <= operations[verb]["responses"].keys())
        detail = paths[POSTS + "{id}/"]
        self.assertEqual(set(detail), {"patch", "delete"})
        for verb, status in (("patch", "200"), ("delete", "204")):
            self.assertEqual(detail[verb]["security"], [{"jwtAuth": []}])
            self.assertTrue({status, "400", "401", "403", "404", "409"} <= detail[verb]["responses"].keys())
            version = next(p for p in detail[verb]["parameters"] if p["name"] == "revision")
            self.assertEqual((version["in"], version["required"]), ("query", True))


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentPostTests(RoleTransactionTestCase):
    def test_only_one_admin_can_save_the_same_revision(self):
        role = Role.objects.get(code="ADMIN")
        admins = [User.objects.create_user(username=name, role=role) for name in ("first", "second")]
        post = Post.objects.create(title="Запись", body="Исходный текст", author=admins[0])
        barrier = Barrier(2, timeout=10)

        def update(admin):
            try:
                client = bearer_client(admin)
                barrier.wait()
                response = client.patch(f"{POSTS}{post.pk}/?revision=1", {"body": admin.username}, content_type=JSON)
                return response.status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(update, admins))
        self.assertCountEqual(statuses, [200, 409])
        post.refresh_from_db()
        self.assertEqual((post.revision, post.body, post.author), (2, admins[statuses.index(200)].username, admins[0]))
