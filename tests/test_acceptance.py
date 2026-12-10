import ast
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from telebot import types
from telebot.apihelper import ApiTelegramException

from app import Application, copy_database
from config import Config
from copy_text import t
from game import Game, PAIR_SECONDS, Refused, SKIP_SECONDS, form_revision, migrate, transaction
from ui import Interface

START = 1_800_000_000
ADMIN = 990


class Acceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Path(temporary.name) / "game.sqlite3"
        migrate(self.db)
        self.c = Config("test", ZoneInfo("Europe/Moscow"),
                        tuple(f"Тестовая фраза {i}" for i in range(20)),
                        frozenset({ADMIN}))
        self.c.validate()
        self.telegram = Mock()
        self.app = Application(self.db, self.c, self.telegram)
        with transaction(self.db) as db:
            Game(db, self.c, START - 1).initialize()

    def register(self, game, uid, description=None, alias=None, *, class_label="9А", moderated=True):
        game.user(uid)
        game.save_form(uid, {"name": f"Игрок {uid}", "class": class_label, "alias": alias or f"Псевдоним {uid}",
                             "description": description or f"Подробное описание игрока номер {uid}"})
        pid = game.person(uid)["id"]
        if moderated:
            game.run("UPDATE participants SET moderation_approved=1 WHERE id=?", pid)
        return pid

    def roster(self, game, count):
        game.now = START - 1
        game.start_game(ADMIN)
        result = [self.register(game, uid) for uid in range(1, count + 1)]
        game.now = START
        return result

    @staticmethod
    def callback(uid, event, data):
        return types.Update.de_json({
            "update_id": event,
            "callback_query": {"id": str(event), "from": {"id": uid, "is_bot": False, "first_name": "Участник"},
                               "message": {"chat": {"id": uid, "type": "private"}, "message_id": 1, "date": 1},
                               "data": data, "chat_instance": "chat"},
        })

    @staticmethod
    def api_error(code, retry=0):
        return ApiTelegramException("sendMessage", None, {
            "error_code": code, "description": "Ошибка Telegram", "parameters": {"retry_after": retry},
        })

    def test_normalized_uniqueness_concurrent(self):
        gate = threading.Barrier(2)
        with transaction(self.db) as db:
            Game(db, self.c, START - 2).start_game(ADMIN)

        def create(uid, description):
            gate.wait()
            with transaction(self.db) as db:
                g = Game(db, self.c, START - 1)
                try:
                    self.register(g, uid, description)
                    return True
                except Refused:
                    return False

        with ThreadPoolExecutor(2) as pool:
            result = [pool.submit(create, 1, "Зелёный  шарф на  большой перемене"),
                      pool.submit(create, 2, "зеленый шарф на большой перемене")]
            self.assertCountEqual([future.result() for future in result], [True, False])

    def test_admin_and_assignment_privacy(self):
        with transaction(self.db) as db:
            g = Game(db, self.c)
            a, b, _ = self.roster(g, 3)
            pair = g.assign(a, b)
            view = Interface(g, 1, 0).task()
            own, other = g.assignment(pair, a), g.assignment(pair, b)
            self.assertIn(own["phrase"], view.text)
            self.assertNotIn(other["phrase"] + "\n", view.text)
            self.assertNotIn(g.participant(b)["alias"], view.text)
            self.assertNotIn("Игрок 2", view.text)
        for event, action in enumerate((f"person:{b}", f"pdetail:{pair}", f"dq:{b}", "admin", f"choose:{pair}"), 1):
            _, view = self.app.process(self.callback(3, event, action), START + 1)
            self.assertIn("доступ", view.lower())

    def test_automatic_and_manual_assignment_concurrency(self):
        with transaction(self.db) as db:
            a, b, _ = self.roster(Game(db, self.c), 3)
        gate = threading.Barrier(2)

        def assign(manual):
            gate.wait()
            with transaction(self.db) as db:
                g = Game(db, self.c, START + 1)
                if manual:
                    try:
                        g.assign(a, b, ADMIN)
                    except Refused:
                        pass
                else:
                    g.match()

        with ThreadPoolExecutor(2) as pool:
            for future in [pool.submit(assign, False), pool.submit(assign, True)]:
                future.result()
        with transaction(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pairs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM active_slots").fetchone()[0], 2)

    def test_repeat_rules_and_expiry(self):
        with transaction(self.db) as db:
            g = Game(db, self.c)
            a, b = self.roster(g, 2)
            pair = g.assign(a, b)
            g.now += PAIR_SECONDS
            g.advance()
            self.assertEqual(g.pair(pair)["outcome"], "expired")
            self.assertFalse(g.compatible(b, a))
            g.now += self.c.retry_hours * 3600
            self.assertTrue(g.compatible(b, a))
            pair = g.assign(b, a)
            g.skip(2, pair)
            g.now += 2 * PAIR_SECONDS
            self.assertFalse(g.compatible(b, a))

    def test_admin_can_repeat_pairs_that_automatic_matching_rejects(self):
        with transaction(self.db) as db:
            game = Game(db, self.c)
            a, b = self.roster(game, 2)
            first = game.assign(a, b)
            game.skip(1, first)
            self.assertEqual(game.match(), [])
            with self.assertRaises(Refused):
                game.assign(a, b)
            repeated = game.assign(a, b, ADMIN)
            with self.assertRaises(Refused):
                game.assign(a, b, ADMIN)
            game.answer(1, repeated, game.assignment(repeated, a)["correct"])
            game.answer(2, repeated, game.assignment(repeated, b)["correct"])
            self.assertEqual(game.participant(a)["status"], "completed")
            game.user(ADMIN)
            admin = Interface(game, ADMIN, 1)
            choices = admin.on_callback("pair_first:0")
            self.assertIn(f"first:{a}", [value for row in choices.rows for _, value in row])
            choices = admin.on_callback(f"first:{a}")
            self.assertIn(f"second:{b}", [value for row in choices.rows for _, value in row])
            confirmation = admin.on_callback(f"second:{b}")
            admin.on_callback(confirmation.rows[0][0][1])
            manual = game.active(a)
            self.assertTrue(manual["manual"])
            game.break_pair(ADMIN, manual["id"], "Тест", False)
            self.assertEqual(game.participant(a)["status"], "completed")
            self.assertEqual(game.match(), [])

    def test_answers_persist_and_updates_are_idempotent(self):
        with transaction(self.db) as db:
            g = Game(db, self.c)
            a, b = self.roster(g, 2)
            pair = g.assign(a, b)
            first, second = g.assignment(pair, a), g.assignment(pair, b)
            options = json.loads(first["options"])
            self.assertEqual(len({value for _, value in options}), 4)
            self.assertNotIn(first["phrase"], [value for _, value in options])
        event = self.callback(1, 11, f"ans:{pair}:{first['correct']}")
        _, view = self.app.process(event, START + 1)
        self.assertIn("Ожидаем", view.text)
        self.assertNotIn("ans:", view.markup().to_json())
        restarted = Application(self.db, self.c, self.telegram)
        self.assertEqual(restarted.process(event, START + 2), (None, None))
        _, view = restarted.process(self.callback(1, 12, f"ans:{pair}:{first['correct']}"), START + 2)
        self.assertIn("уже принят", view)
        _, view = restarted.process(self.callback(2, 13, f"ans:{pair}:{second['correct']}"), START + 3)
        self.assertIn("Баланс: 10", view.text)
        with transaction(self.db) as db:
            g = Game(db, self.c, START + 3)
            self.assertEqual(g.pair(pair)["outcome"], "success")
            self.assertEqual([g.stats(pid)["balance"] for pid in (a, b)], [10, 10])
            self.assertEqual([g.participant(pid)["status"] for pid in (a, b)], ["completed", "completed"])
            self.assertEqual({row[0] for row in g.all("SELECT DISTINCT kind FROM outbox")}, {"new", "pair_closed"})

    def test_wrong_after_partner_correct(self):
        with transaction(self.db) as db:
            g = Game(db, self.c)
            a, b = self.roster(g, 2)
            pair = g.assign(a, b)
            g.answer(1, pair, g.assignment(pair, a)["correct"])
            info = g.assignment(pair, b)
            wrong = next(token for token, _ in json.loads(info["options"]) if token != info["correct"])
            g.answer(2, pair, wrong)
            self.assertEqual([g.stats(pid)["balance"] for pid in (a, b)], [0, -10])
            self.assertFalse(g.compatible(a, b))
            with self.assertRaises(Refused):
                g.answer(2, pair, wrong)

    def test_pair_closure_notifies_both_players_for_every_outcome(self):
        outcomes = {
            "success": (10, 10), "wrong": (-10, 0), "skip": (0, 5), "absence": (0, 0),
            "exit": (0, 0), "break": (0, 0), "dq": (0, 0),
            "expired": (0, 0), "end": (0, 0),
        }
        expected = {}
        with transaction(self.db) as db:
            game = Game(db, self.c)
            players = self.roster(game, len(outcomes) * 2)
            game.user(ADMIN)
            for index, (outcome, deltas) in enumerate(outcomes.items()):
                a, b = players[index * 2:index * 2 + 2]
                first, second = (game.participant(pid)["telegram_id"] for pid in (a, b))
                pair_id = game.assign(a, b)
                expected[pair_id] = (outcome, dict(zip((first, second), deltas)))
                match outcome:
                    case "success":
                        game.answer(first, pair_id, game.assignment(pair_id, a)["correct"])
                        game.answer(second, pair_id, game.assignment(pair_id, b)["correct"])
                    case "wrong":
                        info = game.assignment(pair_id, a)
                        wrong = next(token for token, _ in json.loads(info["options"]) if token != info["correct"])
                        game.answer(first, pair_id, wrong)
                    case "skip":
                        game.skip(first, pair_id)
                    case "absence" | "exit":
                        game.participation(first, outcome, pair_id)
                    case "break":
                        game.break_pair(ADMIN, pair_id, "Тест", False)
                    case "dq":
                        game.disqualify(ADMIN, a, "Тест", pair_id)
                    case "expired":
                        game.now += PAIR_SECONDS
                        game.advance()
                        game.advance()
                    case "end":
                        game.finish(ADMIN)
            game.run("UPDATE outbox SET status='sent' WHERE kind NOT IN ('expired','pair_closed')")
            now = game.now

        delivered = set()
        while delivery := self.app.next_delivery(now):
            row, view = delivery
            pair_id, recipient = row["object_id"], row["recipient"]
            outcome, points = expected[pair_id]
            payload = json.loads(row["payload"])
            self.assertEqual((payload["outcome"], payload["delta"], payload["balance"]),
                             (outcome, points[recipient], points[recipient]))
            self.assertIn(f"{points[recipient]:+d}", view.text)
            self.assertNotIn((pair_id, recipient), delivered)
            delivered.add((pair_id, recipient))
            self.app.delivery_result(row, now=now)
        self.assertEqual(len(delivered), len(outcomes) * 2)

    def test_skip_cooldown_exit_and_absence(self):
        with transaction(self.db) as db:
            g = Game(db, self.c)
            a, b, c, d = self.roster(g, 4)
            pair = g.assign(a, b)
            g.skip(1, pair)
            self.assertEqual([g.stats(pid)["balance"] for pid in (a, b)], [0, 5])
            next_pair = g.assign(a, c)
            g.now += SKIP_SECONDS - 1
            with self.assertRaises(Refused):
                g.skip(1, next_pair)
            g.now += 1
            g.skip(1, next_pair)
            third = g.assign(a, d)
            g.participation(1, "absence", third)
            self.assertEqual(g.pair(third)["outcome"], "absence")
            self.assertEqual(g.stats(d)["balance"], 0)
            self.assertEqual(g.participant(a)["status"], "absent")
            midnight = g.participant(a)["absent_until"]
            self.assertFalse(g.compatible(a, d))
            g.now = midnight
            g.advance()
            self.assertTrue(g.compatible(a, d))
            pair = g.assign(a, d)
            g.participation(1, "exit", pair)
            self.assertEqual(g.pair(pair)["outcome"], "exit")
            self.assertEqual(g.participant(a)["status"], "exited")
            self.assertEqual(g.stats(d)["balance"], 0)
            with self.assertRaises(Refused):
                self.register(g, 1)

    def test_skip_rematches_immediately_and_appears_in_admin_history(self):
        with transaction(self.db) as db:
            game = Game(db, self.c)
            a, b, c = self.roster(game, 3)
            first = game.assign(a, b)
            player = Interface(game, 1, 1)
            scheduled = game.season()["next_pairing"]

            def skip(pair_id):
                view = player.on_callback(f"skip:{pair_id}")
                player.on_callback(view.rows[0][0][1])

            skip(first)
            self.assertEqual(game.pair(first)["outcome"], "skip")
            second = game.active(a)
            self.assertEqual({second["a"], second["b"]}, {a, c})
            self.assertTrue(game.one("SELECT 1 FROM outbox WHERE kind='new' AND recipient=1 AND object_id=?", second["id"]))
            self.assertIsNone(game.active(b))
            self.assertEqual(game.season()["next_pairing"], scheduled)
            game.now += SKIP_SECONDS
            skip(second["id"])
            self.assertIsNone(game.active(a))
            self.assertTrue(game.eligible(game.participant(a)))
            admin = Interface(game, ADMIN, 2)
            self.assertIn(((t("buttons.skip_history"), "skip_history:0"),), admin.on_callback("admin").rows)
            history = admin.on_callback("skip_history:0").text
            new = t("admin.skip_history_row", pair=second["id"], actor="Псевдоним 1", target="Псевдоним 3",
                    date=game.date(game.now))
            old = t("admin.skip_history_row", pair=first, actor="Псевдоним 1", target="Псевдоним 2",
                    date=game.date(game.now - SKIP_SECONDS))
            self.assertLess(history.index(new), history.index(old))
            with self.assertRaises(Refused):
                player.on_callback("skip_history:0")

    def test_penalty_snapshot_and_deadline(self):
        with transaction(self.db) as db:
            g = Game(db, self.c)
            ids = self.roster(g, 7)
            a = ids[0]
            self.assertEqual([g.penalty(s, b) for s, b in ((4, 200), (5, 50), (8, 80), (10, 100), (20, 200))],
                             [0, 4, 5, 5, 7])
            for index in range(1, 6):
                b = ids[index]
                pair = g.assign(a, b)
                self.assertEqual(g.assignment(pair, a)["penalty"], 0)
                g.answer(1, pair, g.assignment(pair, a)["correct"])
                g.answer(index + 1, pair, g.assignment(pair, b)["correct"])
            b = ids[6]
            pair = g.assign(a, b)
            self.assertIn("спишется 4", Interface(g, 1, 0).task().text)
            g.answer(1, pair, g.assignment(pair, a)["correct"])
            g.c = replace(self.c, protected_meetings=9)
        app = Application(self.db, g.c, self.telegram)
        _, view = app.process(self.callback(7, 31, f"skip:{pair}"), START + PAIR_SECONDS)
        self.assertIn("Срок истёк", view)
        _, view = app.process(self.callback(1, 32, f"ans:{pair}:invalid"), START + PAIR_SECONDS)
        self.assertIn("Срок истёк", view)
        with transaction(self.db) as db:
            g = Game(db, self.c, START + PAIR_SECONDS)
            self.assertEqual(g.pair(pair)["outcome"], "expired")
            self.assertEqual(g.stats(a)["balance"], 46)
            self.assertEqual(g.stats(b)["balance"], 0)
            self.assertEqual(g.one("SELECT COUNT(*) FROM ledger WHERE pair=?", pair)[0], 2)

    def test_queued_admin_pair_waits_without_blocking_matching_and_has_priority_after_skip(self):
        with transaction(self.db) as db:
            g = Game(db, self.c)
            a, b, c, d = self.roster(g, 4)
            current = g.assign(a, b)
            g.user(ADMIN)
            ui = Interface(g, ADMIN, 1)
            modes = ui.on_callback("create_pair")
            self.assertEqual([row[0][1] for row in modes.rows[:2]], ["pair_first:0", "queued_pair_first:0"])
            immediate = ui.on_callback("pair_first:0")
            self.assertNotIn(f"first:{a}", [row[0][1] for row in immediate.rows])
            queued = ui.on_callback("queued_pair_first:0")
            self.assertIn(f"queued_first:{a}", [row[0][1] for row in queued.rows])
            ui.on_callback(f"queued_first:{a}")
            confirmation = ui.on_callback(f"queued_second:{c}")
            self.assertEqual(ui.on_callback(confirmation.rows[0][0][1]).text, t("admin.pair_queued"))
            self.assertIsNone(g.active(c))
            with self.assertRaisesRegex(Refused, t("errors.player_already_queued")):
                g.queue_pair(ADMIN, c, d)

        with transaction(self.db) as db:
            g = Game(db, self.c, START + 1)
            other, = g.match()
            self.assertEqual((g.pair(other)["a"], g.pair(other)["b"]), (c, d))
            g.break_pair(ADMIN, other, "Проверка очереди", False)
            e = self.register(g, 5)
            g.skip_and_rematch(1, current)
            pair = g.active(a)
            self.assertEqual((pair["a"], pair["b"], pair["manual"]), (a, c, 1))
            self.assertIsNone(g.active(e))
            self.assertIsNone(g.one("SELECT 1 FROM queued_pairs"))
            self.assertEqual(g.activate_queued_pairs(), [])
            self.assertEqual(g.one("SELECT COUNT(*) FROM outbox WHERE kind='new' AND object_id=?", pair["id"])[0], 2)

    def test_rank_and_final_after_delayed_worker(self):
        with transaction(self.db) as db:
            g = Game(db, self.c)
            ids = self.roster(g, 6)
            pair = g.assign(ids[0], ids[1])
            g.skip(1, pair)
            second = g.assign(ids[4], ids[5])
            g.skip(5, second)
            places = [(1, 5), (1, 5), (2, 0), (2, 0), (2, 0), (2, 0)]
            self.assertEqual([(r["place"], r["balance"]) for r in g.rated()], places)
            earlier = g.assign(ids[0], ids[2])
            g.now = START + PAIR_SECONDS
            later = g.assign(ids[1], ids[3])
            g.now += 400
            g.finish(ADMIN)
            g.advance()
            with self.assertRaises(Refused):
                g.finish(ADMIN)
            self.assertEqual(g.pair(earlier)["outcome"], "expired")
            self.assertEqual(g.pair(later)["outcome"], "end")
            self.assertEqual([(r["place"], r["balance"]) for r in g.rated()], places)
            self.assertIn("Ваше место: 2", Interface(g, 3, 0).ranking(0).text)
            results = g.all("SELECT payload FROM outbox WHERE kind='final'")
            self.assertEqual(len(results), 6)
            self.assertIn("Псевдоним 2", json.loads(results[0]["payload"])["parts"][0])
            self.assertFalse(g.match())
            with self.assertRaises(Refused):
                g.answer(2, later, "no")
            g.run("UPDATE final_ranking SET place=3 WHERE balance=0")
            g.run("DROP TABLE queued_pairs")
            g.run("PRAGMA user_version=11")

        migrate(self.db)
        with transaction(self.db) as db:
            g = Game(db, self.c)
            self.assertEqual([(r["place"], r["balance"]) for r in g.rated()], places)

    def test_new_registration_updates_full_completion(self):
        with transaction(self.db) as db:
            g = Game(db, self.c, START - 1)
            g.start_game(ADMIN)
            a = self.register(g, 1)
            b = self.register(g, 2)
            self.assertFalse(g.has_completed(a))
            self.assertEqual(g.participant(a)["status"], "queued")
            pair = g.assign(a, b)
            g.answer(1, pair, g.assignment(pair, a)["correct"])
            g.answer(2, pair, g.assignment(pair, b)["correct"])
            self.assertEqual(g.participant(a)["status"], "completed")
            c = self.register(g, 3)
            self.assertFalse(g.has_completed(a))
            self.assertEqual(g.participant(a)["status"], "queued")

    def test_registration_dialog_without_administrator(self):
        app = self.app

        def message(event, body):
            return types.Update.de_json({"update_id": event, "message": {
                "message_id": event, "date": START - 5, "from": {"id": 1, "is_bot": False, "first_name": "Участник"},
                "chat": {"type": "private", "id": 1}, "text": body,
            }})

        _, view = app.process(message(1, "/start"), START - 5)
        self.assertIn(t("rules.quick"), view.text)
        self.assertIn(t("profile.ask_alias"), view.text)
        _, view = app.process(message(2, "Хвоя"), START - 5)
        self.assertIn(t("profile.ask_description"), view.text)
        appearance = "Кудрявые волосы\nКруглые очки"
        _, view = app.process(message(3, appearance), START - 5)
        self.assertIn(t("profile.ask_description_item"), view.text)
        _, view = app.process(self.callback(1, 4, view.rows[0][0][1]), START - 5)
        self.assertIn(t("profile.ask_description_place"), view.text)
        _, view = app.process(message(5, "У окна"), START - 5)
        self.assertIn(t("profile.ask_description_extra"), view.text)
        _, view = app.process(message(6, "На длинной перемене"), START - 5)
        self.assertIn(t("profile.ask_class"), view.text)
        self.assertNotIn(t("buttons.omit_name"), [label for row in view.rows for label, _ in row])
        _, view = app.process(message(7, "9 а"), START - 5)
        self.assertIn(t("profile.ask_name"), view.text)
        skip_name = self.callback(1, 8, view.rows[0][0][1])
        _, view = app.process(skip_name, START - 5)
        self.assertEqual(app.process(skip_name, START - 5), (None, None))
        description = appearance + "\n\nУ окна\n\nНа длинной перемене"
        self.assertIn(t("profile.preview"), view.text)
        self.assertIn(description, view.text)
        self.assertIn(t("profile.name_missing"), view.text)
        _, view = app.process(self.callback(1, 9, view.rows[0][0][1]), START - 5)
        self.assertIn(description, view.text)
        self.assertIn(t("admission.approved"), view.text)
        self.assertIn(((t("buttons.edit_profile"), "form"),), view.rows)
        _, welcome = app.process(message(10, "/start"), START - 5)
        self.assertIn(t("rules.quick"), welcome.text)
        self.assertNotIn(t("profile.ask_alias"), welcome.text)
        _, view = app.process(self.callback(1, 11, "task"), START)
        self.assertIn(t("status.waiting_for_start"), view.text)

    def test_referral_link_binds_only_the_first_valid_invitation_before_registration(self):
        self.app.bot_username = "DobroSvyazTestBot"
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            self.register(game, 1)
            self.register(game, 2)

        def invite(uid, event):
            _, view = self.app.process(self.callback(uid, event, "referrals"), START)
            return view

        def start(uid, event, payload=""):
            update = types.Update.de_json({"update_id": event, "message": {
                "message_id": event, "date": START, "from": {"id": uid, "is_bot": False, "first_name": "Участник"},
                "chat": {"type": "private", "id": uid}, "text": f"/start {payload}",
            }})
            return self.app.process(update, START)[1]

        _, menu = self.app.process(self.callback(1, 99, "home"), START)
        self.assertIn(((t("buttons.invite_friend"), "referrals"),), menu.rows)
        first = invite(1, 100)
        second = invite(2, 101)
        self.assertIn("https://t.me/DobroSvyazTestBot?start=ref_", first.text)
        first_code = first.text.split("?start=")[1].split()[0]
        second_code = second.text.split("?start=")[1].split()[0]
        self.assertNotEqual(first_code, second_code)
        self.assertIn(t("profile.ask_alias"), start(3, 102).text)
        start(3, 103, "ref_" + "0" * 32)
        start(3, 104, first_code)
        start(3, 105, second_code)
        start(1, 106, first_code)
        start(2, 107, first_code)
        self.assertEqual(invite(1, 108).text, first.text)
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            self.assertEqual([tuple(row) for row in game.all("SELECT invited,inviter FROM referrals")], [(3, 1)])
            self.register(game, 3)
        self.assertEqual(invite(1, 109).text, first.text.replace("друзей: 0", "друзей: 1"))

    def test_referral_points_use_the_balance_before_the_pair_and_send_anonymous_notices(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            game.start_game(ADMIN)
            inviter = self.register(game, 1)
            other = self.register(game, 4)
            opening_pair = game.assign(inviter, other)
            game.skip(4, opening_pair)
            code = game.referral_code(1)
            for uid in (2, 3):
                game.user(uid)
                game.bind_referral(uid, code)
            first = self.register(game, 2)
            second = self.register(game, 3)
            failed = game.assign(first, second)
            assignment = game.assignment(failed, first)
            wrong = next(code for code, _ in json.loads(assignment["options"]) if code != assignment["correct"])
            self.assertEqual(game.answer(2, failed, wrong), "wrong")
            self.assertEqual(game.stats(inviter)["balance"], 5)
            pair = game.assign(first, second, ADMIN)
            first_answer = game.assignment(pair, first)["correct"]
            second_answer = game.assignment(pair, second)["correct"]
            self.assertEqual(game.answer(2, pair, first_answer), "waiting")
            self.assertEqual(game.stats(inviter)["balance"], 5)
        answer = self.callback(3, 110, f"ans:{pair}:{second_answer}")
        self.app.process(answer, START + 1)
        self.assertEqual(self.app.process(answer, START + 1), (None, None))
        self.app.process(self.callback(3, 111, f"ans:{pair}:{second_answer}"), START + 1)
        with transaction(self.db) as db:
            game = Game(db, self.c, START + 1)
            stats = game.stats(inviter)
            self.assertEqual((stats["balance"], stats["assigned"], stats["successes"]), (15, 1, 0))
            self.assertEqual([row["delta"] for row in game.all(
                "SELECT delta FROM referral_ledger WHERE pair=? ORDER BY invited", pair)], [5, 5])
            self.assertEqual(next(row["balance"] for row in game.rated() if row["participant"] == inviter), 15)
            game.run("UPDATE outbox SET status='sent' WHERE kind<>'referral_bonus'")
        for _ in range(2):
            row, notice = self.app.next_delivery(START + 1)
            self.assertEqual((row["kind"], row["recipient"]), ("referral_bonus", 1))
            self.assertEqual(json.loads(row["payload"]), {"points": 5})
            self.assertEqual(notice.text, t("referrals.bonus", points=5))
            self.app.delivery_result(row, now=START + 1)
        self.assertIsNone(self.app.next_delivery(START + 1))
        with transaction(self.db) as db:
            game = Game(db, self.c, START + 2)
            with_inviter = game.assign(inviter, first, ADMIN)
            self.assertEqual(game.assignment(with_inviter, inviter)["start_balance"], 15)
            game.answer(1, with_inviter, game.assignment(with_inviter, inviter)["correct"])
            game.answer(2, with_inviter, game.assignment(with_inviter, first)["correct"])
            self.assertEqual(game.stats(inviter)["balance"], 29)

    def test_referral_link_survives_the_new_season_and_bonuses_reset(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            game.start_game(ADMIN)
            inviter = self.register(game, 1)
            code = game.referral_code(1)
            game.user(2)
            game.bind_referral(2, code)
            friend = self.register(game, 2)
            old_player = self.register(game, 3)
            game.participation(3, "exit", None)
            pair = game.assign(inviter, friend, ADMIN)
            game.answer(1, pair, game.assignment(pair, inviter)["correct"])
            game.answer(2, pair, game.assignment(pair, friend)["correct"])
            game.finish(ADMIN)
            self.assertEqual(game.rated()[0]["balance"], 15)
            archive = self.db.parent / "archives" / game.new_season(ADMIN)
            self.assertEqual(json.loads(archive.read_text())["referral_ledger"][0]["delta"], 5)
            self.assertEqual(game.referral_code(1), code)
            self.assertEqual(game.referral_count(1), 1)
            self.assertIsNone(game.participant(old_player))
            self.assertIsNone(game.person(3))
            game.bind_referral(3, code)
            self.assertIsNone(game.one("SELECT inviter FROM referrals WHERE invited=3"))
            inviter, friend = (game.person(uid)["id"] for uid in (1, 2))
            self.assertEqual(game.stats(inviter)["balance"], 0)
            pair = game.assign(inviter, friend, ADMIN)
            game.answer(1, pair, game.assignment(pair, inviter)["correct"])
            game.answer(2, pair, game.assignment(pair, friend)["correct"])
            self.assertEqual(game.stats(inviter)["balance"], 15)
            self.assertFalse(game.all("PRAGMA foreign_key_check"))

    def test_profile_draft_and_edit(self):
        with transaction(self.db) as db:
            g = Game(db, self.c, START - 101)
            g.user(1)
            ui = Interface(g, 1, 1)
            self.assertIn(t("profile.ask_alias"), ui.on_text("/start").text)
            ui.on_text("Лёд")
            self.assertIn(t("profile.ask_description"), ui.on_text("/start").text)
            view = ui.on_text("Серый шарф и белый рюкзак")
            self.assertIn(t("profile.ask_description_item"), ui.on_text("/start").text)
            for _ in range(3):
                view = ui.on_callback(view.rows[0][0][1])
            with self.assertRaises(Refused):
                ui.on_text("8АБ")
            ui.on_text("10А")
            preview = ui.on_text("Саша")
            ui.on_callback(preview.rows[0][0][1])
            self.assertEqual(g.season()["state"], "preparation")
            self.assertEqual(g.person(1)["admission"], "approved")
            self.assertEqual(g.person(1)["name"], "Саша")

            def choose(field):
                view = ui.on_callback("form")
                self.assertIn(t("profile.choose_field"), view.text)
                self.assertEqual(sum(row[0][1].startswith("edit_field:") for row in view.rows), 4)
                choice = next(row[0][1] for row in view.rows if row[0][1].endswith(f":{field}"))
                return ui.on_callback(choice)

            expected = {"alias": "Лёд", "description": "Серый шарф и белый рюкзак", "class": "10А", "name": "Саша"}
            for field, value, saved in (("alias", "Мороз", "Мороз"),
                                        ("class", "11 б", "11Б")):
                with self.subTest(field=field):
                    choose(field)
                    result = ui.on_text(value)
                    self.assertIn(t("profile.field_saved"), result.text)
                    expected[field] = saved
                    self.assertEqual({key: g.person(1)[key] for key in expected}, expected)

            view = choose("description")
            first_skip = view.rows[0][0][1]
            for _ in range(4):
                view = ui.on_callback(view.rows[0][0][1])
            self.assertIn(t("profile.description_required"), view.text)
            with self.assertRaises(Refused):
                ui.on_callback(first_skip)
            with self.assertRaises(Refused):
                ui.on_text("Я" * 501)
            for _ in range(3):
                view = ui.on_callback(view.rows[0][0][1])
            description = "Зелёный\nшарф"
            view = ui.on_text(description)
            self.assertIn(t("profile.description_preview", description=description), view.text)
            self.assertEqual(g.person(1)["description"], expected["description"])
            result = ui.on_callback(view.rows[0][0][1])
            self.assertIn(t("profile.field_saved"), result.text)
            expected["description"] = description
            self.assertEqual({key: g.person(1)[key] for key in expected}, expected)

            prompt = choose("name")
            clear_name = prompt.rows[0][0][1]
            ui.on_callback(clear_name)
            expected["name"] = ""
            self.assertEqual({key: g.person(1)[key] for key in expected}, expected)
            with self.assertRaises(Refused):
                ui.on_callback(clear_name)

            choose("class")
            with self.assertRaises(Refused):
                ui.on_text("11АБ")
            self.assertEqual(g.person(1)["class"], "11Б")
            with self.assertRaises(Refused):
                ui.on_text("12A")
            ui.on_text("11A")
            self.assertEqual(g.person(1)["class"], "11A")

    def test_class_checks_format_and_grade_range(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            for label, expected in (("6Б", "6Б"), ("8ё", "8Ё"), (" 11 z ", "11Z"), ("9 а", "9А")):
                self.assertEqual(game.class_label(label), expected)
            for label in ("", "5А", "12А", "9", "А9", "9АБ", "9-А", "9\nА", "9🙂"):
                with self.subTest(label=label), self.assertRaises(Refused):
                    game.class_label(label)

    def test_automatic_pairing_prefers_other_classes_and_leaves_a_chance_for_classmates(self):
        for index, (draw, expected_uid) in enumerate(((0.10, 3), (0.09, 2))):
            with self.subTest(draw=draw), transaction(self.db) as db:
                game = Game(db, self.c, START)
                if index:
                    game.finish(ADMIN)
                    game.new_season(ADMIN)
                else:
                    game.start_game(ADMIN)
                    for uid, label in enumerate(("8А", "8A", "8Б", "9А", "6А"), 1):
                        self.register(game, uid, class_label=label)
                    game.run("UPDATE participants SET class='12А' WHERE telegram_id=5")
                with patch("game.RANDOM.shuffle"), patch("game.RANDOM.random", return_value=draw):
                    pair_id, = game.match()
                pair = game.pair(pair_id)
                self.assertEqual(pair["a"], game.person(1)["id"])
                self.assertEqual(pair["b"], game.person(expected_uid)["id"])
                self.assertIsNone(game.active(game.person(4)["id"]))
                self.assertIsNone(game.active(game.person(5)["id"]))

    def test_skip_rematch_respects_categories_manual_pairs_and_active_class_edits(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            game.start_game(ADMIN)
            player = self.register(game, 1, class_label="8А")
            classmate = self.register(game, 2, class_label="8А")
            older = self.register(game, 3, class_label="9А")
            legacy = self.register(game, 4)
            game.run("UPDATE participants SET class='12А' WHERE id=?", legacy)
            with self.assertRaises(Refused):
                game.assign(player, older)
            with self.assertRaises(Refused):
                game.assign(older, legacy)
            pair = game.assign(player, older, ADMIN)
            with self.assertRaisesRegex(Refused, t("errors.class_change_active")):
                game.update_profile_field(1, "class", "10А")
            game.skip_and_rematch(1, pair)
            self.assertEqual(game.active(player)["b"], classmate)
            self.assertIsNone(game.active(older))
            self.assertIsNone(game.active(legacy))
            game.break_pair(ADMIN, game.active(player)["id"], "Проверка", False)
            game.update_profile_field(1, "class", "10А")
            self.assertEqual(game.person(1)["class"], "10А")
            self.assertTrue(game.assign(older, legacy, ADMIN))

    def test_full_completion_tracks_only_the_current_category(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            game.start_game(ADMIN)
            first = self.register(game, 1, class_label="6А")
            second = self.register(game, 2, class_label="8А")
            self.register(game, 3, class_label="9Б")
            pair = game.assign(first, second)
            game.answer(1, pair, game.assignment(pair, first)["correct"])
            game.answer(2, pair, game.assignment(pair, second)["correct"])
            self.assertTrue(game.has_completed(first))
            self.assertEqual(game.participant(first)["status"], "completed")
            self.register(game, 4, class_label="11Б")
            self.assertEqual(game.participant(first)["status"], "completed")
            game.update_profile_field(4, "class", "7А")
            self.assertEqual(game.participant(first)["status"], "queued")
            game.update_profile_field(4, "class", "11Б")
            self.assertEqual(game.participant(first)["status"], "completed")

    def test_player_history_shows_own_results_and_has_pages(self):
        with transaction(self.db) as db:
            game = Game(db, self.c)
            player, *partners = self.roster(game, 7)
            first = game.assign(player, partners[0])
            game.skip(2, first)
            second = game.assign(player, partners[1])
            game.break_pair(ADMIN, second, "Смена пары", False)
            third = game.assign(player, partners[2])
            info = game.assignment(third, player)
            wrong = next(token for token, _ in json.loads(info["options"]) if token != info["correct"])
            game.answer(1, third, wrong)
            current = game.assign(player, partners[3])
            unrelated = game.assign(partners[4], partners[5])
            ui = Interface(game, 1, 0)
            front = ui.on_callback("task_history:0")
            back = ui.on_callback("task_history:1")
            self.assertIn(t("task.active_history"), front.text)
            self.assertIn(t("task.history_delta", points=-10), front.text)
            self.assertIn(t("task.history_delta", points=5), back.text)
            self.assertIn(game.assignment(current, player)["description"], front.text)
            self.assertNotIn(game.participant(partners[3])["alias"], front.text)
            self.assertNotIn(game.assignment(unrelated, partners[4])["description"], front.text + back.text)
            self.assertFalse(any(phrase in front.text + back.text for phrase in self.c.phrases))
            self.assertIn(((t("buttons.next"), "task_history:1"),), front.rows)
            with self.assertRaises(Refused):
                ui.on_callback(f"task_history:{player}:0")

    def test_assignment_sends_a_quote_and_keeps_the_original_partner_class_in_history(self):
        description = "🧣 Шарф <синий> & белый\nНа рюкзаке надпись </blockquote>"
        quote = ("Класс: 10Б\nОписание:\n<blockquote>🧣 Шарф &lt;синий&gt; &amp; белый\n"
                 "На рюкзаке надпись &lt;/blockquote&gt;</blockquote>")
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            game.start_game(ADMIN)
            player = self.register(game, 1)
            partner = self.register(game, 2, description, class_label="10Б")
            pair = game.assign(player, partner)

        notification = self.app.next_delivery(START)
        self.assertEqual(notification[0]["recipient"], 1)
        self.assertIn(quote, notification[1].text)
        with patch.object(self.app, "next_delivery", side_effect=[notification, None]):
            self.app.deliver()
        self.assertEqual(self.telegram.send_message.call_args.kwargs["parse_mode"], "HTML")

        update = self.callback(1, 200, "task")
        self.app.reply(update, *self.app.process(update, START))
        edited = self.telegram.edit_message_text.call_args
        self.assertIn(quote, edited.args[0])
        self.assertEqual(edited.kwargs["parse_mode"], "HTML")

        with transaction(self.db) as db:
            game = Game(db, self.c, START + 1)
            game.break_pair(ADMIN, pair, "Проверка", False)
            game.update_profile_field(2, "class", "11А")
            game.update_profile_field(2, "description", "Другое описание")

        update = self.callback(1, 201, "task_history:0")
        self.app.reply(update, *self.app.process(update, START + 1))
        edited = self.telegram.edit_message_text.call_args
        self.assertIn(quote, edited.args[0])
        self.assertNotIn("11А", edited.args[0])
        self.assertNotIn("Другое описание", edited.args[0])
        self.assertEqual(edited.kwargs["parse_mode"], "HTML")

    def test_only_admin_buttons_open_and_finish_season(self):
        later = START + 365 * 24 * 3600
        _, view = self.app.process(self.callback(ADMIN, 1, "admin"), later)
        self.assertIn(((t("buttons.start_game"), "start_game:1"),), view.rows)
        _, result = self.app.process(self.callback(11, 2, "start_game:1"), later)
        self.assertEqual(result, t("errors.admin_required"))
        with transaction(self.db) as db:
            game = Game(db, self.c, later)
            self.assertFalse(game.advance())
            self.assertEqual(game.season()["state"], "preparation")
        _, view = self.app.process(self.callback(ADMIN, 3, "start_game:1"), later)
        self.assertIn(((t("buttons.finish_season"), "finish_season:1"),), view.rows)
        _, result = self.app.process(self.callback(11, 4, "finish_season:1"), later)
        self.assertEqual(result, t("errors.admin_required"))
        _, view = self.app.process(self.callback(ADMIN, 5, "finish_season:1"), later)
        self.assertIn(t("status.ended"), view.text)
        _, result = self.app.process(self.callback(ADMIN, 6, "finish_season:1"), later)
        self.assertEqual(result, t("errors.finish_unavailable"))
        _, result = self.app.process(self.callback(ADMIN, 7, "start_game:1"), later)
        self.assertEqual(result, t("errors.season_already_started"))

    def test_admin_can_open_panel_from_profile_draft(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            game.user(ADMIN)
            game.user(1)
            admin = Interface(game, ADMIN, 1)
            player = Interface(game, 1, 2)
            shortcut = ((t("buttons.admin"), "admin"),)
            self.assertIn(shortcut, admin.on_text("/start").rows)
            self.assertNotIn(shortcut, player.on_text("/start").rows)
            draft = admin.get_dialog()
            panel = admin.on_callback("admin")
            self.assertIn(((t("buttons.start_game"), "start_game:1"),), panel.rows)
            self.assertEqual(admin.get_dialog(), draft)
            with self.assertRaises(Refused):
                player.on_text("/admin")

    def test_new_season_archives_results_and_keeps_profiles(self):
        with transaction(self.db) as db:
            game = Game(db, self.c)
            a, b, exited, removed = self.roster(game, 4)
            pair = game.assign(a, b)
            game.skip(2, pair)
            game.participation(3, "exit", None)
            game.disqualify(ADMIN, removed, "Нарушение правил", None)
            game.finish(ADMIN)
            profile = dict(game.participant(a))
            self.assertEqual(game.stats(exited)["balance"], 0)
        _, refused = self.app.process(self.callback(1, 21, "new_season:1"), START)
        self.assertEqual(refused, t("errors.admin_required"))
        _, panel = self.app.process(self.callback(ADMIN, 22, "new_season:1"), START)
        self.assertIn("season-1-", panel.text)
        archives = list((self.db.parent / "archives").glob("*.json"))
        self.assertEqual(len(archives), 1)
        raw = archives[0].read_text()
        archived = json.loads(raw)
        self.assertFalse(any(phrase in raw for phrase in self.c.phrases))
        self.assertEqual(archives[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(archived["participants"]), 4)
        self.assertEqual(archived["ranking"][0]["balance"], 5)
        self.assertEqual(archived["participants"][0]["pair_history"][0]["id"], pair)
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            game.initialize()
            self.assertEqual(game.season()["sequence"], 2)
            self.assertEqual(game.season()["state"], "running")
            self.assertEqual(game.season()["next_pairing"], START + self.c.match_interval_minutes * 60)
            new_profile = game.person(1)
            for key in ("name", "class", "alias", "description"):
                self.assertEqual(new_profile[key], profile[key])
            self.assertEqual(game.stats(new_profile["id"])["balance"], 0)
            self.assertEqual(game.assignment_history(new_profile["id"], 3, 0), [])
            self.assertIsNone(game.active(new_profile["id"]))
            self.assertIsNone(game.person(3))
            self.assertIsNone(game.person(4))
        _, stale = self.app.process(self.callback(ADMIN, 23, "finish_season:1"), START)
        self.assertEqual(stale, t("errors.button_stale"))
        _, old_rank = self.app.process(self.callback(1, 24, "season_rank:1:0"), START)
        self.assertIn(t("ranking.own_place", place=1, balance=5), old_rank.text)
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            game.run("UPDATE outbox SET status='sent' WHERE kind NOT IN ('started','final')")
        row, view = self.app.next_delivery(START)
        self.assertEqual(row["kind"], "final")
        self.assertIn(((t("ranking.final"), "season_rank:1:0"),), view.rows)

    def test_archive_failure_does_not_create_new_season(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            self.roster(game, 1)
            game.finish(ADMIN)
        (self.db.parent / "archives").write_text("Не каталог")
        _, result = self.app.process(self.callback(ADMIN, 31, "new_season:1"), START)
        self.assertEqual(result, t("errors.season_archive_failed"))
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            self.assertEqual(game.season()["state"], "ended")
            self.assertEqual(game.one("SELECT COUNT(*) FROM seasons")[0], 1)

    def test_admin_list_includes_accounts_with_and_without_profiles(self):
        config = replace(self.c, admins=frozenset({ADMIN, ADMIN + 1}))
        with transaction(self.db) as db:
            game = Game(db, config, START)
            profile = self.register(game, ADMIN)
            ui = Interface(game, ADMIN, 1)
            panel = ui.on_callback("people:0")
            buttons = {callback: label for row in panel.rows for label, callback in row}
            self.assertIn("Администратор", buttons[f"person:{profile}"])
            self.assertEqual(buttons[f"admin_account:{ADMIN + 1}"], t("admin.unregistered_admin", id=ADMIN + 1))
            self.assertIsNone(game.person(ADMIN + 1))

    def test_moderation_shows_only_hints_and_sends_the_next_card(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            self.register(game, ADMIN, moderated=False)
            first = self.register(game, 1, moderated=False)
            second = self.register(game, 2, moderated=False)
            first_hint = game.participant(first)["description"]
            second_hint = game.participant(second)["description"]

        _, denied = self.app.process(self.callback(1, 200, "moderation"), START)
        self.assertEqual(denied, t("errors.admin_required"))
        _, panel = self.app.process(self.callback(ADMIN, 201, "admin"), START)
        self.assertIn(((t("buttons.moderation"), "moderation"),), panel.rows)
        _, card = self.app.process(self.callback(ADMIN, 202, "moderation"), START)
        self.assertEqual(card.text, first_hint)
        old_approval = card.rows[0][0][1]
        update = self.callback(ADMIN, 203, old_approval)
        uid, next_card = self.app.process(update, START)
        self.assertEqual(next_card.text, second_hint)
        self.app.reply(update, uid, next_card)
        self.telegram.send_message.assert_called_once()
        self.assertEqual(self.telegram.send_message.call_args.args, (ADMIN, second_hint))
        self.telegram.edit_message_reply_markup.assert_called_once_with(ADMIN, 1)

        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            admin = Interface(game, ADMIN, 204)
            self.assertEqual(game.participant(first)["admission"], "approved")
            self.assertEqual(game.participant(first)["moderation_approved"], 1)
            game.update_profile_field(1, "name", "Другое имя")
            self.assertEqual(admin.on_callback("moderation").text, second_hint)
            game.update_profile_field(1, "description", "Новая версия подсказки игрока")
            game.update_profile_field(1, "description", first_hint)
            current = admin.on_callback(old_approval)
            self.assertEqual(current.text, first_hint)
            self.assertNotEqual(current.rows[0][0][1], old_approval)
            next_card = admin.on_callback(current.rows[0][0][1])
            done = admin.on_callback(next_card.rows[2][0][1])
            self.assertEqual(done.text, t("moderation.empty"))
            self.assertEqual(game.participant(second)["status"], "dq")
            self.assertEqual(game.season()["state"], "preparation")

    def test_pairing_requires_approval_of_the_current_hint(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            game.start_game(ADMIN)
            a = self.register(game, 1)
            b = self.register(game, 2, moderated=False)
            c = self.register(game, 3, moderated=False)
            game.user(ADMIN)
            admin = Interface(game, ADMIN, 1)
            self.assertIn(t("status.waiting_for_moderation"), Interface(game, 2, 1).task().text)
            for mode in ("pair_first", "queued_pair_first"):
                choice = admin.on_callback(f"{mode}:0")
                self.assertFalse(any(callback.endswith(f":{b}") for row in choice.rows for _, callback in row))
            self.assertEqual(game.match(), [])
            with self.assertRaises(Refused):
                game.assign(a, b, ADMIN)
            with self.assertRaises(Refused):
                game.queue_pair(ADMIN, a, b)

            admin.on_callback(f"moderate:{b}:1:ok")
            pair, = game.match()
            admin.on_callback(f"moderate:{c}:1:ok")
            self.assertIsNone(game.queue_pair(ADMIN, a, c))
            game.update_profile_field(3, "description", "Новая подсказка для повторной проверки")
            game.skip_and_rematch(1, pair)
            self.assertIsNone(game.active(a))
            self.assertIsNone(game.active(c))
            self.assertEqual(game.activate_queued_pairs(), [])
            approval = f"moderate:{c}:{game.participant(c)['moderation_version']}:ok"

        self.app.process(self.callback(ADMIN, 2, approval), START)
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            self.assertEqual(game.active(a)["id"], game.active(c)["id"])

    def test_moderation_and_correction_notices_share_decisions(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            paired, partner, waiting = self.roster(game, 3)
            pair = game.assign(paired, partner)
            game.run("UPDATE participants SET moderation_approved=0 WHERE season=?", game.id)
            game.user(ADMIN)
            admin = Interface(game, ADMIN, 301)
            card = admin.on_callback("moderation")
            admin.on_callback(card.rows[1][0][1])
            preview = admin.on_text("Уточни подсказку")
            next_card = admin.on_callback(preview.rows[0][0][1])
            self.assertTrue(next_card.send_new)
            self.assertEqual(next_card.text, game.participant(partner)["description"])
            self.assertEqual(game.active(paired)["id"], pair)
            waiting_card = admin.on_callback(next_card.rows[0][0][1])
            admin.event = 302
            admin.on_callback(waiting_card.rows[1][0][1])
            preview = admin.on_text("Уточни подсказку")
            admin.on_callback(preview.rows[0][0][1])
            self.assertFalse(game.eligible(game.participant(waiting)))
            self.assertFalse(game.eligible(game.participant(waiting), manual=True))

            game.update_profile_field(1, "description", "Уточнённая подсказка первого игрока")
            game.update_profile_field(3, "description", "Уточнённая подсказка третьего игрока")
            self.assertFalse(game.eligible(game.participant(waiting)))
            request_id = game.one("SELECT id FROM readmission_requests WHERE telegram_id=1 AND status='pending'")[0]
            notice = admin.readmission_review(request_id)
            admin.event = 303
            admin.on_callback(notice.rows[2][0][1])
            preview = admin.on_text("Нужна ещё одна примета")
            admin.on_callback(preview.rows[0][0][1])
            card = admin.on_callback("moderation")
            self.assertEqual(card.text, game.participant(waiting)["description"])
            admin.on_callback(card.rows[0][0][1])
            self.assertTrue(game.eligible(game.participant(waiting)))
            self.assertEqual(game.one("SELECT status FROM readmission_requests WHERE telegram_id=3")[0], "approved")

            game.update_profile_field(1, "description", "Подсказка с дополнительной приметой")
            card = admin.on_callback("moderation")
            request_id = game.one("SELECT id FROM readmission_requests WHERE telegram_id=1 AND status='pending'")[0]
            notice = admin.readmission_review(request_id)
            admin.on_callback(notice.rows[0][0][1])
            self.assertEqual(game.active(paired)["id"], pair)
            self.assertIsNone(game.active(paired)["paused_at"])
            done = admin.on_callback(card.rows[0][0][1])
            self.assertEqual(done.text, t("moderation.empty"))

    def test_correction_pauses_pair_until_admin_approval(self):
        with transaction(self.db) as db:
            game = Game(db, self.c)
            a, b = self.roster(game, 2)
            pair = game.assign(a, b)
            game.user(ADMIN)
            ui = Interface(game, ADMIN, 55)
            player = Interface(game, 1, 56)
            self.assertIn(((t("buttons.edit_profile"), "form"),), player.profile().rows)
            ui.on_callback(f"changes:{a}")
            confirmation = ui.on_text("Добавь ещё одну примету")
            ui.on_callback(confirmation.rows[0][0][1])
            self.assertIsNone(game.pair(pair)["closed"])
            self.assertEqual(game.active(a)["id"], pair)
            self.assertEqual(game.active(b)["id"], pair)
            self.assertFalse(game.one("SELECT 1 FROM outbox WHERE kind='pair_closed'"))
            self.assertEqual([game.stats(pid)["balance"] for pid in (a, b)], [0, 0])
            self.assertEqual(game.participant(a)["admission"], "changes")
            notice = game.one("SELECT payload FROM outbox WHERE kind='changes' AND recipient=1")
            self.assertEqual(json.loads(notice[0])["reason"], "Добавь ещё одну примету")
            correct = game.assignment(pair, a)["correct"]
            original_deadline = game.pair(pair)["deadline"]
            with self.assertRaises(Refused):
                game.answer(1, pair, correct)
            with self.assertRaises(Refused):
                game.skip(2, pair)
            old_description = game.assignment(pair, b)["description"]
            options = player.on_callback("form")
            callback = next(action for row in options.rows for _, action in row if action.endswith(":description"))
            view = player.on_callback(callback)
            for _ in range(3):
                view = player.on_callback(view.rows[0][0][1])
            preview = player.on_text(game.participant(a)["description"])
            with self.assertRaises(Refused):
                player.on_callback(preview.rows[0][0][1])
            view = player.on_callback("form")
            callback = next(action for row in view.rows for _, action in row if action.endswith(":description"))
            view = player.on_callback(callback)
            for _ in range(3):
                view = player.on_callback(view.rows[0][0][1])
            preview = player.on_text("Ношу чёрную шапку и зелёный шарф")
            player.on_callback(preview.rows[0][0][1])
            self.assertEqual(game.participant(a)["admission"], "pending")
            request_id = game.one("SELECT id FROM readmission_requests WHERE kind='correction'")[0]
            self.assertTrue(game.one("SELECT 1 FROM outbox WHERE kind='readmission' AND recipient=? AND object_id=?",
                                     ADMIN, request_id))
            game.now += PAIR_SECONDS + 1
            game.advance()
            self.assertIsNone(game.pair(pair)["closed"])
            with self.assertRaises(Refused):
                game.answer(1, pair, correct)
            ui.on_callback(f"readmission_decide:{request_id}:1")
            self.assertEqual(game.participant(a)["admission"], "approved")
            self.assertEqual(game.pair(pair)["deadline"], original_deadline + PAIR_SECONDS + 1)
            self.assertEqual(game.answer(1, pair, correct), "waiting")
            self.assertEqual(game.active(a)["id"], pair)
            self.assertEqual(game.assignment(pair, b)["description"], old_description)
            game.skip(2, pair)
            self.assertTrue(game.eligible(game.participant(a)))
            game.disqualify(ADMIN, a, "Нарушение правил", None)
            self.assertNotIn(f"person:{a}", [cb for row in ui.people(0).rows for _, cb in row])

    def test_admin_can_review_own_correction_and_recover_missing_notice(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            pid = self.register(game, ADMIN)
            game.request_changes(ADMIN, pid, "Измени имя", form_revision(game.participant(pid)), 400)
            game.update_profile_field(ADMIN, "name", "Исправленное имя")
            request_id = game.one("SELECT id FROM readmission_requests WHERE kind='correction'")[0]
            key = f"readmission:{request_id}:{ADMIN}"
            self.assertTrue(game.one("SELECT 1 FROM outbox WHERE event_key=?", key))
            game.run("DELETE FROM outbox WHERE event_key=?", key)
            game.initialize()
            game.sync_review_notices(ADMIN)
            game.run("UPDATE outbox SET status='sent' WHERE event_key<>?", key)
            self.assertEqual(game.one("SELECT COUNT(*) FROM outbox WHERE event_key=?", key)[0], 1)

        row, notice = self.app.next_delivery(START)
        approve = (t("buttons.confirm"), f"readmission_decide:{request_id}:1")
        self.assertEqual(row["recipient"], ADMIN)
        self.assertIn((approve,), notice.rows)
        _, card = self.app.process(self.callback(ADMIN, 401, f"person:{pid}"), START)
        self.assertIn((approve,), card.rows)
        self.assertIn(((t("buttons.correction_disqualify"), f"readmission_decide:{request_id}:dq"),), card.rows)
        self.assertIn(((t("buttons.request_changes"), f"readmission_decide:{request_id}:changes"),), card.rows)
        self.app.process(self.callback(ADMIN, 402, approve[1]), START)
        with transaction(self.db) as db:
            self.assertEqual(Game(db, self.c).participant(pid)["admission"], "approved")

    def test_admin_can_request_more_corrections_or_disqualify(self):
        with transaction(self.db) as db:
            game = Game(db, self.c)
            a, b = self.roster(game, 2)
            pair = game.assign(a, b)
            game.user(ADMIN)
            game.request_changes(ADMIN, a, "Допиши примету", form_revision(game.participant(a)), 201)
            game.update_profile_field(1, "name", "Новое имя")
            first = game.one("SELECT id FROM readmission_requests WHERE status='pending'")[0]
            ui = Interface(game, ADMIN, 202)
            ui.on_callback(f"readmission_decide:{first}:changes")
            preview = ui.on_text("Нужно другое описание")
            ui.on_callback(preview.rows[0][0][1])
            self.assertEqual(game.participant(a)["admission"], "changes")
            self.assertEqual(game.readmission(first)["status"], "denied")
            self.assertIsNone(game.pair(pair)["closed"])
            game.update_profile_field(1, "description", "Другое подробное описание примет")
            second = game.one("SELECT id FROM readmission_requests WHERE status='pending'")[0]
            with self.assertRaises(Refused):
                ui.on_callback(f"readmission_decide:{first}:1")
            ui.on_callback(f"readmission_decide:{second}:dq")
            preview = ui.on_text("Тестовая дисквалификация")
            ui.on_callback(preview.rows[0][0][1])
            self.assertEqual(game.participant(a)["status"], "dq")
            self.assertEqual(game.pair(pair)["outcome"], "dq")

    def test_player_can_return_early_after_marking_absent(self):
        with transaction(self.db) as db:
            game = Game(db, self.c)
            a, b = self.roster(game, 2)
            player = Interface(game, 1, 1)
            pair = game.assign(a, b)
            confirmation = player.on_callback("absence")
            view = player.on_callback(confirmation.rows[0][0][1])
            self.assertIn(((t("buttons.return_from_absence"), "return_from_absence"),), view.rows)
            midnight = game.participant(a)["absent_until"]
            player.on_callback("return_from_absence")
            self.assertLess(game.now, midnight)
            self.assertIsNone(game.participant(a)["absent_until"])
            self.assertTrue(game.eligible(game.participant(a)))
            self.assertIsNone(game.active(a))
            self.assertEqual(game.pair(pair)["outcome"], "absence")
            self.assertFalse(game.compatible(a, b))
            with self.assertRaises(Refused):
                player.on_callback("return_from_absence")

    def test_removed_players_need_admin_decision_to_return(self):
        with transaction(self.db) as db:
            game = Game(db, self.c)
            a, b = self.roster(game, 2)
            game.user(ADMIN)
            pair = game.assign(a, b)
            game.skip(2, pair)
            game.disqualify(ADMIN, a, "Тест", None)
            game.disqualify(ADMIN, b, "Тест", None)
            self.assertEqual([row["recipient"] for row in game.all("SELECT recipient FROM outbox WHERE kind='removed'")],
                             [1, 2])
            self.assertIn(t("profile.ask_alias"), Interface(game, 1, 1).on_text("/start").text)
            for uid in (1, 2):
                pending = game.save_form(uid, {"alias": f"Снова {uid}", "class": "9А",
                                               "description": f"Новое описание игрока номер {uid}"})
                self.assertFalse(pending)
                self.assertEqual(game.person(uid)["status"], "dq")
                self.assertFalse(game.eligible(game.person(uid)))
                self.assertEqual(Interface(game, uid, 2).on_text("/start").text, t("readmission.pending"))
            requests = game.all("SELECT id FROM readmission_requests ORDER BY id")
            allow, deny = [row["id"] for row in requests]
            notices = game.all("SELECT recipient,object_id FROM outbox WHERE kind='readmission' ORDER BY id")
            self.assertEqual([tuple(row) for row in notices], [(ADMIN, allow), (ADMIN, deny)])
            game.run("UPDATE outbox SET status='sent' WHERE kind NOT IN ('readmission','removed')")
            now = game.now

        removal, view = self.app.next_delivery(now)
        self.assertEqual(removal["kind"], "removed")
        self.assertEqual(view.text, t("readmission.removed"))
        with transaction(self.db) as db:
            game = Game(db, self.c, now)
            game.run("UPDATE outbox SET status='sent' WHERE kind='removed'")
        notice, view = self.app.next_delivery(now)
        self.assertEqual(notice["recipient"], ADMIN)
        self.assertIn(((t("buttons.allow_readmission"), f"readmission_decide:{allow}:1"),), view.rows)
        self.assertIn("Снова 1", view.text)
        _, refused = self.app.process(self.callback(1, 104, f"readmission_decide:{allow}:1"), now)
        self.assertEqual(refused, t("errors.admin_required"))
        self.app.process(self.callback(ADMIN, 105, f"readmission_decide:{allow}:1"), now)
        self.app.process(self.callback(ADMIN, 106, f"readmission_decide:{deny}:0"), now)
        _, stale = self.app.process(self.callback(ADMIN, 107, f"readmission_decide:{deny}:1"), now)
        self.assertEqual(stale, t("errors.readmission_unavailable"))
        with transaction(self.db) as db:
            game = Game(db, self.c, now)
            self.assertEqual(game.person(1)["id"], a)
            self.assertFalse(game.eligible(game.person(1)))
            game.approve_moderation(ADMIN, a, game.person(1)["moderation_version"])
            self.assertTrue(game.eligible(game.person(1)))
            self.assertEqual(game.stats(a)["balance"], 5)
            self.assertEqual(game.person(2)["status"], "dq")
            self.assertEqual(Interface(game, 2, 108).on_text("/start").text, t("readmission.denied"))
            self.assertEqual([json.loads(r["payload"])["approved"] for r in game.all(
                "SELECT payload FROM outbox WHERE kind='readmission_result' ORDER BY id")], [True, False])

    def test_admin_can_get_and_decide_own_readmission_notice(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            pid = self.register(game, ADMIN)
            game.disqualify(ADMIN, pid, "Тест", None)
            self.assertFalse(game.save_form(ADMIN, {"alias": "Новый профиль", "class": "9А",
                                                    "description": "Уникальное описание возвращения"}))
            request_id = game.one("SELECT id FROM readmission_requests WHERE kind='readmission'")[0]
            key = f"readmission:{request_id}:{ADMIN}"
            self.assertTrue(game.one("SELECT 1 FROM outbox WHERE event_key=?", key))
            game.run("DELETE FROM outbox WHERE event_key=?", key)
            game.initialize()
            game.sync_review_notices(ADMIN)
            self.assertEqual(game.one("SELECT COUNT(*) FROM outbox WHERE event_key=?", key)[0], 1)
            game.run("UPDATE outbox SET status='sent' WHERE event_key<>?", key)
            admin = Interface(game, ADMIN, 1)
            link = f"readmission_review:{request_id}"
            self.assertIn(((t("buttons.readmission_application"), link),), admin.participant(pid).rows)
            self.assertIn(((t("buttons.deny_readmission"), f"readmission_decide:{request_id}:0"),),
                          admin.on_callback(link).rows)

        row, view = self.app.next_delivery(START)
        approve = (t("buttons.allow_readmission"), f"readmission_decide:{request_id}:1")
        self.assertEqual(row["recipient"], ADMIN)
        self.assertIn((approve,), view.rows)
        self.app.process(self.callback(ADMIN, 501, approve[1]), START)
        with transaction(self.db) as db:
            self.assertEqual(Game(db, self.c).readmission(request_id)["status"], "approved")

    def test_exact_telegram_username_lookup_is_admin_only(self):
        def message(uid, event, body, username=None):
            user = {"id": uid, "is_bot": False, "first_name": "Участник"}
            if username:
                user["username"] = username
            return types.Update.de_json({"update_id": event, "message": {
                "message_id": event, "date": 1, "from": user,
                "chat": {"type": "private", "id": uid}, "text": body,
            }})

        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            self.register(game, 1)
        _, public = self.app.process(message(1, 601, "/start", "Real_Handle"), START)
        self.assertNotIn("Real_Handle", public.text)
        self.app.process(message(2, 602, "/start", "No_Profile"), START)
        self.app.process(self.callback(ADMIN, 603, "search"), START)
        _, found = self.app.process(message(ADMIN, 604, "@rEaL_hAnDlE"), START)
        self.assertIn(t("admin.telegram_username", username="Real_Handle"), found.text)
        _, no_profile = self.app.process(message(ADMIN, 605, "@No_Profile"), START)
        self.assertEqual(no_profile.text, t("admin.username_no_profile", username="@No_Profile"))
        _, partial = self.app.process(message(ADMIN, 606, "@Real"), START)
        self.assertEqual(partial.text, t("admin.username_unknown", username="@Real"))
        _, denied = self.app.process(self.callback(1, 607, "search"), START)
        self.assertEqual(denied, t("errors.admin_required"))
        self.app.process(message(1, 608, "/start"), START)
        _, removed = self.app.process(message(ADMIN, 609, "@Real_Handle"), START)
        self.assertEqual(removed.text, t("admin.username_unknown", username="@Real_Handle"))

    def test_username_backfill_for_existing_player(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            pid = self.register(game, 1)
        self.telegram.get_chat.return_value.username = "Existing_Player"
        self.app.refresh_usernames()
        self.telegram.get_chat.assert_called_once_with(1)
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            admin = Interface(game, ADMIN, 1)
            self.assertEqual(admin.search_username("@existing_player"), admin.participant(pid))

    def test_previous_season_removal_also_requires_readmission(self):
        with transaction(self.db) as db:
            game = Game(db, self.c)
            (person,) = self.roster(game, 1)
            game.disqualify(ADMIN, person, "Тест", None)
            game.finish(ADMIN)
            game.new_season(ADMIN)
            self.assertTrue(game.needs_readmission(1))
            self.assertIsNone(game.person(1))
            self.assertFalse(game.save_form(1, {"alias": "Новая анкета", "class": "9А",
                                                "description": "Уникальное описание новой анкеты"}))
            self.assertIsNone(game.person(1))

    def test_start_notification_and_timed_batches(self):
        config = replace(self.c, match_interval_minutes=30)
        with transaction(self.db) as db:
            game = Game(db, config, START)
            a, b = self.register(game, 1), self.register(game, 2)
            game.user(70)
            game.user(71)
            game.run("UPDATE users SET deliverable=0 WHERE telegram_id=71")
            self.assertFalse(game.scheduled_pairing())
            self.assertIsNone(game.active(a))
            game.start_game(ADMIN)
            notices = game.all("SELECT kind,recipient FROM outbox ORDER BY id")
            self.assertEqual([tuple(row) for row in notices[:3]], [("started", 1), ("started", 2), ("started", 70)])
            self.assertEqual(game.active(a)["id"], game.active(b)["id"])
            c, d = self.register(game, 3), self.register(game, 4)
            e, f = self.register(game, 5), self.register(game, 6)
            game.assign(e, f, ADMIN)
        with transaction(self.db) as db:
            early = Game(db, config, START + 1799)
            self.assertFalse(early.scheduled_pairing())
            self.assertIsNone(early.active(c))
            due = Game(db, config, START + 1800)
            batch = due.scheduled_pairing()
            self.assertEqual(len(batch), 1)
            self.assertEqual(due.active(c)["id"], due.active(d)["id"])
            self.assertFalse(due.scheduled_pairing())
            self.assertEqual(due.season()["next_pairing"], START + 3600)
            due.finish(ADMIN)
            late = self.register(due, 7)
            self.assertEqual(due.participant(late)["admission"], "approved")
            self.assertFalse(due.scheduled_pairing())

    def test_migration_preserves_accepted_players(self):
        old_db = self.db.with_name("old.sqlite3")
        schema = Path(__file__).resolve().parents[1] / "migrations" / "001_initial.sql"
        with sqlite3.connect(old_db) as db:
            db.executescript(schema.read_text(encoding="utf-8"))
            db.execute("PRAGMA user_version=1")
            db.execute("INSERT INTO seasons VALUES(?,?,?,?,?,?,?)",
                       (self.c.id, START - 100, START, START + 500, self.c.zone.key, "1", "registration"))
            for uid, admission in ((1, "approved"), (2, "pending")):
                db.execute("INSERT INTO users(telegram_id,created_at) VALUES(?,?)", (uid, START - 99))
                db.execute("""INSERT INTO participants(season,telegram_id,name,class,alias,description,description_key,admission)
                              VALUES(?,?,?,?,?,?,?,?)""",
                           (self.c.id, uid, "", "9А", str(uid), f"Описание {uid}", f"описание {uid}", admission))
        migrate(old_db)
        with transaction(old_db) as db:
            game = Game(db, self.c, START + 501)
            game.initialize()
            game.advance()
            self.assertEqual(game.season()["state"], "preparation")
            self.assertEqual(game.person(1)["status"], "inactive")
            self.assertEqual(game.person(2)["admission"], "approved")
            self.assertEqual(game.moderation_next(ADMIN)["description"], "Описание 1")
            game.start_game(ADMIN)
            self.assertIsNone(game.active(game.person(1)["id"]))
            for uid in (1, 2):
                person = game.person(uid)
                game.approve_moderation(ADMIN, person["id"], person["moderation_version"])
            game.match()
            self.assertIsNotNone(game.active(game.person(1)["id"]))
            self.assertEqual(game.one("SELECT COUNT(*) FROM roster")[0], 2)
            self.assertNotIn("end", game.season().keys())
            self.assertFalse(game.all("PRAGMA foreign_key_check"))

    def test_admin_dialogs_audit_delivery_and_backup(self):
        with transaction(self.db) as db:
            g = Game(db, self.c)
            a, b, c = self.roster(g, 3)
            pair = g.assign(a, b, ADMIN)
            g.user(ADMIN)
            ui = Interface(g, ADMIN, 11)
            ui.on_callback(f"break:{pair}")
            confirmation = ui.on_text("Нужна модерация")
            ui.on_callback(confirmation.rows[1][0][1])
            self.assertFalse(g.compatible(a, b))
            self.assertEqual(g.match(), [])
            second_pair = g.assign(a, c, ADMIN)
            ui.on_callback(f"dm:{b}")
            confirmation = ui.on_text("Сообщение для участника")
            ui.on_callback(confirmation.rows[0][0][1])
            ui.on_callback(f"dq:{c}")
            confirmation = ui.on_text("Подтверждённое нарушение")
            ui.on_callback(confirmation.rows[0][0][1])
            self.assertEqual(g.pair(second_pair)["outcome"], "dq")
            self.assertEqual(g.participant(c)["status"], "dq")
            dm = g.one("SELECT * FROM outbox WHERE kind='dm'")
        self.app.delivery_result(dm, self.api_error(429, 17), START + 1)
        with transaction(self.db) as db:
            g = Game(db, self.c)
            dm = g.one("SELECT * FROM outbox WHERE kind='dm'")
            self.assertEqual((dm["status"], dm["next_attempt"]), ("retry", START + 18))
        self.app.delivery_result(dm, None, START + 18)
        with transaction(self.db) as db:
            g = Game(db, self.c)
            self.assertEqual(g.one("SELECT status FROM outbox WHERE kind='dm'")[0], "sent")
            actions = [row[0] for row in g.all("SELECT action FROM audit ORDER BY id")]
            self.assertEqual(actions, ["start_game", "manual_pair", "break", "manual_pair", "message",
                                       "disqualify", "delivery", "delivery"])
        backup = self.db.with_name("backup.sqlite3")
        recovered = self.db.with_name("recovered.sqlite3")
        copy_database(self.db, backup)
        copy_database(backup, recovered)
        with transaction(recovered) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0], 4)

    def test_broadcast_before_launch_requires_admin_and_confirmation(self):
        def send_text(event, body):
            update = types.Update.de_json({"update_id": event, "message": {
                "from": {"id": ADMIN, "is_bot": False, "first_name": "Админ"},
                "chat": {"id": ADMIN, "type": "private"}, "message_id": event, "date": START, "text": body,
            }})
            return self.app.process(update, START)[1]

        def press(uid, event, data):
            return self.app.process(self.callback(uid, event, data), START)[1]

        with transaction(self.db) as db:
            g = Game(db, self.c, START)
            self.register(g, 1)
            profile = dict(g.person(1))
            g.user(2)
            g.user(3)
            g.run("UPDATE users SET deliverable=0 WHERE telegram_id=3")

        self.assertIn(((t("buttons.broadcast"), "broadcast"),), press(ADMIN, 1, "admin").rows)
        self.assertEqual(press(2, 2, "broadcast"), t("errors.admin_required"))
        press(ADMIN, 3, "broadcast")
        preview = send_text(4, "Когда начнём игру?\nРасскажем завтра 🎄")
        confirm, cancel = (row[0][1] for row in preview.rows)
        self.assertIsNone(self.app.next_delivery(START))
        press(ADMIN, 5, cancel)
        self.assertEqual(press(ADMIN, 6, confirm), t("errors.confirmation_stale"))

        press(ADMIN, 7, "broadcast")
        message = "Сегодня продолжаем собирать анкеты 🎄"
        preview = send_text(8, message)
        confirm = preview.rows[0][0][1]
        self.assertIn(message, preview.text)
        self.assertEqual(press(ADMIN, 9, confirm).text, t("admin.broadcast_enqueued", count=3))
        self.assertEqual(press(ADMIN, 10, confirm), t("errors.confirmation_stale"))
        self.assertEqual(self.app.process(self.callback(ADMIN, 9, confirm), START), (None, None))
        self.assertIn(t("buttons.broadcast"), press(ADMIN, 11, "delivery:0").text)

        app = Application(self.db, self.c, self.telegram)
        for uid in (1, 2, ADMIN):
            row, delivery = app.next_delivery(START)
            self.assertEqual((row["recipient"], row["kind"]), (uid, "broadcast"))
            self.assertEqual(delivery.text, t("notifications.admin_message", message=message))
            app.delivery_result(row, now=START)
        self.assertIsNone(app.next_delivery(START))
        with transaction(self.db) as db:
            g = Game(db, self.c, START)
            self.assertEqual(g.season()["state"], "preparation")
            self.assertEqual(dict(g.person(1)), profile)
            self.assertEqual(g.one("SELECT COUNT(*) FROM outbox WHERE kind='broadcast' AND status='sent'")[0], 3)

    def test_season_pause_holds_assignments_and_keeps_remaining_time(self):
        resume_at = START + PAIR_SECONDS + 100
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            game.user(9)
            a, b, c, _ = self.roster(game, 4)
            pair = game.assign(a, b)
            season = game.season()
            deadline = game.pair(pair)["deadline"]
            correct = game.assignment(pair, a)["correct"]
            pause = f"pause_game:{season['sequence']}"
            game.enqueue("dm", 1, a, {"text": "Объявление на выходные"}, "weekend-announcement", ADMIN)

        _, refused = self.app.process(self.callback(1, 200, pause), START)
        self.assertEqual(refused, t("errors.admin_required"))
        _, panel = self.app.process(self.callback(ADMIN, 201, pause), START)
        self.assertIn(t("admin.season_paused"), panel.text)
        resume = next(cb for row in panel.rows for _, cb in row if cb.startswith("resume_game:"))

        app = Application(self.db, self.c, self.telegram)
        row, announcement = app.next_delivery(resume_at)
        self.assertEqual(row["kind"], "dm")
        self.assertIn("Объявление на выходные", announcement.text)
        app.delivery_result(row, now=resume_at)
        self.assertIsNone(app.next_delivery(resume_at))
        _, task = app.process(self.callback(1, 202, "task"), resume_at)
        self.assertEqual(task.text, t("task.season_paused"))
        _, refused = app.process(self.callback(1, 203, f"ans:{pair}:{correct}"), resume_at)
        self.assertEqual(refused, t("task.season_paused"))

        with transaction(self.db) as db:
            game = Game(db, self.c, resume_at)
            self.assertFalse(game.advance())
            self.assertFalse(game.scheduled_pairing())
            with self.assertRaises(Refused):
                game.skip(1, pair)
            with self.assertRaises(Refused):
                game.assign(c, self.register(game, 5), ADMIN)
            self.assertEqual(game.active(a)["id"], pair)
            self.assertEqual(game.stats(a)["balance"], 0)
            self.assertIsNone(game.assignment(pair, a)["answered"])

        _, panel = app.process(self.callback(ADMIN, 204, resume), resume_at)
        self.assertIn(t("admin.season_running", minutes=self.c.match_interval_minutes), panel.text)
        with transaction(self.db) as db:
            game = Game(db, self.c, resume_at)
            self.assertEqual(game.id, season["id"])
            self.assertIsNone(game.season()["paused_at"])
            self.assertEqual(game.season()["next_pairing"], season["next_pairing"] + resume_at - START)
            self.assertEqual(game.pair(pair)["deadline"], deadline + resume_at - START)
        row, _ = app.next_delivery(resume_at)
        self.assertEqual(row["kind"], "started")
        app.delivery_result(row, now=resume_at)
        row, task = app.next_delivery(resume_at)
        self.assertEqual(row["kind"], "new")
        self.assertIn(f"choose:{pair}", task.markup().to_json())
        _, result = app.process(self.callback(1, 205, f"ans:{pair}:{correct}"), resume_at)
        self.assertIn(t("task.answer_received"), result.text)

    def test_season_pause_overlaps_with_profile_correction(self):
        with transaction(self.db) as db:
            game = Game(db, self.c, START)
            a, b, c, d = self.roster(game, 4)
            first = game.assign(a, b)
            second = game.assign(c, d)
            original = game.pair(first)["deadline"]
            game.now = START + 10
            game.request_changes(ADMIN, a, "Уточни подсказку", form_revision(game.participant(a)), 301)
            game.now = START + 20
            game.pause_game(ADMIN)
            game.now = START + 30
            game.request_changes(ADMIN, c, "Уточни подсказку", form_revision(game.participant(c)), 302)
            game.update_profile_field(1, "description", "Уточнённая подсказка первого игрока")
            request_id = game.one("SELECT id FROM readmission_requests WHERE telegram_id=1")[0]
            game.decide_readmission(ADMIN, request_id, True)
            self.assertEqual(game.pair(first)["paused_at"], START + 10)
            game.now = START + 50
            game.resume_game(ADMIN, START + 20)
            self.assertIsNone(game.pair(first)["paused_at"])
            self.assertEqual(game.pair(first)["deadline"], original + 40)
            self.assertEqual(game.pair(second)["paused_at"], START + 20)
            game.now = START + 70
            game.update_profile_field(3, "description", "Уточнённая подсказка третьего игрока")
            request_id = game.one("SELECT id FROM readmission_requests WHERE telegram_id=3")[0]
            game.decide_readmission(ADMIN, request_id, True)
            self.assertIsNone(game.pair(second)["paused_at"])
            self.assertEqual(game.pair(second)["deadline"], original + 50)

    def test_worker_actual_payload_and_telegram_error(self):
        with transaction(self.db) as db:
            g = Game(db, self.c)
            a, b = self.roster(g, 2)
            pair = g.assign(a, b)
            a_phrase = g.assignment(pair, a)["phrase"]
        _, preview = self.app.next_delivery(START + 1)
        self.assertIn(a_phrase, preview.text)
        self.assertIn(f"choose:{pair}", preview.markup().to_json())
        # Direct delivery uses the current clock. Bring the test DB schedule to that clock.
        self.app.next_delivery = Mock(side_effect=[self.app.next_delivery(START + 1), None])
        self.telegram.send_message.side_effect = self.api_error(403)
        self.app.deliver()
        with transaction(self.db) as db:
            g = Game(db, self.c)
            self.assertEqual(g.one("SELECT deliverable FROM users WHERE telegram_id=1")[0], 0)
            self.assertEqual(g.one("SELECT status FROM outbox WHERE recipient=1")[0], "undeliverable")
            self.assertEqual(g.one("SELECT COUNT(*) FROM ledger")[0], 0)

    def test_confirmed_answer_edits_telegram_message(self):
        with transaction(self.db) as db:
            g = Game(db, self.c)
            a, b = self.roster(g, 2)
            pair = g.assign(a, b)
            answer = g.assignment(pair, a)["correct"]
        update = self.callback(1, 100, f"ans:{pair}:{answer}")
        self.app.reply(update, *self.app.process(update, START + 1))
        self.telegram.answer_callback_query.assert_called_once()
        message = self.telegram.edit_message_text.call_args
        self.assertIn("Ожидаем", message.args[0])
        self.assertNotIn("ans:", message.kwargs["reply_markup"].to_json())

    def test_text_catalog_matches_template_calls(self):
        project = Path(__file__).resolve().parents[1]
        for filename in ("app.py", "game.py", "ui.py"):
            tree = ast.parse((project / filename).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "t":
                    with self.subTest(file=filename, line=node.lineno, key=node.args[0].value):
                        self.assertIsInstance(t(node.args[0].value, **{arg.arg: 1 for arg in node.keywords}), str)

    def test_bank_change_leaves_active_assignments_intact(self):
        new_bank = tuple(f"Новая фраза {number}" for number in range(20))
        with transaction(self.db) as db:
            game = Game(db, self.c)
            a, b, c, d = self.roster(game, 4)
            old_pair = game.assign(a, b)
            original = dict(game.assignment(old_pair, a))

            updated = Game(db, replace(self.c, phrases=new_bank), START + 1)
            updated.initialize()
            new_pair = updated.assign(c, d)

            self.assertEqual(dict(updated.assignment(old_pair, a)), original)
            self.assertEqual(updated.answer(1, old_pair, original["correct"]), "waiting")
            fresh = updated.assignment(new_pair, c)
            self.assertIn(fresh["phrase"], new_bank)
            self.assertTrue(all(phrase in new_bank for _, phrase in json.loads(fresh["options"])))


if __name__ == "__main__":
    unittest.main()
