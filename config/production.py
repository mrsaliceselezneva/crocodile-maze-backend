"""Настройки для одного публичного домена за локальным HTTPS-прокси."""
import re

from django.core.exceptions import ImproperlyConfigured

from .settings import *  # noqa: F403


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ImproperlyConfigured(f"Не задана переменная {name}.")
    return value


def _key(name: str) -> str:
    value = _required(name)
    if len(value) < 50 or len(set(value)) < 10 or value.startswith("django-insecure-"):
        raise ImproperlyConfigured(f"Сгенерируйте отдельный случайный ключ для {name}.")
    return value


DEBUG = False
ENABLE_INTERNAL_TOOLS = False
SECRET_KEY = _key("DJANGO_SECRET_KEY")
if _key("JWT_SIGNING_KEY") == SECRET_KEY:
    raise ImproperlyConfigured("Для Django и JWT нужны разные ключи.")

_domain = _required("MAZE_DOMAIN").lower()
if len(_domain) > 253 or not all(
    re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
    for label in _domain.split(".")
):
    raise ImproperlyConfigured("Укажите в MAZE_DOMAIN одно доменное имя без схемы и порта.")
ALLOWED_HOSTS = [_domain]
CSRF_TRUSTED_ORIGINS = [f"https://{_domain}"]
# Gunicorn слушает только loopback. Прокси перезаписывает этот заголовок.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_HSTS_SECONDS = 3600
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"

for _name in ("DB_USER", "DB_NAME"):
    _required(_name)
DATABASES["default"]["OPTIONS"] = {"connect_timeout": 5}
MEDIA_ROOT = Path(os.getenv("MEDIA_ROOT", "/var/lib/maze/media"))
STATIC_ROOT = Path(os.getenv("STATIC_ROOT", "/var/lib/maze/static"))
if not all(path.is_absolute() and path != Path("/") for path in (MEDIA_ROOT, STATIC_ROOT)):
    raise ImproperlyConfigured("Нужны абсолютные пути MEDIA_ROOT и STATIC_ROOT.")
if MEDIA_ROOT.resolve().is_relative_to(STATIC_ROOT.resolve()) or STATIC_ROOT.resolve().is_relative_to(MEDIA_ROOT.resolve()):
    raise ImproperlyConfigured("Каталоги MEDIA_ROOT и STATIC_ROOT должны быть раздельными.")

REST_FRAMEWORK = {**REST_FRAMEWORK, "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"]}
