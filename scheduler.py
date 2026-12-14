"""
Планировщик: раз в сутки проверяет, у кого из сотрудников скоро день рождения,
создаёт временные каналы с коллегами именинника и поздравляет в нужный день.

Мультикомандный режим: бот работает во ВСЕХ своих командах. Для каждого именинника
создаётся по одному временному каналу в каждой команде, где состоят одновременно и
бот, и именинник (коллеги набираются из общих с ботом каналов этой команды). Учёт —
в birthday_notices с team_id (пер-командные уведомления) и team_id='' (пер-
пользовательские: two_weeks_before, day_of, letter_cleared).

Помимо расписания, ту же логику можно запустить точечно для одного пользователя
сразу после того, как он добавил/изменил дату рождения — см. run_checks_for_user.
Это нужно, чтобы не ждать 10:00: например, если ДР уже завтра или сегодня, каналы
и поздравление должны появиться немедленно.
"""

import asyncio
import calendar
import os
import re
from collections import defaultdict
from datetime import datetime, time, timedelta

from mattermostdriver.exceptions import NotEnoughPermissions, ResourceNotFound

import common
from common import (
    driver,
    log,
    create_post_once,
    get_users_by_ids,
    is_active_person,
    get_bot_teams,
    is_team_member,
    get_channel_members_full,
    _member_is_channel_admin,
    promote_to_channel_admin,
    get_dm_channel_id,
    now_local,
    today_local,
    parse_birth_dt,
    run_in_thread,
    is_feb29,
    celebration_date,
    next_celebration,
)

FEB29_NONLEAP_NOTE = (
    "У пользователя ДР 29.02, однако этот год не високосный. "
    "По традиции, именинника поздравляют 28 февраля или 1 марта."
)


# Час ежедневной проверки, повторы при ошибках и срок жизни ДР-канала.
RUN_HOUR = 10
RETRY_EVERY_MIN = 30
RETRY_UNTIL_HOUR = 22
CHANNEL_LIFETIME_DAYS = 7  # канал удаляется на 7-й день после ДР
# Запасной срок: канал создаётся не раньше чем за 7 дней до ДР, значит через
# 14 дней после создания ДР точно прошёл неделю назад. Нужен, если отметка
# day_after так и не появилась (бот не работал, именинник удалил себя из бота).
CHANNEL_FALLBACK_DAYS = 14

# Ошибки текущего прогона: если они были, прогон повторяется позже в тот же день.
_errors = 0
# Один и тот же именинник не обрабатывается двумя задачами сразу (регистрация
# и плановый прогон), иначе анонс в канал ушёл бы дважды.
_user_locks = defaultdict(asyncio.Lock)


def _error(msg, *args):
    """Записать ошибку прогона в лог и в счётчик (для повтора)."""
    global _errors
    _errors += 1
    log.exception(msg, *args)


def _date_of(value):
    """Дата из ISO-строки created_at (или None)."""
    try:
        return datetime.fromisoformat(value).date()
    except (TypeError, ValueError):
        return None


def _at_run_hour(day):
    """created_at для отметки «как если бы её поставил плановый прогон этого дня»."""
    return datetime.combine(day, time(RUN_HOUR)).isoformat()


def channel_gone(channel_id):
    """Канал удалён (архивирован), его нет или у бота больше нет к нему доступа.
    Синхронная. При сбое запроса — False (не знаем)."""
    try:
        ch = driver.channels.get_channel(channel_id)
    except (ResourceNotFound, NotEnoughPermissions):
        return True
    except Exception:
        return False
    return bool((ch or {}).get("delete_at"))


async def channel_deleted_noted(channel_id):
    cur = await common.db.execute(
        "SELECT 1 FROM birthday_notices WHERE channel_id = ? "
        "AND notice_type = 'channel_deleted' LIMIT 1",
        (channel_id,),
    )
    return await cur.fetchone() is not None


async def _note_channel_gone(user_id, year, team_id, channel_id):
    """Канал уже удалён кем-то другим: запоминаем, чтобы больше в него не писать."""
    log.info("ДР-канал %s уже удалён или недоступен — больше его не трогаю", channel_id)
    await save_notice(user_id, year, "channel_deleted", channel_id=channel_id, team_id=team_id)


def _days_word(n):
    """Правильная форма слова «день» для числа n (1 день, 2 дня, 5 дней)."""
    if 11 <= n % 100 <= 14:
        return "дней"
    last = n % 10
    if last == 1:
        return "день"
    if 2 <= last <= 4:
        return "дня"
    return "дней"


async def notice_exists(user_id, year, notice_type, team_id=""):
    cursor = await common.db.execute(
        "SELECT 1 FROM birthday_notices "
        "WHERE user_id = ? AND year = ? AND notice_type = ? AND team_id = ?",
        (user_id, year, notice_type, team_id),
    )
    return await cursor.fetchone() is not None


async def save_notice(user_id, year, notice_type, channel_id=None, team_id="", created_at=None):
    async with common.transaction():
        await common.db.execute(
            "INSERT OR IGNORE INTO birthday_notices "
            "(user_id, year, notice_type, team_id, channel_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, year, notice_type, team_id, channel_id,
             created_at or now_local().isoformat()),
        )


async def get_week_before_channels(user_id, year):
    """Список (team_id, channel_id) всех командных ДР-каналов пользователя за год.

    Только реально созданные каналы (channel_id NOT NULL). В мультикомандном режиме
    у пользователя может быть по одному каналу на каждую общую с ботом команду.
    """
    cursor = await common.db.execute(
        "SELECT team_id, channel_id FROM birthday_notices "
        "WHERE user_id = ? AND year = ? AND notice_type = 'week_before' "
        "AND channel_id IS NOT NULL ORDER BY id",
        (user_id, year),
    )
    rows = await cursor.fetchall()
    # Дедупликация по channel_id: один канал может числиться в нескольких строках
    # week_before (напр. после миграции: team_id='' и реальный team_id) — постить
    # в него нужно один раз. ORDER BY id делает выбор оставляемой строки
    # детерминированным между прогонами (иначе идемпотентность per-team могла бы
    # ломаться, если планировщик оставит разный team_id в разные запуски).
    seen = set()
    out = []
    for r in rows:
        cid = r["channel_id"]
        if cid in seen:
            continue
        seen.add(cid)
        out.append((r["team_id"], r["channel_id"]))
    return out


def get_shared_channel_members(birthday_user_id, team_id, cache=None):
    """
    Ищет каналы (публичные/приватные, не ЛС и не групповые сообщения) внутри
    команды team_id, в которых состоят одновременно бот и именинник.

    Возвращает кортеж (member_ids, admin_ids):
      • member_ids — объединённое множество user_id всех участников этих каналов;
      • admin_ids  — те из них, кто является администратором хотя бы одного такого
        исходного канала (им во временном ДР-канале выдаются права админа).
    Оба множества — без самого именинника, без ботов и деактивированных.

    Ошибку запроса пробрасывает: при сбое нельзя делать вывод «коллег нет» —
    он закрыл бы создание ДР-канала на весь год.

    cache (dict channel_id -> список участников) — необязательный кэш на один прогон
    планировщика: если несколько именинников делят одни каналы/команды, участники
    канала запрашиваются из API один раз, а не на каждого пользователя.
    """
    bot_id = driver.client.userid
    member_ids = set()
    admin_ids = set()

    bot_channels = driver.channels.get_channels_for_user(bot_id, team_id)

    for ch in bot_channels:
        # пропускаем личные (D) и групповые (G) сообщения — нас интересуют
        # только обычные публичные/приватные каналы команды
        if ch.get("type") not in ("O", "P"):
            continue
        cid = ch["id"]
        # get_channel_members_full постранично обходит участников (по 200 за раз)
        # и сохраняет роли; прямой вызов get_channel_members без пагинации возвращал
        # только первую страницу (~60 человек) и «терял» коллег в больших каналах.
        if cache is not None and cid in cache:
            members = cache[cid]
        else:
            members = get_channel_members_full(cid)
            if cache is not None:
                cache[cid] = members
        channel_member_ids = {m.get("user_id") for m in members if m.get("user_id")}
        if birthday_user_id in channel_member_ids:
            member_ids |= channel_member_ids
            for m in members:
                uid = m.get("user_id")
                if uid and _member_is_channel_admin(m):
                    admin_ids.add(uid)

    member_ids.discard(birthday_user_id)
    member_ids.discard(bot_id)
    # Боты и деактивированные (уволенные) — не коллеги: в канал их не зовём.
    users = get_users_by_ids(member_ids)
    member_ids = {uid for uid in member_ids if is_active_person(users.get(uid))}
    admin_ids &= member_ids
    return member_ids, admin_ids


def grant_channel_admins(channel_id, admin_ids):
    """Выдаёт роль администратора нового ДР-канала перечисленным пользователям.

    Их предварительно уже добавили в канал (add_members_to_channel), поэтому
    роль назначается участникам. Вызывать через run_in_thread.
    """
    for uid in admin_ids:
        promote_to_channel_admin(channel_id, uid)


def create_birthday_channel(team_id, username, fullname, occurrence_year):
    raw_name = f"birthday-{username}-{occurrence_year}".lower()
    channel_name = (
        re.sub(r"[^a-z0-9\-]", "-", raw_name).strip("-")[:64]
        or f"birthday-{occurrence_year}"
    )
    try:
        channel = driver.channels.create_channel(
            {
                "team_id": team_id,
                "name": channel_name,
                "display_name": f"🎉 ДР {fullname} {occurrence_year}"[:64],
                "type": "P",
                "purpose": f"Временный канал для организации поздравления {fullname}",
            }
        )
        return channel["id"]
    except Exception:
        # Канал уже существует — находим его и возвращаем id
        try:
            channel = driver.channels.get_channel_by_name(team_id, channel_name)
            log.info("Канал %s уже существует, использую существующий", channel_name)
            return channel["id"]
        except Exception as e:
            log.exception(
                "Не удалось создать или найти канал для ДР %s: %s", fullname, e
            )
            return None


def add_members_to_channel(channel_id, member_ids):
    for uid in member_ids:
        try:
            driver.channels.add_user(channel_id, {"user_id": uid})
        except Exception as e:
            log.warning(
                "Не удалось добавить пользователя %s в канал %s: %s", uid, channel_id, e
            )


def delete_channel(channel_id):
    """Удаляет канал Mattermost по его ID. True — канал удалён (в том числе
    раньше, кем-то другим: повторять попытку каждый день бессмысленно)."""
    try:
        driver.channels.delete_channel(channel_id)
        log.info("Канал %s удалён", channel_id)
        return True
    except Exception as e:
        if channel_gone(channel_id):
            log.info("Канал %s уже удалён или недоступен боту", channel_id)
            return True
        log.warning("Не удалось удалить канал %s: %s", channel_id, e)
        return False


# ---------------------------------------------------------------------------
# Общие «кирпичики» для одного пользователя.
# Их дёргают и расписание (перебирая всех), и точечная проверка при добавлении ДР.
# Идемпотентность обеспечивают записи в birthday_notices.
# ---------------------------------------------------------------------------


def _announce_text(username, cd, days_until, birth_dt, occurrence_year):
    """Текст анонса ДР для поста во временный канал."""
    if days_until == 0:
        return f"🎉🎂 Сегодня день рождения у @{username}! 🥳 Заряжайте конфетти и готовьте поздравления!"
    when = "завтра" if days_until == 1 else f"через {days_until} {_days_word(days_until)}"
    if birth_dt and is_feb29(birth_dt) and not calendar.isleap(occurrence_year):
        return f"🎂 У @{username} день рождения {when}!\n\n⚠️ {FEB29_NONLEAP_NOTE}"
    date_ru = f"{cd.day} {common.MONTHS_GENITIVE[cd.month]}"
    return f"🎂 У @{username} день рождения {when} - {date_ru}!"


async def _create_group_for_user(user_row, cd, days_until, bot_teams=None, cache=None):
    """
    Создаёт временные ДР-каналы во ВСЕХ командах, где состоят одновременно бот и
    именинник — по одному каналу на команду — и постит в каждый анонс с кнопками.

    Идемпотентность — notice 'week_before' на каждую (пользователь, год, команда):
    повторный прогон каналы не дублирует. Вызывается для days_until 0..7.

    bot_teams — список команд бота (если None, запрашивается тут); cache — кэш
    участников каналов на прогон (см. get_shared_channel_members).
    """
    async with _user_locks[user_row["user_id"]]:
        await _create_group_locked(user_row, cd, days_until, bot_teams, cache)


async def _create_group_locked(user_row, cd, days_until, bot_teams, cache):
    # Кнопки строим здесь, чтобы избежать циклического импорта на уровне модуля.
    from buttons import birthday_channel_actions

    user_id = user_row["user_id"]
    occurrence_year = cd.year

    if bot_teams is None:
        bot_teams = await run_in_thread(get_bot_teams)

    try:
        mm_user = await run_in_thread(driver.users.get_user, user_id)
    except Exception:
        _error("Не удалось получить пользователя %s", user_id)
        return
    if not is_active_person(mm_user):
        # Деактивированный (уволенный) сотрудник: канал для поздравления не нужен.
        return
    username = mm_user.get("username", user_id)

    birth_dt = parse_birth_dt(user_row["user_birth"])

    # has_wishlist / has_letter — общие по пользователю, считаем один раз для всех команд.
    cursor2 = await common.db.execute(
        "SELECT 1 FROM gifts WHERE user_id = ? LIMIT 1", (user_id,)
    )
    has_wishlist = await cursor2.fetchone() is not None
    cursor3 = await common.db.execute(
        "SELECT letter_to_others FROM users WHERE user_id = ?", (user_id,)
    )
    lr = await cursor3.fetchone()
    has_letter = bool(lr and lr["letter_to_others"])

    for team in bot_teams:
        team_id = team.get("id")
        if not team_id:
            continue
        try:
            # Эта команда за этот год уже обработана?
            if await notice_exists(user_id, occurrence_year, "week_before", team_id):
                continue
            # Именинник вообще состоит в этой команде? (иначе незачем сканировать каналы)
            if not await run_in_thread(is_team_member, user_id, team_id):
                continue

            member_ids, admin_ids = await run_in_thread(
                get_shared_channel_members, user_id, team_id, cache
            )
            if not member_ids:
                # Нет общих каналов с коллегами в этой команде — помечаем пустым notice,
                # чтобы не сканировать её повторно в этом году.
                await save_notice(
                    user_id, occurrence_year, "week_before",
                    channel_id=None, team_id=team_id,
                )
                continue

            channel_id = await run_in_thread(
                create_birthday_channel,
                team_id,
                username,
                user_row["user_fullname"],
                occurrence_year,
            )
            if channel_id is None:
                _error("ДР-канал для %s в команде %s не создан", user_id, team_id)
                continue

            await run_in_thread(add_members_to_channel, channel_id, member_ids)
            # Админам исходных каналов выдаём права администратора и в ДР-канале.
            if admin_ids:
                await run_in_thread(grant_channel_admins, channel_id, admin_ids)

            text = _announce_text(username, cd, days_until, birth_dt, occurrence_year)
            actions = birthday_channel_actions(user_id, has_wishlist, has_letter)
            options = {"channel_id": channel_id, "message": text}
            if actions:
                options["props"] = {"attachments": [{"actions": actions}]}
            await run_in_thread(create_post_once, options)

            await save_notice(
                user_id, occurrence_year, "week_before",
                channel_id=channel_id, team_id=team_id,
            )
            log.info(
                "Создан временный ДР-канал @%s в команде %s: %s",
                username, team_id, channel_id,
            )
        except Exception:
            _error("Ошибка создания ДР-канала для %s в команде %s", user_id, team_id)


async def _congratulate_user(user_row, today):
    """
    Поздравление в день ДР для одного пользователя:
      • пост в КАЖДЫЙ командный ДР-канал (идемпотентно 'day_of_channel' на команду);
      • ЛС имениннику — ОДИН раз (идемпотентно 'day_of', team_id='').
    Сбой в одном канале не мешает остальным каналам и ЛС.
    """
    birth_dt = parse_birth_dt(user_row["user_birth"])
    if birth_dt is None or celebration_date(today.year, birth_dt) != today:
        return

    user_id = user_row["user_id"]
    occurrence_year = today.year

    async with _user_locks[user_id]:
        try:
            mm_user = await run_in_thread(driver.users.get_user, user_id)
        except Exception:
            _error("Не удалось получить пользователя %s", user_id)
            return
        if not is_active_person(mm_user):
            # Деактивирован: не поздравляем, но отметку ставим — по ней через
            # неделю убирается послание.
            await save_notice(user_id, occurrence_year, "day_of")
            return
        username = mm_user.get("username", user_id)
        first_name = mm_user.get("first_name", "")

        # Пост-поздравление в каждый командный канал (по одному разу на команду).
        for team_id, channel_id in await get_week_before_channels(user_id, occurrence_year):
            if await notice_exists(user_id, occurrence_year, "day_of_channel", team_id):
                continue
            if await channel_deleted_noted(channel_id):
                continue
            try:
                await run_in_thread(
                    create_post_once,
                    {
                        "channel_id": channel_id,
                        "message": f"🎉🎂 Сегодня день рождения у @{username}! Не забудьте поздравить!",
                    },
                )
            except Exception:
                if await run_in_thread(channel_gone, channel_id):
                    await _note_channel_gone(user_id, occurrence_year, team_id, channel_id)
                else:
                    _error("Не удалось поздравить @%s в канале %s", username, channel_id)
                continue
            await save_notice(
                user_id, occurrence_year, "day_of_channel",
                channel_id=channel_id, team_id=team_id,
            )

        # ЛС имениннику — один раз в год.
        if not await notice_exists(user_id, occurrence_year, "day_of"):
            dm_channel_id = await run_in_thread(get_dm_channel_id, user_id)
            if not dm_channel_id:
                _error_plain("Не удалось открыть ЛС с @%s для поздравления", username)
                return
            greeting = (
                f"С днём рождения{', ' + first_name if first_name else ''}! 🎉🎂🎁 "
                f"Желаем всего самого лучшего!"
            )
            await run_in_thread(
                create_post_once, {"channel_id": dm_channel_id, "message": greeting}
            )
            await save_notice(user_id, occurrence_year, "day_of")
            log.info("Поздравил @%s с днём рождения", username)


async def _note_missed_day_of(user_row, today):
    """ДР прошёл 1–6 дней назад, а отметки day_of нет (бот не работал в тот
    день или все попытки упали): поздравлять задним числом не будем, но
    отметку ставим датой ДР — по ней через неделю после ДР убирается послание.
    Тем, кто зарегистрировался уже после ДР, отметка не нужна."""
    birth_dt = parse_birth_dt(user_row["user_birth"])
    if birth_dt is None:
        return
    registered = _date_of(user_row["registration_date"])
    for k in range(1, CHANNEL_LIFETIME_DAYS):
        day = today - timedelta(days=k)
        if celebration_date(day.year, birth_dt) != day:
            continue
        if registered is not None and registered > day:
            return
        if not await notice_exists(user_row["user_id"], day.year, "day_of"):
            await save_notice(
                user_row["user_id"], day.year, "day_of", created_at=_at_run_hour(day)
            )
            log.warning(
                "ДР пользователя %s (%s) прошёл без поздравления — бот не работал или "
                "были ошибки. Отметку для уборки послания поставил.",
                user_row["user_id"], day,
            )
        return


def _error_plain(msg, *args):
    """Ошибка прогона без трассировки (когда исключения нет)."""
    global _errors
    _errors += 1
    log.error(msg, *args)


async def run_checks_for_user(user_id):
    """
    Точечная проверка ДР для одного пользователя — вызывается сразу после того,
    как он добавил/изменил дату рождения (регистрация, админ, изменение).

    Покрывает случаи, когда до следующего запуска планировщика (10:00) ждать нельзя:
      • ДР сегодня  -> создаём канал и сразу поздравляем;
      • ДР через 1..7 дней -> создаём временный канал.
    Всё идемпотентно через birthday_notices, поэтому повторный прогон по расписанию
    ничего не задублирует.
    """
    try:
        cursor = await common.db.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        )
        user_row = await cursor.fetchone()
        if user_row is None:
            return

        birth_dt = parse_birth_dt(user_row["user_birth"])
        if birth_dt is None:
            return

        today = today_local()
        cd = next_celebration(today, birth_dt)
        days_until = (cd - today).days

        if days_until == 0:
            # ДР сегодня: создаём каналы (если ещё нет) и сразу поздравляем.
            await _create_group_for_user(user_row, cd, 0)
            await _congratulate_user(user_row, today)
        elif 1 <= days_until <= 7:
            await _create_group_for_user(user_row, cd, days_until)
    except Exception:
        log.exception("Ошибка точечной проверки ДР для user_id=%s", user_id)


async def run_two_weeks_before_check():
    """За ~2 недели до ДР: ЛС с предложением обновить wish-list и оставить послание."""
    today = today_local()
    cursor = await common.db.execute("SELECT * FROM users")
    users = await cursor.fetchall()

    for user_row in users:
        try:
            birth_dt = parse_birth_dt(user_row["user_birth"])
            if birth_dt is None:
                continue
            cd = next_celebration(today, birth_dt)
            days_until = (cd - today).days
            # 1..7 закрывает week_before, поэтому здесь окно 8..14
            if not (8 <= days_until <= 14):
                continue

            user_id = user_row["user_id"]
            year = cd.year
            if await notice_exists(user_id, year, "two_weeks_before"):
                continue
            mm_user = await run_in_thread(driver.users.get_user, user_id)
            if not is_active_person(mm_user):
                continue

            dm = await run_in_thread(get_dm_channel_id, user_id)
            if not dm:
                _error_plain("Не удалось открыть ЛС с %s (за 2 недели до ДР)", user_id)
                continue
            await run_in_thread(
                create_post_once,
                {
                    "channel_id": dm,
                    "message": (
                        "Привет! До твоего дня рождения около двух недель. "
                        "Самое время обновить список желаний и, если хочешь, "
                        "оставить послание коллегам — позови меня в личных сообщениях."
                    ),
                },
            )
            await save_notice(user_id, year, "two_weeks_before")
        except Exception:
            _error("Ошибка two_weeks_before для user_id=%s", user_row["user_id"])


async def run_week_before_check():
    """ДР в пределах ближайших 1–7 дней: создаёт временный канал с коллегами именинника.

    Срабатывает не только ровно за 7 дней, но и за меньший срок — это нужно,
    чтобы догнать пользователей, добавивших дату рождения незадолго до самого ДР.
    Идемпотентность (notice 'week_before') гарантирует, что канал создаётся один раз.
    """

    today = today_local()

    bot_teams = await run_in_thread(get_bot_teams)
    if not bot_teams:
        _error_plain(
            "Бот не состоит ни в одной команде (или список команд не получен) — "
            "пропускаю проверку 'за неделю до ДР'"
        )
        return

    # Кэш участников каналов на один прогон: если несколько именинников делят одни
    # каналы/команды, состав канала запрашивается из API один раз.
    cache = {}

    cursor = await common.db.execute("SELECT * FROM users")
    users = await cursor.fetchall()

    for user_row in users:
        try:
            birth_dt = parse_birth_dt(user_row["user_birth"])
            if birth_dt is None:
                continue

            cd = next_celebration(today, birth_dt)
            days_until = (cd - today).days
            # 0 дней (сам ДР) обрабатывает run_day_of_check, поэтому здесь строго 1..7
            if not (1 <= days_until <= 7):
                continue

            await _create_group_for_user(user_row, cd, days_until, bot_teams, cache)

        except Exception:
            _error(
                "Ошибка при обработке недельного уведомления для user_id=%s",
                user_row["user_id"],
            )


async def run_day_of_check():
    """В день рождения: напоминает в созданном канале и поздравляет именинника в ЛС.
    Плюс отметки за пропущенные дни (см. _note_missed_day_of)."""
    today = today_local()

    cursor = await common.db.execute("SELECT * FROM users")
    users = await cursor.fetchall()

    for user_row in users:
        try:
            await _congratulate_user(user_row, today)
            await _note_missed_day_of(user_row, today)
        except Exception:
            _error("Ошибка при обработке поздравления для user_id=%s", user_row["user_id"])


async def run_day_after_check():
    """
    После ДР: пишет в ДР-канал, когда он будет удалён (на CHANNEL_LIFETIME_DAYS-й
    день после ДР). Обычно — на следующий день после ДР; если бот в тот день не
    работал, предупреждение уходит позже, но дата удаления та же.

    Отметка 'day_after' ставится датой «ДР + 1 день» — по ней
    run_channel_delete_check удаляет канал в срок, а не позже на число
    пропущенных дней.
    """
    today = today_local()

    cursor = await common.db.execute("SELECT * FROM users")
    users = await cursor.fetchall()

    for user_row in users:
        try:
            birth_dt = parse_birth_dt(user_row["user_birth"])
            if birth_dt is None:
                continue
            for k in range(1, CHANNEL_LIFETIME_DAYS):
                bday = today - timedelta(days=k)
                if celebration_date(bday.year, birth_dt) == bday:
                    await _warn_before_delete(user_row["user_id"], bday)
                    break
        except Exception:
            _error("Ошибка при обработке day_after для user_id=%s", user_row["user_id"])


async def _warn_before_delete(user_id, bday):
    year = bday.year
    delete_date = bday + timedelta(days=CHANNEL_LIFETIME_DAYS)
    for team_id, channel_id in await get_week_before_channels(user_id, year):
        if await notice_exists(user_id, year, "day_after", team_id):
            continue
        if await channel_deleted_noted(channel_id):
            continue
        try:
            await run_in_thread(
                create_post_once,
                {
                    "channel_id": channel_id,
                    "message": (
                        f"📢 Этот канал был создан для организации поздравления именинника.\n"
                        f"Он будет автоматически удалён **{delete_date.strftime('%d.%m.%Y')}**.\n"
                        f"Если вы ещё не поздравили — самое время! 🎉"
                    ),
                },
            )
        except Exception:
            if await run_in_thread(channel_gone, channel_id):
                await _note_channel_gone(user_id, year, team_id, channel_id)
            else:
                _error("Не удалось предупредить об удалении канала %s", channel_id)
            continue
        await save_notice(
            user_id, year, "day_after",
            channel_id=channel_id, team_id=team_id,
            created_at=_at_run_hour(bday + timedelta(days=1)),
        )
        log.info(
            "Предупреждение об удалении канала %s (команда %s) для %s",
            channel_id, team_id, user_id,
        )


async def run_channel_delete_check():
    """
    Удаляет ДР-каналы через CHANNEL_LIFETIME_DAYS дней после ДР.

    Сроки считаются по датам (не по секундам): отметка day_after стоит датой
    «ДР + 1», значит удалять пора, когда сегодня >= её дата + 6 дней. Запасной
    срок — CHANNEL_FALLBACK_DAYS от создания канала (week_before): так удаляется
    и канал, для которого day_after не появился (бот не работал, именинник
    удалил себя из бота). Вызывается после run_day_after_check.
    """
    today = today_local()

    cursor = await common.db.execute(
        """
        SELECT user_id, year, team_id, channel_id, notice_type, created_at
        FROM birthday_notices
        WHERE notice_type IN ('day_after', 'week_before')
          AND channel_id IS NOT NULL
        ORDER BY id
        """
    )
    due = {}
    for row in await cursor.fetchall():
        made = _date_of(row["created_at"])
        if made is None:
            continue
        wait = (CHANNEL_LIFETIME_DAYS - 1 if row["notice_type"] == "day_after"
                else CHANNEL_FALLBACK_DAYS)
        if today >= made + timedelta(days=wait):
            due.setdefault(row["channel_id"], row)

    for channel_id, row in due.items():
        try:
            if await channel_deleted_noted(channel_id):
                continue
            log.info(
                "Удаляю канал %s (ДР пользователя %s, год %s, команда %s)",
                channel_id, row["user_id"], row["year"], row["team_id"],
            )
            if await run_in_thread(delete_channel, channel_id):
                # Сохраняем факт удаления, чтобы не пытаться удалить повторно
                await save_notice(
                    row["user_id"], row["year"], "channel_deleted",
                    channel_id=channel_id, team_id=row["team_id"],
                )
            else:
                _error_plain("Канал %s не удалён — повторю позже", channel_id)
        except Exception:
            _error("Ошибка удаления канала %s", channel_id)


async def run_letter_cleanup_check():
    """
    Через 7 дней после ДР удаляет послание и пишет об этом в ЛС — только тем,
    у кого послание было. Анкер — notice 'day_of' (ставится КАЖДОМУ имениннику в
    день ДР, team_id=''; если день пропущен — датой ДР, см. _note_missed_day_of),
    поэтому чистка срабатывает и у тех, у кого не было командного канала.
    Сравниваются даты, а не секунды.
    """
    today = today_local()
    cursor = await common.db.execute(
        "SELECT user_id, year, created_at FROM birthday_notices WHERE notice_type = 'day_of'"
    )
    rows = await cursor.fetchall()

    for row in rows:
        user_id = row["user_id"]
        year = row["year"]
        made = _date_of(row["created_at"])
        if made is None or today < made + timedelta(days=CHANNEL_LIFETIME_DAYS):
            continue
        try:
            if await notice_exists(user_id, year, "letter_cleared"):
                continue

            cur = await common.db.execute(
                "SELECT letter_to_others FROM users WHERE user_id = ?", (user_id,)
            )
            u = await cur.fetchone()
            had_letter = bool(u and u["letter_to_others"])

            if had_letter:
                async with common.transaction():
                    await common.db.execute(
                        "UPDATE users SET letter_to_others = NULL WHERE user_id = ?",
                        (user_id,),
                    )
                dm = await run_in_thread(get_dm_channel_id, user_id)
                if dm:
                    await run_in_thread(
                        create_post_once,
                        {
                            "channel_id": dm,
                            "message": (
                                "Привет, надеюсь, твой день рождения прошёл хорошо. "
                                "Я удалил твоё послание и временную ДР-группу, а за 2 недели "
                                "до следующего ДР предложу добавить новое послание и обновить "
                                "список желаний."
                            ),
                        },
                    )
            # notice ставим всегда — чтобы не проверять этого пользователя повторно
            await save_notice(user_id, year, "letter_cleared")
        except Exception:
            _error("Ошибка letter_cleanup для user_id=%s", user_id)


async def run_daily_birthday_checks():
    """Один прогон всех проверок. Возвращает число ошибок (0 — всё прошло)."""
    global _errors
    _errors = 0
    log.info("Запускаю ежедневную проверку дней рождения")
    await run_two_weeks_before_check()
    await run_week_before_check()
    await run_day_of_check()
    await run_day_after_check()
    await run_channel_delete_check()
    await run_letter_cleanup_check()
    return _errors


async def _run_day_with_retries():
    """Прогон дня; если были ошибки — повторяем каждые RETRY_EVERY_MIN минут до
    RETRY_UNTIL_HOUR (все шаги идемпотентны, лишний прогон ничего не задвоит)."""
    day = today_local()
    errors = await run_daily_birthday_checks()
    while errors:
        if today_local() != day or now_local().hour >= RETRY_UNTIL_HOUR:
            log.warning("Проверка дня прошла с ошибками (%d), повторы на сегодня закончены", errors)
            return
        log.warning("Проверка прошла с ошибками (%d) — повтор через %d мин.", errors, RETRY_EVERY_MIN)
        await asyncio.sleep(RETRY_EVERY_MIN * 60)
        if today_local() != day:
            return
        errors = await run_daily_birthday_checks()


async def birthday_scheduler():
    """
    Планировщик проверки дней рождения.

    в енв SCHEDULER_MODE=:
      prod — раз в сутки в RUN_HOUR:00; если бот запущен позже этого часа —
             сразу (иначе перезапуск днём оставил бы день без поздравлений);
             при ошибках — повторы в тот же день
      test — каждые N минут из енв SCHEDULER_INTERVAL (или 10)

    При неизвестном SCHEDULER_MODE не падаем молча, а логируем ошибку
    и откатываемся к режиму 'prod'.
    """
    mode = os.getenv("SCHEDULER_MODE", "prod").strip().lower()

    if mode not in ("prod", "test"):
        log.error(
            "Неизвестный SCHEDULER_MODE=%r — допустимы 'prod' или 'test'. "
            "Использую режим 'prod'.",
            mode,
        )
        mode = "prod"

    if mode == "test":
        raw_interval = os.getenv("SCHEDULER_INTERVAL", "10")
        try:
            interval_minutes = int(raw_interval)
            if interval_minutes <= 0:
                raise ValueError("интервал должен быть положительным")
        except ValueError:
            log.error(
                "Некорректный SCHEDULER_INTERVAL=%r — использую 10 мин.", raw_interval
            )
            interval_minutes = 10
        log.info(
            "Планировщик запущен в тестовом режиме — проверка каждые %d мин.",
            interval_minutes,
        )
        while True:
            try:
                await run_daily_birthday_checks()
            except Exception:
                log.exception("Ошибка в ежедневной проверке дней рождения")
            log.info("Следующая проверка через %d мин.", interval_minutes)
            await asyncio.sleep(interval_minutes * 60)
    elif mode == "prod":
        log.info("Проверка ежедневно в %d:00 (таймзона %s)", RUN_HOUR, common.BOT_TZ.key)
        if now_local().hour >= RUN_HOUR:
            log.info("Сегодняшняя проверка могла не пройти — запускаю её сразу")
            try:
                await _run_day_with_retries()
            except Exception:
                log.exception("Ошибка в ежедневной проверке дней рождения")
        while True:
            now = now_local()
            target = now.replace(hour=RUN_HOUR, minute=0, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)
            wait_seconds = (target - now).total_seconds()
            log.info(
                "Следующая проверка дней рождения запланирована на %s (через %.0f сек)",
                target,
                wait_seconds,
            )
            await asyncio.sleep(wait_seconds)
            try:
                await _run_day_with_retries()
            except Exception:
                log.exception("Ошибка в ежедневной проверке дней рождения")
