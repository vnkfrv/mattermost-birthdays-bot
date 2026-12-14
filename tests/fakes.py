"""Поддельный Mattermost для тестов. Импортировать ДО модулей бота."""
import os
import sys
import tempfile
import time
from types import SimpleNamespace

TMP = tempfile.mkdtemp(prefix="birthdays_test_")
SECRET = "test-button-secret-0123456789abcdef"
os.environ.update({
    "URL": "localhost", "MM_SCHEME": "http", "MM_PORT": "8065", "BOT_TOKEN": "t",
    "BOT_USERNAME": "richard", "DB_PATH": os.path.join(TMP, "bot.db"),
    "BOT_PUBLIC_URL": "http://localhost:18082", "BUTTON_PORT": "18081",
    "BUTTON_SECRET": SECRET, "SCHEDULER_MODE": "test", "BOT_TZ": "Europe/Moscow",
})
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402
from mattermostdriver.exceptions import (  # noqa: E402
    InvalidOrMissingParameters, NotEnoughPermissions, ResourceNotFound,
)

BOT_ID = "botid"
TEAM = "team1"


class MM:
    """Состояние «сервера»: пользователи, команды, каналы, посты, сбои."""

    def reset(self):
        self.seq = 0
        self.users = {BOT_ID: {"id": BOT_ID, "username": "richard", "is_bot": True, "delete_at": 0}}
        self.teams = {TEAM: {}}           # team_id -> {user_id: member}
        self.channels = {}                # id -> channel (+ "members": {uid: member})
        self.posts = {}                   # id -> post
        self.dialogs = []                 # открытые окна (как их видит браузер)
        self.reactions = []
        self.calls = []                   # (метод, аргумент) — журнал запросов
        self.fail = {}                    # метод -> исключение или [исключения по очереди]
        self.lost = 0                     # сколько постов создать, но ответить таймаутом
        # Как настоящий Mattermost: боту без прав админа команды чужая запись
        # участника команды приходит без ролей и с delete_at = -1.
        self.sanitize_team = True
        self.add_user(BOT_ID, "richard", is_bot=True)

    # --- наполнение -------------------------------------------------------
    def add_user(self, uid, username, first="", last="", is_bot=False, team=TEAM, roles="system_user"):
        self.users[uid] = {"id": uid, "username": username, "first_name": first, "last_name": last,
                           "is_bot": is_bot, "delete_at": 0, "roles": roles}
        if team:
            self.teams[team][uid] = {"user_id": uid, "team_id": team, "roles": "team_user", "delete_at": 0}
        return uid

    def add_channel(self, cid, members, admins=(), team=TEAM, ctype="O", name=None):
        self.channels[cid] = {"id": cid, "team_id": team, "type": ctype, "name": name or cid,
                              "display_name": cid, "delete_at": 0, "members": {}}
        for uid in members:
            self.join(cid, uid, admin=uid in admins)
        return cid

    def join(self, cid, uid, admin=False):
        self.channels[cid]["members"][uid] = {
            "user_id": uid, "channel_id": cid,
            "roles": "channel_user channel_admin" if admin else "channel_user",
            "scheme_admin": admin,
        }

    def dm_id(self, uid):
        return "dm_" + uid

    def posts_in(self, cid):
        return [p for p in sorted(self.posts.values(), key=lambda p: p["seq"])
                if p["channel_id"] == cid and not p["delete_at"]]

    def texts_in(self, cid):
        out = []
        for p in self.posts_in(cid):
            out.append(p["message"])
            for a in (p.get("props") or {}).get("attachments") or []:
                out.append(a.get("text") or "")
        return out

    # --- сбои -------------------------------------------------------------
    def _maybe_fail(self, name, arg=None):
        self.calls.append((name, arg))
        f = self.fail.get(name)
        if f is None:
            return
        if isinstance(f, list):
            if not f:
                return
            f = f.pop(0)
            if f is None:
                return
        raise f() if isinstance(f, type) else f


mm = MM()


class Users:
    def get_user(self, uid):
        mm._maybe_fail("get_user", uid)
        if uid == "me":
            uid = BOT_ID
        if uid not in mm.users:
            raise ResourceNotFound("user not found")
        return dict(mm.users[uid])

    def get_user_by_username(self, name):
        mm._maybe_fail("get_user_by_username", name)
        for u in mm.users.values():
            if u["username"] == name:
                return dict(u)
        raise ResourceNotFound("user not found")

    def get_users_by_ids(self, ids):
        mm._maybe_fail("get_users_by_ids", tuple(ids))
        return [dict(mm.users[i]) for i in ids if i in mm.users]


class Teams:
    def get_team_member(self, team_id, uid):
        mm._maybe_fail("get_team_member", (team_id, uid))
        m = mm.teams.get(team_id, {}).get(uid)
        if m is None:
            raise ResourceNotFound("not a member")
        m = dict(m)
        if mm.sanitize_team and uid != BOT_ID:
            m.update(roles="", scheme_admin=False, scheme_user=False, delete_at=-1)
        return m

    def get_user_teams(self, uid):
        mm._maybe_fail("get_user_teams", uid)
        return [{"id": t} for t, members in mm.teams.items() if uid in members]


class Channels:
    def _ch(self, cid):
        if cid.startswith("dm_"):
            uid = cid[3:]
            return {"id": cid, "type": "D", "team_id": "", "delete_at": 0,
                    "members": {uid: {"user_id": uid}, BOT_ID: {"user_id": BOT_ID}}}
        if cid not in mm.channels:
            raise ResourceNotFound("channel not found")
        return mm.channels[cid]

    def get_channel(self, cid):
        mm._maybe_fail("get_channel", cid)
        ch = self._ch(cid)
        if ch["type"] != "D" and BOT_ID not in ch["members"]:
            raise NotEnoughPermissions("no access")
        return {k: v for k, v in ch.items() if k != "members"}

    def create_direct_message_channel(self, ids):
        mm._maybe_fail("create_direct_message_channel", tuple(ids))
        other = [i for i in ids if i != BOT_ID][0]
        return {"id": mm.dm_id(other)}

    def create_channel(self, opts):
        mm._maybe_fail("create_channel", opts.get("name"))
        for ch in mm.channels.values():
            if ch["team_id"] == opts["team_id"] and ch["name"] == opts["name"]:
                raise InvalidOrMissingParameters("A channel with that name already exists")
        mm.seq += 1
        cid = f"ch{mm.seq}"
        mm.add_channel(cid, [BOT_ID], admins=[BOT_ID], team=opts["team_id"], ctype=opts["type"],
                       name=opts["name"])
        mm.channels[cid]["display_name"] = opts["display_name"]
        return {"id": cid}

    def get_channel_by_name(self, team_id, name):
        mm._maybe_fail("get_channel_by_name", name)
        for ch in mm.channels.values():
            if ch["team_id"] == team_id and ch["name"] == name and not ch["delete_at"]:
                return {"id": ch["id"]}
        raise ResourceNotFound("channel not found")

    def add_user(self, cid, opts):
        mm._maybe_fail("add_user", (cid, opts["user_id"]))
        u = mm.users.get(opts["user_id"])
        if not u or u["delete_at"]:
            raise InvalidOrMissingParameters("cannot add deactivated user")
        mm.join(cid, opts["user_id"])

    def delete_channel(self, cid):
        mm._maybe_fail("delete_channel", cid)
        ch = self._ch(cid)
        if BOT_ID not in ch["members"]:
            raise NotEnoughPermissions("no access")
        if ch["delete_at"]:
            raise InvalidOrMissingParameters("The channel has been archived or deleted.")
        ch["delete_at"] = int(time.time() * 1000)

    def get_channels_for_user(self, uid, team_id):
        mm._maybe_fail("get_channels_for_user", (uid, team_id))
        return [{k: v for k, v in ch.items() if k != "members"} for ch in mm.channels.values()
                if ch["team_id"] == team_id and uid in ch["members"] and not ch["delete_at"]]

    def get_channel_members(self, cid, params=None):
        mm._maybe_fail("get_channel_members", (cid, (params or {}).get("page")))
        members = list(self._ch(cid)["members"].values())
        page, per = (params or {}).get("page", 0), (params or {}).get("per_page", 60)
        return [dict(m) for m in members[page * per:(page + 1) * per]]

    def get_channel_member(self, cid, uid):
        mm._maybe_fail("get_channel_member", (cid, uid))
        m = self._ch(cid)["members"].get(uid)
        if m is None:
            raise ResourceNotFound("not a member")
        return dict(m)

    def update_channel_roles(self, cid, uid, opts):
        mm._maybe_fail("update_channel_roles", (cid, uid))
        mm.channels[cid]["members"][uid]["roles"] = opts["roles"]
        mm.channels[cid]["members"][uid]["scheme_admin"] = "channel_admin" in opts["roles"]


class Posts:
    def create_post(self, options):
        mm._maybe_fail("create_post", options.get("channel_id"))
        cid = options["channel_id"]
        if not cid.startswith("dm_"):
            ch = mm.channels.get(cid)
            if ch is None:
                raise ResourceNotFound("channel not found")
            if ch["delete_at"]:
                raise NotEnoughPermissions("channel is archived")
        mm.seq += 1
        post = {"id": f"p{mm.seq}", "seq": mm.seq, "channel_id": cid, "user_id": BOT_ID,
                "message": options.get("message", ""), "props": options.get("props") or {},
                "create_at": int(time.time() * 1000), "delete_at": 0}
        mm.posts[post["id"]] = post
        if mm.lost:
            mm.lost -= 1
            raise requests.Timeout("read timed out")
        return dict(post)

    def patch_post(self, pid, opts):
        mm._maybe_fail("patch_post", pid)
        post = mm.posts.get(pid)
        if post is None or post["user_id"] != BOT_ID:
            raise NotEnoughPermissions("not your post")
        post.update({k: v for k, v in opts.items() if k in ("message", "props")})
        return dict(post)

    def delete_post(self, pid):
        mm._maybe_fail("delete_post", pid)
        if pid in mm.posts:
            mm.posts[pid]["delete_at"] = 1

    def get_posts_for_channel(self, cid, params=None):
        mm._maybe_fail("get_posts_for_channel", cid)
        since = (params or {}).get("since", 0)
        return {"posts": {p["id"]: dict(p) for p in mm.posts.values()
                          if p["channel_id"] == cid and p["create_at"] >= since}}


class IntegrationActions:
    def open_dialog(self, opts):
        mm._maybe_fail("open_dialog", None)
        # Так окно видит браузер: Mattermost отдаёт ему весь запрос, включая url.
        mm.dialogs.append(opts)


class Reactions:
    def create_reaction(self, opts):
        mm.reactions.append(opts)


def install(driver):
    """Подменяет разделы API настоящего Driver бота на поддельные. Driver
    создаёт раздел заново при каждом обращении к свойству, поэтому меняем
    класс самого объекта: тот же driver, который импортировали модули бота."""
    fakes = {"users": Users(), "teams": Teams(), "channels": Channels(), "posts": Posts(),
             "integration_actions": IntegrationActions(), "reactions": Reactions()}
    attrs = {name: property(lambda self, obj=obj: obj) for name, obj in fakes.items()}
    driver.__class__ = type("FakeDriver", (type(driver),), attrs)
    driver.client = SimpleNamespace(userid=BOT_ID, token="t")


class Request:
    """Запрос к HTTP-серверу кнопок, как его видит aiohttp-обработчик."""

    def __init__(self, body, token):
        self._body = body
        self.query = {"token": token} if token is not None else {}
        self.remote = "127.0.0.1"

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body
