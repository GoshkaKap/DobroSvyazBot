"""Telegram, фоновые задания и запуск."""
import argparse
import fcntl
import json
import logging
import os
import shlex
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

from requests import RequestException, Timeout
from telebot import TeleBot, apihelper, types

from config import Config, TICK_SECONDS
from copy_text import t
from game import OUTCOMES, Game, Refused, migrate, transaction
from ui import Interface, View, button, clipped

LOG = logging.getLogger("dobrosvyaz")
DEFAULT_CONFIG = Path(__file__).with_name("season.toml")
DEFAULT_DB = Path(__file__).parent / "data" / "game.sqlite3"
API_ERRORS = (apihelper.ApiException, RequestException)


def telegram_error(error):
    # Ошибки транспорта могут содержать URL с токеном.
    if isinstance(error, Timeout):
        return 0, t("delivery.network_timeout"), 0
    if not isinstance(error, apihelper.ApiTelegramException):
        code = getattr(getattr(error, "result", None), "status_code", 0)
        return code, t("delivery.http_error", code=code) if code else t("delivery.network_error"), 0
    code = error.error_code
    description = error.description.lower()
    retry = error.result_json.get("parameters", {}).get("retry_after", 0)
    if "chat not found" in description:
        return code, t("delivery.chat_not_found"), retry
    if code == 403:
        return code, t("delivery.recipient_unavailable"), retry
    return code, t("delivery.api_error", code=code), retry


class Application:
    def __init__(self, path, config, bot):
        self.path, self.config, self.bot = path, config, bot
        self.bot_username = None
        self.stop = threading.Event()

    def process(self, update, now=None):
        callback, membership = update.callback_query, update.my_chat_member
        message = callback.message if callback else update.message
        source = callback or membership or message
        chat = membership.chat if membership else getattr(message, "chat", None)
        sender = getattr(source, "from_user", None)
        uid = sender.id if sender and not sender.is_bot and chat and chat.type == "private" and chat.id == sender.id else None

        with transaction(self.path) as db:
            g = Game(db, self.config, now)
            if not g.run("INSERT OR IGNORE INTO updates(id,processed) VALUES(?,?)", update.update_id, g.now).rowcount:
                return None, None
            g.advance()
            if uid is None:
                return None, None

            g.user(uid)
            g.set_username(uid, sender.username)
            if membership:
                status = membership.new_chat_member.status
                if status in {"kicked", "member"}:
                    g.run("UPDATE users SET deliverable=? WHERE telegram_id=?", status == "member", uid)
                if status == "member":
                    g.sync_review_notices(uid)
                    g.activate_queued_pairs()
                return uid, None

            reachable = g.one("SELECT deliverable FROM users WHERE telegram_id=?", uid)[0]
            if not reachable:
                g.user(uid, reachable=True)
            g.sync_review_notices(uid)
            ui = Interface(g, uid, update.update_id, bot_username=self.bot_username)
            try:
                ui.rate("interaction", 10, 25)
            except Refused as error:
                return uid, str(error)

            db.execute("SAVEPOINT interaction")
            try:
                view = ui.on_callback(callback.data) if callback else ui.on_text(message.text or "")
            except Refused as error:
                db.execute("ROLLBACK TO interaction")
                view = str(error) if callback else View(str(error))
            else:
                g.activate_queued_pairs()
            db.execute("RELEASE interaction")
            return uid, view

    def reply(self, update, uid, view):
        callback = update.callback_query
        if callback:
            alert = clipped(view, 195) if isinstance(view, str) else None
            try:
                self.bot.answer_callback_query(callback.id, text=alert, show_alert=bool(alert))
            except API_ERRORS:
                pass
        if uid is None or view is None or (callback and isinstance(view, str)):
            return
        if isinstance(view, str):
            view = View(view)
        options = view.message_options()
        try:
            if callback and view.send_new:
                self.bot.send_message(uid, view.text, **options)
                self.bot.edit_message_reply_markup(uid, callback.message.message_id)
                return
            if callback:
                try:
                    self.bot.edit_message_text(view.text, uid, callback.message.message_id, **options)
                    return
                except apihelper.ApiTelegramException as error:
                    if "message is not modified" in error.description:
                        return
                    if error.error_code != 400:
                        raise
            self.bot.send_message(uid, view.text, **options)
        except API_ERRORS as error:
            LOG.info("Ответ пользователю: %s", telegram_error(error)[1])

    def next_delivery(self, now=None):
        with transaction(self.path) as db:
            g = Game(db, self.config, now)
            row = g.one("""SELECT o.* FROM outbox o JOIN seasons s ON s.id=o.season
                           WHERE s.series=? AND o.status IN ('pending','retry')
                           AND (s.paused_at IS NULL OR o.kind NOT IN ('new','started'))
                           AND (o.kind<>'new' OR NOT EXISTS (
                               SELECT 1 FROM pairs p WHERE p.id=o.object_id AND p.closed IS NULL
                               AND p.paused_at IS NOT NULL))
                           AND o.next_attempt<=? ORDER BY o.id LIMIT 1""", g.c.id, g.now)
            if not row:
                return None
            current_id = g.id
            g = Game(db, self.config, g.now, season_id=row["season"])
            data = json.loads(row["payload"])
            ui = Interface(g, row["recipient"], 0)
            match row["kind"]:
                case "new":
                    try:
                        view = ui.task(row["object_id"])
                    except Refused:
                        g.run("UPDATE outbox SET status='obsolete' WHERE id=?", row["id"])
                        view = None
                case "expired":
                    status = ui.status(g.participant(data["participant"]))
                    view = View(t("notifications.expiry", pair=row['object_id'], delta=data['delta'], balance=data['balance'], status=status), (button(t("buttons.task"), "task"),))
                case "pair_closed":
                    view = View(t("notifications.pair_closed", pair=row["object_id"], outcome=OUTCOMES[data["outcome"]],
                                  delta=data["delta"], balance=data["balance"]), (button(t("buttons.task"), "task"),))
                case "referral_bonus":
                    view = View(t("referrals.bonus", points=data["points"]))
                case "final":
                    sequence = g.season()["sequence"]
                    view = View(data["parts"][row["part"]], (button(t("ranking.final"), f"season_rank:{sequence}:0"),))
                case "started":
                    if g.id != current_id or g.season()["state"] != "running":
                        g.run("UPDATE outbox SET status='obsolete' WHERE id=?", row["id"])
                        view = None
                    else:
                        view = View(t("notifications.game_started"), (button(t("buttons.task"), "task"),
                                                                      button(t("buttons.profile"), "profile")))
                case "changes":
                    view = View(t("notifications.request_changes", reason=data["reason"]),
                                (button(t("buttons.edit_profile"), "form"),))
                case "removed":
                    view = View(t("readmission.removed"), (button(t("buttons.send_profile"), "form"),))
                case "readmission":
                    request = g.readmission(row["object_id"])
                    if (g.id != current_id or row["recipient"] not in g.c.admins or
                            not request or request["status"] != "pending"):
                        g.run("UPDATE outbox SET status='obsolete' WHERE id=?", row["id"])
                        view = None
                    else:
                        view = ui.readmission_review(row["object_id"])
                case "readmission_result":
                    text = t("readmission.approved") if data["approved"] else t("readmission.denied")
                    view = View(text, (button(t("buttons.menu"), "home"),))
                case "correction_approved":
                    view = View(t("correction.approved"), (button(t("buttons.task"), "task"),))
                case _:
                    view = View(t("notifications.admin_message", message=data['text']), (button(t("buttons.menu"), "home"),))
            return row, view

    def delivery_result(self, row, error=None, now=None):
        with transaction(self.path) as db:
            g = Game(db, self.config, now, season_id=row["season"])
            result = t("delivery.sent")
            if error is None:
                if row["kind"] == "final" and row["part"] + 1 < len(json.loads(row["payload"])["parts"]):
                    g.run("UPDATE outbox SET part=part+1,retries=0,error=NULL WHERE id=?", row["id"])
                    return
                g.run("UPDATE outbox SET status='sent',error=NULL,delivered_at=? WHERE id=?", g.now, row["id"])
            else:
                code, result, retry_after = telegram_error(error)
                attempts = row["retries"] + 1
                retry = attempts < 8 and (code in {0, 429} or code >= 500)
                delay = max(retry_after, min(900, 2 ** attempts))
                g.run("UPDATE outbox SET status=?,retries=?,next_attempt=?,error=? WHERE id=?",
                      "retry" if retry else "undeliverable", attempts, g.now + delay, result, row["id"])
                if code == 403 or (isinstance(error, apihelper.ApiTelegramException)
                                   and "chat not found" in error.description.lower()):
                    g.run("UPDATE users SET deliverable=0 WHERE telegram_id=?", row["recipient"])
                if code == 429:
                    g.run("UPDATE outbox SET next_attempt=MAX(next_attempt,?) WHERE status IN ('pending','retry')",
                          g.now + max(1, retry_after))
            if row["admin"] is not None:
                g.audit(row["admin"], "delivery", row["id"], result=result)

    def deliver(self):
        for _ in range(10):
            work = None if self.stop.is_set() else self.next_delivery()
            if work is None:
                break
            row, view = work
            if view is None:
                continue
            try:
                self.bot.send_message(row["recipient"], view.text, **view.message_options())
            except API_ERRORS as error:
                self.delivery_result(row, error)
                if telegram_error(error)[0] == 429:
                    break
            else:
                self.delivery_result(row)

    def worker(self):
        next_tick = 0
        while not self.stop.is_set():
            try:
                if time.monotonic() >= next_tick:
                    with transaction(self.path) as db:
                        g = Game(db, self.config)
                        g.advance()
                        g.scheduled_pairing()
                    next_tick = time.monotonic() + TICK_SECONDS
                self.deliver()
            except sqlite3.Error as error:
                LOG.error("Фоновая обработка: %s", type(error).__name__)
            self.stop.wait(1)

    def refresh_usernames(self):
        with transaction(self.path) as db:
            g = Game(db, self.config)
            users = g.all("""SELECT telegram_id FROM users WHERE username_checked_at IS NULL
                             AND deliverable=1 ORDER BY telegram_id LIMIT 20""")
        for user in users:
            if self.stop.is_set():
                break
            uid = user["telegram_id"]
            try:
                chat = self.bot.get_chat(uid)
            except API_ERRORS as error:
                code, _, retry = telegram_error(error)
                if code not in {400, 403}:
                    return max(TICK_SECONDS, retry)
                # Чат недоступен. Следующее сообщение пользователя обновит имя.
                with transaction(self.path) as db:
                    db.execute("""UPDATE users SET username_checked_at=0
                                  WHERE telegram_id=? AND username_checked_at IS NULL""", (uid,))
                continue
            with transaction(self.path) as db:
                g = Game(db, self.config)
                if g.one("SELECT 1 FROM users WHERE telegram_id=? AND username_checked_at IS NULL", uid):
                    g.set_username(uid, chat.username)
            if self.stop.wait(0.1):
                break
        return TICK_SECONDS

    def username_worker(self):
        while not self.stop.is_set():
            try:
                delay = self.refresh_usernames()
            except sqlite3.Error as error:
                LOG.error("Проверка Telegram-имён: %s", type(error).__name__)
                delay = TICK_SECONDS
            self.stop.wait(delay)

    def run(self):
        if self.bot.get_webhook_info().url:
            raise ValueError("Для long polling сначала отключите действующий webhook")
        self.bot_username = self.bot.get_me().username
        commands = [types.BotCommand("start", t("commands.start")), types.BotCommand("cancel", t("commands.cancel"))]
        self.bot.set_my_commands(commands)
        admin_commands = [*commands, types.BotCommand("admin", t("commands.admin"))]
        for uid in self.config.admins:
            try:
                self.bot.set_my_commands(admin_commands, scope=types.BotCommandScopeChat(uid))
            except API_ERRORS as error:
                LOG.info("Меню администратора: %s", telegram_error(error)[1])
        worker = threading.Thread(target=self.worker)
        worker.start()
        threading.Thread(target=self.username_worker, daemon=True).start()
        offset = None
        try:
            while True:
                try:
                    # Подтверждаем обновления Telegram только после фиксации транзакции.
                    updates = self.bot.get_updates(offset=offset, long_polling_timeout=12,
                                                   allowed_updates=["message", "callback_query", "my_chat_member"])
                    if not updates:
                        offset = None
                    for update in updates:
                        uid, view = self.process(update)
                        offset = update.update_id + 1
                        self.reply(update, uid, view)
                except API_ERRORS as error:
                    code, label, retry_after = telegram_error(error)
                    if code in {401, 409}:
                        raise
                    LOG.warning("Получение обновлений: %s", label)
                    self.stop.wait(max(2, retry_after))
                except sqlite3.Error as error:
                    LOG.error("Обработка обновления: %s", type(error).__name__)
                    self.stop.wait(2)
        finally:
            self.stop.set()
            worker.join()


@contextmanager
def process_lock(database):
    database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = database.with_suffix(database.suffix + ".lock")
    with path.open("a") as lockfile:
        try:
            fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Эта база уже используется процессом бота") from None
        yield


def load_launch_env(path):
    if not path.is_file():
        return
    names = {"BOT_TOKEN", "ADMIN_IDS"}
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        name, separator, value = line.strip().removeprefix("export ").partition("=")
        name = name.strip()
        if not separator or name not in names or name in os.environ:
            continue
        try:
            value, = shlex.split(value, comments=True)
        except ValueError:
            raise ValueError(f"{path.name}, строка {number}: проверьте значение {name}") from None
        os.environ[name] = value


def main():
    parser = argparse.ArgumentParser(description="Telegram-бот новогодней игры")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check-config", action="store_true")
    action.add_argument("--backup", metavar="FILE", type=Path)
    action.add_argument("--restore", metavar="FILE", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    database = args.db.resolve()
    try:
        if args.backup:
            copy_database(database, args.backup.resolve())
            print("Резервная копия проверена.")
            return
        if args.restore:
            with process_lock(database):
                copy_database(args.restore.resolve(), database)
            print("База восстановлена.")
            return
        load_launch_env(args.config.with_name(".env"))
        config = Config.load(args.config)
        if args.check_config:
            print("Настройки сезона проверены.")
            return
        token = os.getenv("BOT_TOKEN")
        if not token:
            raise ValueError("Укажите BOT_TOKEN в .env или окружении")
        telegram = TeleBot(token, threaded=False, disable_web_page_preview=True)
        with process_lock(database):
            migrate(database)
            with transaction(database) as db:
                Game(db, config).initialize()
            Application(database, config, telegram).run()
    except KeyboardInterrupt:
        return
    except API_ERRORS as error:
        parser.exit(1, f"Запуск остановлен. {telegram_error(error)[1]}\n")
    except (ValueError, KeyError, TypeError, AttributeError, OSError, sqlite3.Error) as error:
        parser.exit(1, f"Запуск остановлен. {error}\n")


def copy_database(source, destination):
    if not source.is_file():
        raise ValueError("Исходная БД не найдена")
    if any(path.exists() for path in (destination, Path(f"{destination}-wal"), Path(f"{destination}-shm"))):
        raise ValueError("Укажите новый путь для копии или восстановления")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
        if src.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Исходная БД повреждена")
        destination.touch(mode=0o600, exist_ok=False)
        try:
            with closing(sqlite3.connect(destination)) as dst:
                src.backup(dst)
                if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or dst.execute(
                    "PRAGMA foreign_key_check"
                ).fetchone():
                    raise ValueError("Копия не прошла проверку целостности")
        except BaseException:
            destination.unlink()
            raise


if __name__ == "__main__":
    main()
