"""
Живая проверка на одноразовом Mattermost (tests/live_stand.sh up): бот запускается
процессом из копии, люди нажимают кнопки и отправляют окна через настоящий API, окна
ловятся по вебсокету так же, как их получает браузер.

    LIVE_DIR=<папка стенда> BOT_PYTHON=<python с зависимостями> python tests/live_run.py
"""
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import requests
from websockets.sync.client import connect as ws_connect

DIR = os.environ.get("LIVE_DIR") or os.path.join(tempfile.gettempdir(), "birthdays_live")
BOT_DIR = os.path.join(DIR, "bot")
CFG = json.load(open(os.path.join(DIR, "live.json")))
API = CFG["url"] + "/api/v4"
ENV = dict(l.split("=", 1) for l in open(os.path.join(BOT_DIR, ".env")).read().splitlines() if "=" in l)
PY = os.environ.get("BOT_PYTHON", sys.executable)
SECRET = ENV["BUTTON_SECRET"]
BOT_URL = f"http://localhost:{CFG['bot_port']}"
TODAY = datetime.now(ZoneInfo(ENV["BOT_TZ"])).date()
LOG = os.path.join(DIR, "bot.log")
ok = bad = 0


def check(cond, name, extra=""):
    global ok, bad
    ok, bad = ok + bool(cond), bad + (not cond)
    print(("  ✓ " if cond else "  ✗ ") + name, "" if cond else extra, flush=True)


def wait(fn, timeout=20, step=0.5):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception:  # noqa: BLE001
            pass
        time.sleep(step)
    return None


def attachments_text(post):
    return "\n".join([post.get("message") or ""] + [a.get("text") or "" for a in
                                                     (post.get("props") or {}).get("attachments") or []])


def action_ids(post):
    return [a.get("id") for att in (post.get("props") or {}).get("attachments") or []
            for a in att.get("actions") or []]


def db(sql, *args):
    con = sqlite3.connect(f"file:{ENV['DB_PATH']}?mode=ro", uri=True)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


class User:
    def __init__(self, login):
        self.name, self.s = login, requests.Session()
        r = self.s.post(API + "/users/login", json={"login_id": login, "password": CFG["password"]})
        r.raise_for_status()
        self.token = r.headers["Token"]
        self.s.headers["Authorization"] = "Bearer " + self.token
        self.id = r.json()["id"]
        self.events = []

    def listen(self):
        url = CFG["url"].replace("http", "ws") + "/api/v4/websocket"

        def run():
            with ws_connect(url, additional_headers={"Authorization": "Bearer " + self.token}) as ws:
                for msg in ws:
                    self.events.append(json.loads(msg))
        threading.Thread(target=run, daemon=True).start()
        time.sleep(1)

    def dm(self, other_id):
        return self.s.post(API + "/channels/direct", json=[self.id, other_id]).json()["id"]

    def say(self, cid, message):
        self.s.post(API + "/posts", json={"channel_id": cid, "message": message}).raise_for_status()

    def posts(self, cid, user_id=None):
        d = self.s.get(f"{API}/channels/{cid}/posts", params={"per_page": 100}).json()
        out = [d["posts"][i] for i in reversed(d["order"])]
        return [p for p in out if user_id is None or p["user_id"] == user_id]

    def press(self, post_id, action_id, selected=None):
        body = {"selected_option": selected} if selected else {}
        return self.s.post(f"{API}/posts/{post_id}/actions/{action_id}", json=body)

    def dialog(self, since, timeout=15):
        """Окно, которое Mattermost прислал браузеру после since событий."""
        def find():
            for e in self.events[since:]:
                if e.get("event") == "open_dialog":
                    return json.loads(e["data"]["dialog"])
        return wait(find, timeout)

    def submit(self, dlg, submission, channel_id, state=None):
        return self.s.post(API + "/actions/dialogs/submit", json={
            "url": dlg["url"], "callback_id": dlg["dialog"]["callback_id"],
            "state": dlg["dialog"]["state"] if state is None else state,
            "channel_id": channel_id, "team_id": "", "submission": submission, "cancelled": False})


def newest_with(user, cid, action_id, bot_id):
    for p in reversed(user.posts(cid, bot_id)):
        if action_id in action_ids(p):
            return p
    return None


bot_proc = None


def start_bot(extra=None, ready=True):
    global bot_proc
    env = {**os.environ, **ENV, **(extra or {})}
    log = open(LOG, "a")
    p = subprocess.Popen([PY, "bot.py"], cwd=BOT_DIR, env=env, stdout=log, stderr=subprocess.STDOUT)
    if ready:
        bot_proc = p
        check(wait(lambda: requests.get(BOT_URL + "/health", timeout=2).ok, 30), "бот запущен")
        time.sleep(3)  # вебсокет успевает подключиться
    return p


def stop_bot():
    bot_proc.send_signal(signal.SIGTERM)
    try:
        code = bot_proc.wait(20)
    except subprocess.TimeoutExpired:
        bot_proc.kill()
        code = "завис"
    return code


def log_text():
    return open(LOG, encoding="utf-8", errors="replace").read()


def main():
    root = User("root")
    users = {n: User(n) for n in ("alice", "bob", "carol", "frank")}
    alice, bob, carol, frank = (users[n] for n in ("alice", "bob", "carol", "frank"))
    ids = {u["username"]: u["id"] for u in root.s.post(API + "/users/usernames", json=[
        "alice", "bob", "carol", "dave", "eve", "frank", "richard", "root"]).json()}
    bot_id = ids["richard"]
    team = root.s.get(API + "/teams/name/test").json()["id"]
    root.s.post(f"{API}/teams/{team}/members", json={"team_id": team, "user_id": bot_id})
    town = root.s.post(API + "/channels", json={"team_id": team, "name": "town", "display_name": "Town",
                                                "type": "O"}).json()["id"]
    for n in ("alice", "bob", "carol", "dave", "frank", "richard"):
        root.s.post(f"{API}/channels/{town}/members", json={"user_id": ids[n]})
    root.s.put(f"{API}/channels/{town}/members/{ids['bob']}/schemeRoles",
               json={"scheme_admin": True, "scheme_user": True})
    root.s.put(f"{API}/users/{ids['dave']}/active", json={"active": False})  # «уволен»
    for u in (alice, bob, carol):
        u.listen()
    dms = {n: u.dm(bot_id) for n, u in users.items()}

    print("Запуск")
    start_bot()
    second = start_bot(ready=False)
    try:
        code = second.wait(30)
    except subprocess.TimeoutExpired:
        second.kill()
        code = "завис"
    check(code == 1 and "другой экземпляр" in log_text(), "второй экземпляр с той же базой не запускается",
          code)

    print("Регистрация через окно")
    alice.say(dms["alice"], "@richard")
    prompt = wait(lambda: newest_with(alice, dms["alice"], "register", bot_id))
    check(prompt, "приглашение с кнопкой «Зарегистрироваться»")
    since = len(alice.events)
    alice.press(prompt["id"], "register")
    dlg = alice.dialog(since)
    check(dlg, "окно регистрации пришло в браузер")
    check(SECRET not in dlg["url"], "в адресе окна нет секрета кнопок", dlg["url"])
    dialog_token = parse_qs(urlparse(dlg["url"]).query)["token"][0]
    bday = TODAY + timedelta(days=3)
    r = alice.submit(dlg, {"birth": bday.strftime("%d.%m.") + "1990"}, dms["alice"])
    check(r.ok, "дата принята", r.text)
    confirm = wait(lambda: newest_with(alice, dms["alice"], "registerconfirm", bot_id))
    alice.press(confirm["id"], "registerconfirm")
    check(wait(lambda: db("SELECT 1 FROM users WHERE user_id=?", ids["alice"])), "Алиса зарегистрирована")

    def bday_channel(user_id, name):
        rows = db("SELECT channel_id FROM birthday_notices WHERE user_id=? AND notice_type='week_before' "
                  "AND channel_id IS NOT NULL", user_id)
        return rows[0][0] if rows else None
    ch = wait(lambda: bday_channel(ids["alice"], "alice"))
    check(ch, "ДР-канал создан сразу после регистрации")
    members = {m["user_id"] for m in root.s.get(f"{API}/channels/{ch}/members").json()}
    check({ids["bob"], ids["carol"], ids["frank"]} <= members, "коллеги позваны в ДР-канал")
    check(ids["dave"] not in members, "деактивированный коллега не позван")
    check(ids["alice"] not in members, "именинника в канале нет")

    print("Желание с опасным текстом")
    menu = wait(lambda: newest_with(alice, dms["alice"], "addgift", bot_id))
    since = len(alice.events)
    alice.press(menu["id"], "addgift")
    dlg = alice.dialog(since)
    r = alice.submit(dlg, {"gift_name": "Торт", "gift_link": "https://example.com/a) @channel (",
                           "quantity": "2"}, dms["alice"])
    check("gift_link" in (r.json().get("errors") or {}), "ссылка с пробелами отклонена", r.text)
    r = alice.submit(dlg, {"gift_name": "Торт @channel ![x](http://t.example/p.png)",
                           "gift_link": "https://example.com/a_(b)", "quantity": "2"}, dms["alice"])
    check(r.ok and not r.json().get("errors"), "желание добавлено", r.text)
    note = wait(lambda: newest_with(bob, ch, "bdaywishlist", bot_id))
    check(note, "в ДР-канал пришло уведомление о первом желании")
    bob.press(note["id"], "bdaywishlist")
    shown = wait(lambda: [p for p in bob.posts(ch, bot_id) if "Торт" in attachments_text(p)])
    text = attachments_text(shown[-1]) if shown else ""
    check("@\u200bchannel" in text and "@channel" not in text, "@channel в названии обезврежен", text)
    check("%28b%29" in text, "скобки в ссылке закодированы", text)
    check("![" not in text, "картинка по ссылке не встраивается", text)

    print("Подделка окон")
    alice.press(menu["id"], "home")  # меню — одно сообщение, после раздела возвращаемся на главную
    menu = wait(lambda: newest_with(alice, dms["alice"], "deleteme", bot_id))
    since = len(alice.events)
    alice.press(menu["id"], "deleteme")
    dlg = alice.dialog(since)
    check(dlg, "окно «Удалить меня» у Алисы")
    r = bob.submit(dlg, {}, dms["bob"])
    check("error" in r.text and db("SELECT 1 FROM users WHERE user_id=?", ids["alice"]),
          "Боб не может отправить окно Алисы через Mattermost", r.text)
    r = requests.post(f"{BOT_URL}/dialog", params={"token": dialog_token}, json={
        "callback_id": "delete_me", "state": dlg["dialog"]["state"], "user_id": ids["bob"],
        "submission": {}})
    check("error" in r.text, "напрямую в бот от чужого имени — тоже нет", r.text)
    r = requests.post(f"{BOT_URL}/button", params={"token": dialog_token}, json={
        "user_id": ids["alice"], "context": {"action": "wishlist"}})
    check(r.status_code == 401, "токен окон не открывает кнопки", r.status_code)
    check(db("SELECT 1 FROM users WHERE user_id=?", ids["alice"]), "Алиса на месте")

    print("«Админ»: подставной участник")
    bob.say(town, "@richard")
    welcome = wait(lambda: newest_with(bob, town, "admin", bot_id))
    check(welcome, "приветствие в канале с кнопкой «Админ»")
    bob.press(welcome["id"], "admin")
    select = wait(lambda: newest_with(bob, town, "adminpickuser", bot_id))
    since = len(bob.events)
    bob.press(select["id"], "adminpickuser", selected=ids["eve"])
    time.sleep(3)
    check(not any(e.get("event") == "open_dialog" for e in bob.events[since:]),
          "окно для участника не из канала не открылось")
    check(wait(lambda: any("нет прав" in attachments_text(p) for p in bob.posts(dms["bob"], bot_id))),
          "Бобу пришёл отказ")
    since = len(bob.events)
    bob.press(select["id"], "adminpickuser", selected=ids["carol"])
    dlg = bob.dialog(since)
    check(dlg, "окно даты для участника канала")
    r = bob.submit(dlg, {"birth": "05.03.1991"}, town)
    check(r.ok, "дата принята", r.text)
    conf = wait(lambda: newest_with(bob, town, "adminbirthconfirm", bot_id))
    bob.press(conf["id"], "adminbirthconfirm")
    check(wait(lambda: db("SELECT user_birth FROM users WHERE user_id=?", ids["carol"])) ==
          [("1991-03-05 00:00:00",)], "дата Кэрол записана")
    check(wait(lambda: any("05.03.1991" in attachments_text(p) for p in carol.posts(dms["carol"], bot_id))),
          "Кэрол получила уведомление")

    print("Бота добавили в канал")
    lounge = bob.s.post(API + "/channels", json={"team_id": team, "name": "lounge", "display_name": "Lounge",
                                                 "type": "O"}).json()["id"]
    bob.s.post(f"{API}/channels/{lounge}/members", json={"user_id": bot_id})
    time.sleep(8)
    posts = bob.posts(lounge, bot_id)
    check(len(posts) == 1 and "Это праздничный бот" in posts[0]["message"],
          "одно приветствие, системное «добавлен в канал» не считается упоминанием", len(posts))

    print("Функции бота на настоящем API")
    root.s.delete(f"{API}/teams/{team}/members/{ids['carol']}")  # Кэрол ушла из команды
    tmp = root.s.post(API + "/channels", json={"team_id": team, "name": "tmp", "display_name": "Tmp",
                                               "type": "P"}).json()["id"]
    root.s.post(f"{API}/channels/{tmp}/members", json={"user_id": bot_id})
    root.s.delete(f"{API}/channels/{tmp}")
    probe = subprocess.run([PY, "-c", f"""
import common, scheduler, json
common.driver.login()
u = common.get_users_by_ids({json.dumps([ids['dave'], ids['alice']])})
print(json.dumps({{
  "carol_member": common.is_team_member({ids['carol']!r}, {team!r}),
  "carol_shared": len(scheduler.get_shared_channel_members({ids['carol']!r}, {team!r})[0]),
  "bob_member": common.is_team_member({ids['bob']!r}, {team!r}),
  "dave_active": common.is_active_person(u[{ids['dave']!r}]),
  "alice_active": common.is_active_person(u[{ids['alice']!r}]),
  "tmp_gone": scheduler.channel_gone({tmp!r}),
  "town_gone": scheduler.channel_gone({town!r}),
  "tmp_delete": scheduler.delete_channel({tmp!r}),
  "root_sysadmin": common.is_system_admin({ids['root'] if 'root' in ids else ''!r}),
}}))
"""], cwd=BOT_DIR, env={**os.environ, **ENV}, capture_output=True, text=True, timeout=60)
    res = json.loads(probe.stdout.strip().splitlines()[-1]) if probe.stdout.strip() else {}
    check(res.get("carol_shared") == 0 and res.get("bob_member") is True,
          "у вышедшей из команды нет общих каналов — канала ей не будет", res or probe.stderr[-400:])
    check(res.get("carol_member") is True,
          "ограничение Mattermost: запись участника приходит боту очищенной (выход по ней не виден)", res)
    check(res.get("dave_active") is False and res.get("alice_active") is True, "деактивированный виден пачкой", res)
    check(res.get("tmp_gone") is True and res.get("town_gone") is False, "удалённый канал распознаётся", res)
    check(res.get("tmp_delete") is True, "удаление уже удалённого канала не считается ошибкой", res)
    check(res.get("root_sysadmin") is True, "системный админ распознаётся по ролям пользователя", res)

    print("Остановка и запуск днём")
    code = stop_bot()
    check(code == 0 and "Соединение с БД закрыто" in log_text(), "остановка по SIGTERM: код 0, база закрыта", code)
    con = sqlite3.connect(ENV["DB_PATH"])
    con.execute("INSERT INTO users (user_id, user_fullname, user_birth, registration_date) VALUES (?,?,?,?)",
                (ids["frank"], "Frank", (TODAY + timedelta(days=2)).strftime("1991-%m-%d 00:00:00"),
                 datetime.now().isoformat()))
    con.commit()
    con.close()
    start_bot()
    check(wait(lambda: bday_channel(ids["frank"], "frank"), 40),
          "при запуске после 10:00 проверка прошла сразу: ДР-канал Фрэнка создан")
    check("Сегодняшняя проверка могла не пройти" in log_text(), "в журнале — запуск проверки при старте")
    check("Торт" not in log_text() and "05.03.1991" not in log_text(),
          "текст сообщений и окон не попал в журнал")
    stop_bot()

    print("Mattermost недоступен при запуске")
    p = start_bot({"MM_PORT": "1", "DB_PATH": os.path.join(DIR, "other.db")}, ready=False)
    try:
        code = p.wait(40)
    except subprocess.TimeoutExpired:
        p.kill()
        code = "завис"
    check(code == 1, "бот завершается с кодом 1, а не висит", code)

    print(f"\nИтого: {ok} ✓, {bad} ✗")
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        if bot_proc and bot_proc.poll() is None:
            bot_proc.kill()
