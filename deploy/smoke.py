"""Read-only public release checks. No account or password required."""
import argparse
import json
import re
from http.client import HTTPSConnection


def check(domain: str):
    def get(path: str, expected=200):
        connection = HTTPSConnection(domain, timeout=10)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            body = response.read()
            if response.status != expected:
                raise RuntimeError(f"{path} вернул HTTP {response.status}, ожидался {expected}")
            return body, response.headers
        finally:
            connection.close()

    index, headers = get("/")
    script = re.search(rb'src="(/assets/[^"]+\.js)"', index)
    if not script or not headers.get("Strict-Transport-Security"):
        raise RuntimeError("Проверьте сборку и настройки HTTPS.")
    js, js_headers = get(script[1].decode())
    if not js or "javascript" not in js_headers.get("Content-Type", ""):
        raise RuntimeError("Вместо JavaScript сервер отдал другой тип файла.")
    if get("/backpack")[0] != index:
        raise RuntimeError("Прямой переход к рюкзаку не работает.")
    get("/api/health/")
    if json.loads(get("/api/ready/")[0]) != {"ready": True}:
        raise RuntimeError("Сервер не готов.")
    get("/api/game/", 401)
    for path in ("/api/docs/", "/api/schema/", "/admin/", "/media/", "/.env"):
        get(path, 404)
    cookie = get("/api/auth/csrf/", 204)[1].get("Set-Cookie", "")
    if "csrftoken=" not in cookie or "secure" not in cookie.lower():
        raise RuntimeError("Не получен защищённый CSRF cookie.")
    print("Сайт, HTTPS, маршрутизация, API и подключение к игровой базе проверены.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Проверка сайта после установки")
    parser.add_argument("domain")
    check(parser.parse_args().domain)
