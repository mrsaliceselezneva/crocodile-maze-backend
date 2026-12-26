import os
import secrets
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv

from .game_time import GAME_ZONE

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Боевой процесс получает переменные от systemd. Локальный .env в него не подмешиваем.
if os.environ.get("DJANGO_SETTINGS_MODULE") != "config.production":
    load_dotenv(BASE_DIR / ".env")

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY") or secrets.token_urlsafe(64)
DEBUG = True
ALLOWED_HOSTS: list[str] = []
ENABLE_INTERNAL_TOOLS = True

# Application definition

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "core.apps.CoreConfig",
    "rest_framework",
    "drf_spectacular",
    "users.apps.UsersConfig",
    "catalog.apps.CatalogConfig",
    "inventory.apps.InventoryConfig",
    "maze.apps.MazeConfig",
    "expeditions.apps.ExpeditionsConfig",
    "posts.apps.PostsConfig",
    "rest_framework_simplejwt.token_blacklist",
]

AUTH_USER_MODEL = "users.User"

# Сетка 200 × 200 с объектами и ID шаблонов может превысить стандартные 2,5 МиБ.
DATA_UPLOAD_MAX_MEMORY_SIZE = 4 * 1024 * 1024

REST_FRAMEWORK = {
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "users.authentication.SessionJWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
        "rest_framework.authentication.BasicAuthentication",
    ],
}

SIMPLE_JWT = {
    "SIGNING_KEY": os.environ["JWT_SIGNING_KEY"],
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=15),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=31),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
}

SPECTACULAR_SETTINGS = {
    "ENUM_NAME_OVERRIDES": {
        "CompanionKindEnum": "expeditions.progress.CompanionKind",
        "MonsterKindEnum": "catalog.models.MonsterKind",
        "CategoryEnum": "catalog.serializers.PLAYABLE_CATEGORIES",
        "InventoryCategoryEnum": "inventory.serializers.SNAPSHOT_CATEGORIES",
        "GameDirectionEnum": "expeditions.game_rules.DIRECTION_CHOICES",
        "SquadDirectionEnum": "expeditions.game_rules.SQUAD_DIRECTIONS",
        "MazeStatusEnum": "maze.models.MazeStatus",
        "MazeWriteStatusEnum": "maze.serializers.WRITABLE_STATUSES",
        "RoleEnum": "users.models.Role.Code",
        "GrantResourceEnum": "expeditions.models.StepGrant.Resource",
        "PotionResourceEnum": ["health", "mana"],
        "UserCreationRoleEnum": "users.management_serializers.ADMISSION_ROLE_CHOICES",
    },
    "TITLE": "API Crocodile Maze",
    "DESCRIPTION": "API проекта Crocodile Maze",
    "VERSION": "1.0.0",
}

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# Отдельную службу начислений и локальные демо можно запускать без встроенной очереди.
CODEFORCES_AUTOSTART = os.getenv("CODEFORCES_AUTOSTART", "1").strip().lower() not in {"0", "false", "no", "off"}

# Database
# https://docs.djangoproject.com/en/6.0/ref/settings/#databases

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("DB_NAME"),
        "USER": os.getenv("DB_USER"),
        "PASSWORD": os.getenv("DB_PASSWORD", ""),
        "HOST": os.getenv("DB_HOST"),
        "PORT": os.getenv("DB_PORT"),
    }
}

# Password validation
# https://docs.djangoproject.com/en/6.0/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
    {"NAME": "users.validators.PasswordCharactersValidator"},
]

# Internationalization
# https://docs.djangoproject.com/en/6.0/topics/i18n/

LANGUAGE_CODE = "en-us"

TIME_ZONE = GAME_ZONE.key

USE_I18N = True

USE_TZ = True

# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/6.0/howto/static-files/

STATIC_URL = "static/"

# Изображения каталога выдаёт защищённый API, без публичного MEDIA_URL.
MEDIA_ROOT = BASE_DIR / "media"
