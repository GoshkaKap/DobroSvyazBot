"""Диалоги, карточки и кнопки Telegram."""
import json
import re
import secrets
from html import escape
from typing import NamedTuple

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup
from telebot.util import extract_command

from config import normalize
from copy_text import t
from game import ADMISSION, OUTCOMES, SKIP_SECONDS, STATUSES, Game, Refused, form_revision, validate_form_field


QUICK_RULES = t("rules.quick")
FORM_PROMPTS = {
    "alias": t("profile.ask_alias"),
    "class": t("profile.ask_class"),
    "name": t("profile.ask_name"),
}
DESCRIPTION_PROMPTS = (
    t("profile.ask_description"),
    t("profile.ask_description_item"),
    t("profile.ask_description_place"),
    t("profile.ask_description_extra"),
)
REQUIRED_DESCRIPTION_ANSWERS = 2
EDIT_FIELDS = {
    "alias": (t("buttons.field_alias"), t("profile.edit_alias")),
    "description": (t("buttons.field_description"), None),
    "class": (t("buttons.field_class"), t("profile.edit_class")),
    "name": (t("buttons.field_name"), t("profile.edit_name")),
}


class View(NamedTuple):
    text: str
    rows: tuple = ()
    send_new: bool = False
    parse_mode: str | None = None

    def markup(self):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(title, callback_data=data) for title, data in row]
            for row in self.rows
        ])

    def message_options(self):
        options = {"reply_markup": self.markup()}
        if self.parse_mode:
            options["parse_mode"] = self.parse_mode
        return options


def button(title, data):
    return ((title, data),)


def pages(total, index, size, prefix):
    items = []
    if index:
        items.append((t("buttons.back"), f"{prefix}:{index - 1}"))
    if (index + 1) * size < total:
        items.append((t("buttons.next"), f"{prefix}:{index + 1}"))
    return [tuple(items)] if items else []


def left(seconds):
    minutes = (max(0, seconds) + 59) // 60
    return t("task.remaining_time", hours=minutes // 60, minutes=minutes % 60)


def clipped(text, maximum):
    return text if len(text) <= maximum else text[:maximum - 1] + "…"


def partner_description(assignment):
    class_name = assignment["partner_class"]
    class_line = t("task.partner_class", class_name=escape(class_name)) if class_name else ""
    quote = f'<blockquote>{escape(assignment["description"], quote=False)}</blockquote>'
    return class_line + t("task.partner_description", quote=quote)


class Interface:
    def __init__(self, game, telegram_id, event_id, *, bot_username=None):
        self.g = game
        self.uid = telegram_id
        self.event = event_id
        self.bot_username = bot_username

    def get_dialog(self):
        row = self.g.one("SELECT * FROM dialogs WHERE season=? AND user=?", self.g.id, self.uid)
        return (row["step"], json.loads(row["data"]), row["nonce"]) if row else (None, {}, None)

    def dialog(self, step, data):
        nonce = secrets.token_urlsafe(8)
        self.g.run("""INSERT INTO dialogs VALUES(?,?,?,?,?) ON CONFLICT(season,user) DO UPDATE SET
                      step=excluded.step,data=excluded.data,nonce=excluded.nonce""",
                   self.g.id, self.uid, step, json.dumps(data, ensure_ascii=False), nonce)
        return nonce

    def clear(self):
        self.g.run("DELETE FROM dialogs WHERE season=? AND user=?", self.g.id, self.uid)

    def main(self):
        rows = [button(t("buttons.task"), "task"), button(t("buttons.profile"), "profile"),
                button(t("buttons.task_history"), "task_history:0"), button(t("buttons.ranking"), "rank:0"),
                ((t("buttons.rules"), "rules"), (t("buttons.participation"), "participation"))]
        if self.g.person(self.uid):
            rows.append(button(t("buttons.invite_friend"), "referrals"))
        if self.uid in self.g.c.admins:
            rows.append(button(t("buttons.admin"), "admin"))
        return View(t("profile.game_title"), tuple(rows))

    def referrals(self):
        self.linked()
        if not self.bot_username:
            raise Refused(t("referrals.unavailable"))
        code = self.g.referral_code(self.uid)
        link = f"https://t.me/{self.bot_username}?start=ref_{code}"
        return View(t("referrals.screen", link=link, count=self.g.referral_count(self.uid)),
                    (button(t("buttons.menu"), "home"),))

    def status(self, person):
        if person["status"] == "absent":
            return t("status.absent_until", date=self.g.date(person['absent_until']))
        if person["status"] == "queued" and not person["moderation_approved"]:
            return t("status.waiting_for_moderation")
        if person["admission"] != "approved" and person["status"] == "inactive":
            return ADMISSION[person["admission"]]
        if person["status"] == "inactive" and self.g.season()["state"] == "preparation":
            return t("status.waiting_for_start")
        return STATUSES[person["status"]]

    def linked(self):
        person = self.g.person(self.uid)
        if person is None:
            raise Refused(t("profile.required"))
        return person

    def form_summary(self, form):
        return t("profile.fields", alias=form["alias"], description=form["description"],
                 class_name=form["class"], real_name=form["name"] or t("profile.name_missing"))

    def profile(self, note=""):
        if self.g.needs_readmission(self.uid):
            return self.readmission_profile()
        person = self.g.person(self.uid)
        rows = []
        try:
            self.g.check_form(self.uid)
        except Refused:
            pass
        else:
            rows.append(button(t("buttons.edit_profile") if person else t("buttons.fill_profile"), "form"))
        rows.append(button(t("buttons.menu"), "home"))
        if not person:
            text = t("profile.privacy")
            return View(text, tuple(rows))
        stats = self.g.stats(person["id"])
        text = (t("profile.card",
                  fields=self.form_summary(person), admission=ADMISSION[person['admission']],
                  participation=self.status(person), balance=stats['balance'], pairs=stats['assigned'],
                  meetings=stats['successes'],))
        return View(note + text, tuple(rows))

    def start(self):
        returning = self.g.needs_readmission(self.uid)
        if returning and self.g.readmission_status(self.uid) in {"pending", "denied"}:
            return self.readmission_profile()
        if self.g.person(self.uid) and not returning:
            self.clear()
            return self.main()._replace(text=QUICK_RULES)
        step, data, nonce = self.get_dialog()
        if step == "confirm" and data.get("action") == "save":
            form = self.form_preview(data)
        elif step == "form_description":
            form = self.description_prompt(step, data, nonce)
        elif step in {f"form_{field}" for field in FORM_PROMPTS}:
            form = self.form_prompt(step.removeprefix("form_"), nonce)
        else:
            form = self.form_start()
        return form._replace(text=t("rules.welcome", rules=QUICK_RULES, next_step=form.text))

    def form_start(self):
        self.g.check_form(self.uid, allow_readmission=True)
        return self.form_prompt("alias", self.dialog("form_alias", {}))

    def edit_menu(self):
        if self.g.needs_readmission(self.uid):
            if self.g.readmission_status(self.uid) in {"pending", "denied"}:
                return self.readmission_profile()
            return self.start()
        if not self.g.check_form(self.uid):
            return self.form_start()
        nonce = self.dialog("edit_choose", {})
        rows = [button(label, f"edit_field:{nonce}:{field}") for field, (label, _) in EDIT_FIELDS.items()]
        rows.append(button(t("buttons.cancel"), "profile"))
        return self.form_admin_button(View(t("profile.choose_field"), tuple(rows)))

    def edit_prompt(self, field, nonce):
        if field == "description":
            return self.description_prompt("edit_field", {}, nonce)
        rows = [button(t("buttons.back"), "form"), button(t("buttons.cancel"), "profile")]
        return self.form_admin_button(View(EDIT_FIELDS[field][1], tuple(rows)))

    def save_edit(self, field, value):
        self.g.update_profile_field(self.uid, field, value)
        self.clear()
        if self.g.person(self.uid)["admission"] == "pending":
            return self.profile(t("correction.pending") + "\n\n")
        return self.profile(t("profile.field_saved"))

    def form_admin_button(self, view):
        if self.uid in self.g.c.admins:
            return view._replace(rows=view.rows + (button(t("buttons.admin"), "admin"),))
        return view

    def form_prompt(self, field, nonce):
        text = FORM_PROMPTS[field]
        rows = [button(t("buttons.cancel"), "home")]
        if field == "name":
            text += t("profile.name_privacy")
        return self.form_admin_button(View(text, tuple(rows)))

    @staticmethod
    def description_answers(data):
        answers = list(data.get("description_answers", ()))
        for index, answer in enumerate(answers[:REQUIRED_DESCRIPTION_ANSWERS]):
            if not answer.strip():
                return answers[:index]
        return answers

    def description_prompt(self, step, data, nonce, note=""):
        index = len(self.description_answers(data))
        text = f"{index + 1}/{len(DESCRIPTION_PROMPTS)}. {DESCRIPTION_PROMPTS[index]}"
        if index == 0:
            text = t("profile.description_intro") + "\n\n" + text
        rows = []
        if index >= REQUIRED_DESCRIPTION_ANSWERS:
            rows.append(button(t("buttons.skip_description"), f"skip_description:{nonce}"))
        if step == "edit_field":
            rows.append(button(t("buttons.back"), "form"))
        rows.append(button(t("buttons.cancel"), "profile" if step == "edit_field" else "home"))
        return self.form_admin_button(View(note + text, tuple(rows)))

    def input_description(self, step, text, data):
        editing = step == "edit_field"
        self.g.check_form(self.uid, allow_readmission=not editing)
        answers = self.description_answers(data)
        if len(answers) < REQUIRED_DESCRIPTION_ANSWERS and not text.strip():
            raise Refused(t("profile.description_required"))
        answers.append(text)
        description = "\n\n".join(answer for answer in answers if answer)
        validate_form_field("description", description)
        data["description_answers"] = answers
        if len(answers) < len(DESCRIPTION_PROMPTS):
            return self.description_prompt(step, data, self.dialog(step, data))
        if editing:
            preview = t("profile.description_preview", description=description)
            return self.form_admin_button(self.confirm("edit_description", {"description": description,
                                                                            "description_answers": answers}, preview,
                                                       t("buttons.confirm"), "profile"))
        data["description"] = description
        return self.form_prompt("class", self.dialog("form_class", data))

    def form_preview(self, data):
        text = t("profile.preview") + self.form_summary(data)
        return self.form_admin_button(self.confirm("save", data, text, t("buttons.send_profile")))

    def input_form(self, field, text, data):
        self.g.check_form(self.uid, allow_readmission=True)
        if field == "class":
            text = self.g.class_label(text)
        else:
            validate_form_field(field, text)
        data[field] = text
        if field == "name":
            return self.form_preview(data)
        if field == "alias":
            step = "form_description"
            return self.description_prompt(step, data, self.dialog(step, data))
        return self.form_prompt("name", self.dialog("form_name", data))

    def confirm(self, action, data, text, label=t("buttons.confirm"), cancel="home"):
        nonce = self.dialog("confirm", {"action": action, **data})
        return View(text, (button(label, f"ok:{nonce}"), button(t("buttons.cancel"), cancel)))

    def task(self, pair_id=None, choosing=False):
        person = self.linked()
        navigation = (button(t("buttons.task_history"), "task_history:0"),
                      ((t("buttons.refresh"), "task"), (t("buttons.menu"), "home")))
        if self.g.season()["paused_at"] is not None:
            return View(t("task.season_paused"), navigation)
        if pair_id is not None:
            person, pair = self.g.own_active(self.uid, pair_id, allow_paused=True)
        else:
            pair = self.g.active(person["id"])
        stat = self.g.stats(person["id"])
        if pair and pair["paused_at"] is not None:
            return View(t("task.paused"), (button(t("buttons.profile"), "profile"),) + navigation)
        if not pair:
            previous = self.g.one("""SELECT p.outcome,l.delta FROM ledger l JOIN pairs p ON p.id=l.pair
                                     WHERE l.participant=? ORDER BY l.happened DESC,p.id DESC LIMIT 1""", person["id"])
            status = (t("task.waiting_for_pair") if person["status"] == "queued" and person["moderation_approved"]
                      else self.status(person))
            result = t("task.previous", outcome=OUTCOMES[previous['outcome']], delta=previous['delta']) if previous else ""
            return View(t("task.list_card", status=status, balance=stat['balance'], previous=result), navigation)
        info = self.g.assignment(pair["id"], person["id"])
        pair_id = pair["id"]
        penalty = self.penalty_text(info)
        rows = []
        if info["answered"] is not None:
            progress = t("task.answer_received")
        elif choosing:
            progress = t("task.choose_answer")
            rows.extend(button(phrase, f"ans:{pair_id}:{token}") for token, phrase in json.loads(info["options"]))
        else:
            progress = ""
            rows.append(button(t("buttons.choose_answer"), f"choose:{pair_id}"))
        last = person["last_skip"]
        if last is None or self.g.now >= last + SKIP_SECONDS:
            rows.append(button(t("buttons.skip"), f"skip:{pair_id}"))
        else:
            progress += "\n" + t("task.skip_cooldown", date=self.g.date(last + SKIP_SECONDS))
        text = t("task.card", description=partner_description(info), secret=escape(info["phrase"]),
                 remaining=escape(left(pair["deadline"] - self.g.now)), penalty=escape(penalty),
                 balance=stat["balance"], progress=escape(progress))
        return View(text, tuple(rows) + navigation, parse_mode="HTML")

    def task_history(self, page):
        person_id = self.linked()["id"]
        count = self.g.stats(person_id)["assigned"]
        size = 3
        page = min(page, max(0, (count - 1) // size))
        lines = [escape(t("buttons.task_history"))]
        for pair in self.g.assignment_history(person_id, size, page * size):
            outcome = OUTCOMES.get(pair["outcome"], t("task.active_history"))
            delta = t("task.history_delta", points=pair["delta"]) if pair["delta"] is not None else ""
            lines.append(t("task.history_row", pair=pair["id"], date=self.g.date(pair["created"]),
                           description=partner_description(pair), outcome=escape(outcome), delta=escape(delta)))
        if not count:
            lines.append(escape(t("task.history_empty")))
        rows = pages(count, page, size, "task_history") + [button(t("buttons.task"), "task"), button(t("buttons.menu"), "home")]
        return View("\n\n".join(lines), tuple(rows), parse_mode="HTML")

    def penalty_text(self, info):
        if info["penalty"]:
            return t("task.penalty", points=info['penalty'])
        text = t("task.penalty_none")
        if info["start_successes"] < self.g.c.protected_meetings:
            text += t("task.penalty_threshold", meetings=self.g.c.protected_meetings)
        return text

    def result(self, outcome):
        stats = self.g.stats(self.linked()["id"])
        return View(t("task.result", outcome=OUTCOMES[outcome], balance=stats['balance']),
                    (button(t("buttons.task"), "task"), button(t("buttons.menu"), "home")))

    def ranking(self, page, prefix="rank"):
        person = self.linked()
        ranking = self.g.rated()
        ended = self.g.season()["state"] == "ended"
        page = min(page, max(0, (len(ranking) - 1) // 20))
        lines = [t("ranking.final") if ended else t("buttons.ranking"), ""]
        for row in ranking[page * 20:(page + 1) * 20]:
            full = t("ranking.completed") if ended and row["completed"] else ""
            lines.append(t("ranking.row", place=row["place"], alias=row["alias"], balance=row["balance"], completed=full))
        if not ranking:
            lines.append(t("ranking.empty"))
        place = next((row["place"] for row in ranking if row["participant"] == person["id"]), t("ranking.unranked"))
        lines.extend(["", t("ranking.own_place", place=place, balance=self.g.stats(person['id'])['balance'])])
        rows = pages(len(ranking), page, 20, prefix) + [button(t("buttons.menu"), "home")]
        return View("\n".join(lines), tuple(rows))

    def rules(self):
        c = self.g.c
        return View(
            t("rules.details", quick=QUICK_RULES, meetings=c.protected_meetings),
            (button(t("buttons.menu"), "home"),))

    def participation(self):
        person = self.linked()
        rows = []
        if self.g.season()["state"] == "running" and person["status"] not in {"exited", "dq", "completed", "ended"}:
            if person["status"] == "absent":
                rows.append(button(t("buttons.return_from_absence"), "return_from_absence"))
            elif person["admission"] == "approved":
                rows.append(button(t("buttons.set_absence"), "absence"))
            rows.append(button(t("buttons.exit"), "exit"))
        rows.append(button(t("buttons.menu"), "home"))
        return View(t("participation.status", status=self.status(person)), tuple(rows))

    def participation_confirm(self, action):
        person = self.linked()
        pair = self.g.active(person["id"])
        text = (t("participation.confirm_exit")
                if action == "exit" else t("participation.confirm_absence"))
        return self.confirm(action, {"pair": pair["id"] if pair else None}, text, cancel="participation")

    def admin(self):
        self.g.admin(self.uid)
        step, data, _ = self.get_dialog()
        if ("moderation_version" in data or step == "write_broadcast"
                or (step == "confirm" and data["action"] == "broadcast")):
            self.clear()
        season = self.g.season()
        state, sequence = season["state"], season["sequence"]
        rows = [button(t("buttons.people"), "people:0"), button(t("buttons.pairs"), "pairs:0"),
                button(t("buttons.broadcast"), "broadcast"),
                button(t("buttons.deliveries"), "delivery:0"),
                button(t("buttons.skip_history"), "skip_history:0"),
                button(t("buttons.moderation"), "moderation"),
                button(t("buttons.readmission"), "readmission_list:0")]
        paused_at = season["paused_at"]
        if state == "running" and paused_at is None:
            rows.insert(2, button(t("buttons.create_pair"), "create_pair"))
        if state == "preparation":
            status = t("admin.season_preparation")
            rows.insert(0, button(t("buttons.start_game"), f"start_game:{sequence}"))
        elif state == "running":
            rows.insert(0, button(t("buttons.finish_season"), f"finish_season:{sequence}"))
            if paused_at is None:
                status = t("admin.season_running", minutes=self.g.c.match_interval_minutes)
                rows.insert(0, button(t("buttons.pause_game"), f"pause_game:{sequence}"))
            else:
                status = t("admin.season_paused")
                rows.insert(0, button(t("buttons.resume_game"), f"resume_game:{sequence}:{paused_at}"))
        else:
            status = t("status.ended")
            rows.insert(0, button(t("buttons.new_season"), f"new_season:{sequence}"))
        rows.append(button(t("buttons.menu"), "home"))
        return View(t("admin.season_panel", title=t("buttons.admin"), status=status), tuple(rows))

    def moderation_feed(self, *, send_new=False):
        person = self.g.moderation_next(self.uid)
        back = button(t("buttons.admin"), "admin")
        if person is None:
            return View(t("moderation.empty"), (button(t("buttons.refresh"), "moderation"), back), send_new)
        prefix = f"moderate:{person['id']}:{person['moderation_version']}"
        rows = (button(t("buttons.confirm"), f"{prefix}:ok"),
                button(t("buttons.request_changes"), f"{prefix}:changes"),
                button(t("buttons.correction_disqualify"), f"{prefix}:dq"), back)
        return View(person["description"], rows, send_new)

    def moderate(self, pid, version, action):
        if action not in {"ok", "changes", "dq"}:
            raise Refused(t("errors.button_stale"))
        person = self.g.moderation_target(self.uid, pid, version)
        if person is None:
            return self.moderation_feed()
        if action == "changes":
            self.dialog("changes_reason", {"pid": pid, "revision": form_revision(person),
                                          "moderation_version": version})
            return View(t("admin.changes_prompt"), (button(t("buttons.cancel"), "moderation"),))
        if action == "ok":
            self.g.approve_moderation(self.uid, pid, version)
        else:
            pair = self.g.active(pid)
            self.g.disqualify(self.uid, pid, t("moderation.disqualification_reason"), pair["id"] if pair else None)
        return self.moderation_feed(send_new=True)

    def readmission_profile(self):
        status = self.g.readmission_status(self.uid)
        if status in {"pending", "denied"}:
            text = t("readmission.pending") if status == "pending" else t("readmission.denied")
            return self.form_admin_button(View(text, (button(t("buttons.menu"), "home"),)))
        return self.form_admin_button(View(t("readmission.removed"),
                                           (button(t("buttons.send_profile"), "form"), button(t("buttons.menu"), "home"))))

    def readmission_list(self, page):
        requests = self.g.all("SELECT * FROM readmission_requests WHERE season=? AND status='pending' ORDER BY id", self.g.id)
        page = min(page, max(0, (len(requests) - 1) // 10))
        rows = [button(clipped(json.loads(row["profile"])["alias"], 64), f"readmission_review:{row['id']}")
                for row in requests[page * 10:(page + 1) * 10]]
        rows.extend(pages(len(requests), page, 10, "readmission_list"))
        rows.append(button(t("buttons.admin"), "admin"))
        return View(t("readmission.list", count=len(requests)), tuple(rows))

    def readmission_review(self, request_id):
        self.g.admin(self.uid)
        request = self.g.readmission(request_id)
        if not request or request["status"] != "pending":
            raise Refused(t("errors.readmission_unavailable"))
        profile = self.form_summary(json.loads(request["profile"]))
        rows = self.review_actions(request) + [button(t("buttons.readmission"), "readmission_list:0")]
        text = (t("correction.review", profile=profile, id=request["telegram_id"]) if request["kind"] == "correction"
                else t("readmission.review", profile=profile, id=request["telegram_id"]))
        return View(text, tuple(rows))

    def review_actions(self, request):
        prefix = f"readmission_decide:{request['id']}"
        if request["kind"] == "correction":
            return [button(t("buttons.confirm"), f"{prefix}:1"),
                    button(t("buttons.correction_disqualify"), f"{prefix}:dq"),
                    button(t("buttons.request_changes"), f"{prefix}:changes")]
        return [button(t("buttons.allow_readmission"), f"{prefix}:1"),
                button(t("buttons.deny_readmission"), f"{prefix}:0")]

    def people(self, page, mode="people"):
        step, data, _ = self.get_dialog()
        query = data.get("query", "") if step == "search" else ""
        first = data.get("first") if step == mode else None
        if mode.endswith("_second") and first is None:
            raise Refused(t("admin.first_required"))
        people = self.g.all("""SELECT p.*,u.deliverable FROM participants p JOIN users u USING(telegram_id)
                               WHERE p.season=? ORDER BY p.name,p.id""", self.g.id)
        if mode == "people":
            returning = {row["telegram_id"]: row for row in self.g.all(
                """SELECT * FROM readmission_requests WHERE season=? AND kind='readmission'
                   AND status='pending' ORDER BY id""", self.g.id)}
            existing = {p["telegram_id"] for p in people}
            admins_without_profile = self.g.c.admins - existing - set(returning)
            entries = []
            for person in people:
                is_admin = person["telegram_id"] in self.g.c.admins
                if person["status"] == "dq" and not is_admin and person["telegram_id"] not in returning:
                    continue
                label = " · ".join(filter(None, (person["name"], person["class"], person["alias"])))
                if is_admin:
                    label = t("admin.admin_badge", name=label)
                entries.append((label, f"person:{person['id']}"))
            entries += [(json.loads(row["profile"])["alias"], f"readmission_review:{row['id']}")
                        for uid, row in returning.items() if uid not in existing]
            entries += [(t("admin.unregistered_admin", id=uid), f"admin_account:{uid}")
                        for uid in sorted(admins_without_profile)]
            if query:
                entries = [(label, callback) for label, callback in entries if query in normalize(label)]
        else:
            queued = mode.startswith("queued_pair_")
            prefix = mode.replace("pair_", "", 1)
            entries = []
            for person in people:
                if person["id"] == first or not self.g.eligible(person, manual=True, allow_paired=queued):
                    continue
                busy = t("status.paired") if person["status"] == "paired" else ""
                label = " · ".join(filter(None, (person["name"], person["class"], person["alias"], busy)))
                entries.append((label, f"{prefix}:{person['id']}"))
        size = 10
        page = min(page, max(0, (len(entries) - 1) // size))
        rows = [button(clipped(label, 64), callback) for label, callback in entries[page * size:(page + 1) * size]]
        rows.extend(pages(len(entries), page, size, mode))
        if mode == "people":
            rows += [button(t("buttons.search"), "search")]
            if query:
                rows.append(button(t("buttons.clear_search"), "all_people"))
        rows.append(button(t("buttons.admin"), "admin"))
        if mode == "people":
            title = t("buttons.people")
        elif mode.endswith("_first"):
            title = t("admin.pick_first")
        else:
            title = t("admin.pick_second")
        return View(t("admin.people_count", title=title, count=len(entries)), tuple(rows))

    def participant(self, pid):
        person = self.g.participant(pid)
        if not person:
            raise Refused(t("errors.profile_unavailable"))
        stats = self.g.stats(pid)
        pair = self.g.active(pid)
        account = self.g.one("SELECT deliverable,username FROM users WHERE telegram_id=?", person["telegram_id"])
        def percentage(key):
            return round(100 * stats[key] / max(1, stats["assigned"]))
        text = (t("admin.person_card",
                  fields=self.form_summary(person), telegram_id=person['telegram_id'],
                  admission=ADMISSION[person['admission']], participation=self.status(person),
                  delivery=t("delivery.available") if account["deliverable"] else t("delivery.unavailable"),
                  balance=stats['balance'], pairs=stats['assigned'], meetings=stats['successes'],
                  skips=stats['skips'], skip_rate=percentage('skips'), errors=stats['errors'],
                  error_rate=percentage('errors'),))
        if account["username"]:
            text += t("admin.telegram_username", username=account["username"])
        if person["last_skip"] is not None:
            text += t("admin.last_skip", date=self.g.date(person['last_skip']))
        if person["telegram_id"] in self.g.c.admins:
            text = t("admin.admin_badge", name=text)
        rows = [button(t("buttons.history"), f"hist:{pid}:0"), button(t("buttons.direct_message"), f"dm:{pid}")]
        if pair:
            rows.append(button(t("admin.active_pair_button", pair=pair['id']), f"pdetail:{pair['id']}"))
        request = self.g.one("""SELECT * FROM readmission_requests WHERE season=? AND telegram_id=?
                                AND status='pending'""", self.g.id, person["telegram_id"])
        if request and request["kind"] == "readmission":
            rows.append(button(t("buttons.readmission_application"), f"readmission_review:{request['id']}"))
        elif request:
            rows.extend(self.review_actions(request))
        elif person["status"] not in {"dq", "exited"}:
            rows.append(button(t("buttons.request_changes"), f"changes:{pid}"))
            rows.append(button(t("buttons.disqualify"), f"dq:{pid}"))
        rows.append(button(t("buttons.people"), "people:0"))
        return View(text, tuple(rows))

    def search_username(self, value):
        self.g.admin(self.uid)
        if not re.fullmatch(r"@[A-Za-z0-9_]{1,32}", value):
            raise Refused(t("validation.username_format"))
        row = self.g.one("SELECT telegram_id FROM users WHERE username=?", value[1:])
        if row:
            uid = row["telegram_id"]
            person = self.g.person(uid)
            if person:
                return self.participant(person["id"])
            request = self.g.one("""SELECT id FROM readmission_requests
                                    WHERE season=? AND telegram_id=? AND status='pending'""", self.g.id, uid)
            if request:
                return self.readmission_review(request["id"])
            text = t("admin.username_no_profile", username=value)
        else:
            text = t("admin.username_unknown", username=value)
        return View(text, (button(t("buttons.search"), "search"), button(t("buttons.people"), "people:0")))

    def history(self, pid, page):
        if not self.g.participant(pid):
            raise Refused(t("errors.player_unavailable"))
        count = self.g.stats(pid)["assigned"]
        page = min(page, max(0, (count - 1) // 8))
        history = self.g.assignment_history(pid, 8, page * 8)
        lines = [t("buttons.history")]
        for pair in history:
            other = self.g.participant(pair["b"] if pair["a"] == pid else pair["a"])
            outcome = OUTCOMES.get(pair["outcome"], t("admin.pair_active"))
            if pair["actor"]:
                actor = self.g.participant(pair["actor"])
                outcome += t("admin.history_actor", alias=actor['alias'])
            delta = t("admin.history_delta", delta=pair['delta']) if pair["delta"] is not None else ""
            timing = t("admin.history_answer", seconds=pair['answered'] - pair['created']) if pair["answered"] is not None else ""
            lines.append(t("admin.history_row", pair=pair["id"], partner=other["alias"],
                           created=self.g.date(pair["created"]), outcome=outcome, delta=delta, timing=timing))
        if not history:
            lines.append(t("admin.history_empty"))
        return View("\n\n".join(lines), tuple(pages(count, page, 8, f"hist:{pid}") +
                                                [button(t("buttons.view_profile"), f"person:{pid}")]))

    def pairs(self, page):
        pairs = self.g.all("SELECT * FROM pairs WHERE season=? AND closed IS NULL ORDER BY deadline,id", self.g.id)
        page = min(page, max(0, (len(pairs) - 1) // 10))
        rows = []
        lines = [t("admin.pair_count", count=len(pairs))]
        for pair in pairs[page * 10:(page + 1) * 10]:
            lines.append(self.pair_summary(pair, short=True))
            rows.append(button(t("admin.pair_button", pair=pair['id']), f"pdetail:{pair['id']}"))
        rows.extend(pages(len(pairs), page, 10, "pairs"))
        rows.append(button(t("buttons.admin"), "admin"))
        return View("\n\n".join(lines), tuple(rows))

    def skip_history(self, page):
        count = self.g.one("SELECT COUNT(*) FROM pairs WHERE season=? AND outcome='skip'", self.g.id)[0]
        size = 10
        page = min(page, max(0, (count - 1) // size))
        skips = self.g.all("""SELECT p.id,p.closed,actor.alias AS actor,target.alias AS target
                             FROM pairs p JOIN participants actor ON actor.id=p.actor
                             JOIN participants target ON target.id=CASE WHEN p.actor=p.a THEN p.b ELSE p.a END
                             WHERE p.season=? AND p.outcome='skip'
                             ORDER BY p.closed DESC,p.id DESC LIMIT ? OFFSET ?""", self.g.id, size, page * size)
        lines = [t("buttons.skip_history")]
        lines.extend(t("admin.skip_history_row", pair=row["id"], actor=row["actor"],
                       target=row["target"], date=self.g.date(row["closed"])) for row in skips)
        if not skips:
            lines.append(t("admin.skip_history_empty"))
        rows = pages(count, page, size, "skip_history") + [button(t("buttons.admin"), "admin")]
        return View("\n\n".join(lines), tuple(rows))

    def pair_summary(self, pair, short=False):
        lines = [t("admin.pair_card",
                   pair=pair['id'], created=self.g.date(pair['created']),
                   deadline=self.g.date(pair['deadline']),)]
        if pair["closed"] is None and pair["paused_at"] is not None:
            if self.g.season()["paused_at"] is not None:
                lines.append(t("task.season_paused"))
            else:
                lines.append(t("admin.pair_paused"))
        for pid in (pair["a"], pair["b"]):
            participant = self.g.participant(pid)
            info = self.g.assignment(pair["id"], pid)
            status = (t("admin.answer_right") if info["answer"] == info["correct"] else t("admin.answer_wrong")) if info["answered"] is not None else t("delivery.pending")
            if info["answered"] is not None and not short:
                status += t("admin.answer_time", seconds=info['answered'] - pair['created'])
            name = participant["alias"]
            if not short:
                name = " · ".join(filter(None, (participant["name"], participant["class"], name)))
            lines.append(t("admin.pair_member", name=name, status=status))
        if pair["closed"] is not None:
            lines.append(t("admin.pair_result", outcome=OUTCOMES[pair["outcome"]], date=self.g.date(pair["closed"])))
        return "\n".join(lines)

    def pair_detail(self, pair_id):
        pair = self.g.pair(pair_id)
        if not pair:
            raise Refused(t("errors.pair_unavailable"))
        rows = [button(t("buttons.pairs"), "pairs:0")]
        if pair["closed"] is None:
            rows.insert(0, button(t("buttons.break_pair"), f"break:{pair_id}"))
        return View(self.pair_summary(pair), tuple(rows))

    def deliveries(self, page):
        count = self.g.one("SELECT COUNT(*) FROM outbox WHERE season=? AND (admin IS NOT NULL OR "
                           "status='undeliverable')", self.g.id)[0]
        page = min(page, max(0, (count - 1) // 10))
        rows = self.g.all("""SELECT o.*,p.alias FROM outbox o LEFT JOIN participants p
                             ON p.season=o.season AND p.telegram_id=o.recipient
                             WHERE o.season=? AND (o.admin IS NOT NULL OR o.status='undeliverable')
                             ORDER BY o.id DESC LIMIT 10 OFFSET ?""", self.g.id, page * 10)
        states = {"pending": t("delivery.pending"), "retry": t("delivery.retry"), "sent": t("delivery.sent"),
                  "undeliverable": t("delivery.undeliverable"), "obsolete": t("delivery.obsolete")}
        kinds = {"new": t("delivery.new_task"), "expired": t("delivery.expiry"), "final": t("delivery.final"),
                 "dm": t("buttons.direct_message"), "broadcast": t("buttons.broadcast"),
                 "changes": t("buttons.request_changes"),
                 "pair_closed": t("delivery.pair_closed"), "removed": t("delivery.removed"),
                 "referral_bonus": t("delivery.referral_bonus"),
                 "correction_approved": t("delivery.readmission_result"),
                 "readmission": t("buttons.readmission"), "readmission_result": t("delivery.readmission_result"),
                 "started": t("buttons.start_game")}
        lines = [t("delivery.count", count=count)]
        for row in rows:
            error = t("delivery.error_suffix", error=row["error"]) if row["error"] else ""
            lines.append(t("delivery.row", id=row["id"], kind=kinds[row["kind"]],
                           recipient=row["alias"] or row["recipient"], status=states[row["status"]], error=error))
        return View("\n".join(lines), tuple(pages(count, page, 10, "delivery") + [button(t("buttons.admin"), "admin")]))

    def rate(self, kind, seconds, maximum):
        bucket = self.g.now // seconds
        row = self.g.one("SELECT bucket,hits FROM limits WHERE user=? AND kind=?", self.uid, kind)
        count = row["hits"] if row and row["bucket"] == bucket else 0
        if count >= maximum:
            raise Refused(t("errors.rate_limit"))
        self.g.run("""INSERT INTO limits VALUES(?,?,?,?) ON CONFLICT(user,kind) DO UPDATE SET
                      bucket=excluded.bucket,hits=excluded.hits""", self.uid, kind, bucket, count + 1)

    def on_text(self, text):
        text = text.strip()
        command = extract_command(text)
        if command == "start":
            parts = text.split(maxsplit=1)
            if len(parts) == 2 and re.fullmatch(r"ref_[0-9a-f]{32}", parts[1]):
                self.g.bind_referral(self.uid, parts[1].removeprefix("ref_"))
            return self.start()
        if command in {"menu", "cancel"}:
            self.clear()
            return self.main()
        if command == "admin":
            return self.admin()
        step, data, nonce = self.get_dialog()
        if step == "form_description" or (step == "edit_field" and data["field"] == "description"):
            return (self.input_description(step, text.replace("\r\n", "\n"), data) if text
                    else self.description_prompt(step, data, nonce))
        if step == "edit_field":
            field = data["field"]
            return self.save_edit(field, text) if text else self.edit_prompt(field, nonce)
        if step == "edit_choose":
            return self.edit_menu()
        if step and step.startswith("form_"):
            field = step.removeprefix("form_")
            return self.input_form(field, text, data) if text else self.form_prompt(field, nonce)
        if step in {"search_text", "write_dm", "write_broadcast", "break_reason", "dq_reason", "changes_reason"}:
            self.g.admin(self.uid)
            if step == "search_text":
                if text.startswith("@"):
                    return self.search_username(text)
                if not 1 <= len(text) <= 80:
                    raise Refused(t("validation.search_length"))
                self.dialog("search", {"query": normalize(text)})
                return self.people(0)
            limit = 1500 if step in {"write_dm", "write_broadcast"} else 300
            if not 1 <= len(text) <= limit or any(not char.isprintable() and char != "\n" for char in text):
                raise Refused(t("validation.text_length", limit=limit))
            if step == "write_dm":
                person = self.g.participant(data["pid"])
                body = t("notifications.admin_message", message=text)
                return self.confirm("dm", {**data, "text": text}, t("admin.message_preview", alias=person["alias"], body=body),
                                    t("buttons.enqueue_message"), "admin")
            if step == "write_broadcast":
                body = t("notifications.admin_message", message=text)
                return self.confirm("broadcast", {"text": text}, t("admin.broadcast_preview", body=body),
                                    t("buttons.broadcast_send"), "admin")
            if step == "dq_reason":
                return self.confirm("dq", {**data, "reason": text}, t("admin.disqualification_preview", reason=text),
                                    cancel="admin")
            if step == "changes_reason":
                return self.confirm("changes", {**data, "reason": text}, t("admin.changes_preview", reason=text),
                                    cancel="moderation" if "moderation_version" in data else "admin")
            nonce = self.dialog("break_choice", {**data, "reason": text})
            return View(t("admin.break_preview", pair=data['pair'], reason=text),
                        (button(t("buttons.break_allow_repeat"), f"bk:{nonce}:0"),
                         button(t("buttons.break_forbid_repeat"), f"bk:{nonce}:1"), button(t("buttons.cancel"), "admin")))
        if step == "confirm":
            return View(t("profile.confirm_hint"))
        return self.main()

    def on_confirm(self, nonce):
        step, data, token = self.get_dialog()
        if step != "confirm" or nonce != token:
            raise Refused(t("errors.confirmation_stale"))
        action = data["action"]
        if action in {"manual", "queue_pair", "dq", "dm", "changes"}:
            self.g.admin(self.uid)
        if "correction_request" in data:
            self.g.correction_target(self.uid, data["correction_request"])
        if action in {"save", "edit_description"} and len(self.description_answers(data)) < REQUIRED_DESCRIPTION_ANSWERS:
            step = "form_description" if action == "save" else "edit_field"
            if action == "edit_description":
                data["field"] = "description"
            data["description_answers"] = self.description_answers(data)
            return self.description_prompt(step, data, self.dialog(step, data), t("profile.description_required") + "\n\n")
        if action == "save":
            saved = self.g.save_form(self.uid, data)
            view = self.profile(t("profile.saved")) if saved else self.readmission_profile()
        elif action == "edit_description":
            return self.save_edit("description", data["description"])
        elif action in {"absence", "exit"}:
            self.g.participation(self.uid, action, data["pair"])
            view = self.participation()
        elif action == "skip":
            self.g.skip_and_rematch(self.uid, data["pair"])
            view = self.result("skip")
        elif action == "manual":
            pair = self.g.assign(data["first"], data["second"], self.uid)
            view = self.pair_detail(pair)
        elif action == "queue_pair":
            pair = self.g.queue_pair(self.uid, data["first"], data["second"])
            view = self.pair_detail(pair) if pair is not None else View(
                t("admin.pair_queued"), (button(t("buttons.admin"), "admin"),))
        elif action == "dq":
            self.g.disqualify(self.uid, data["pid"], data["reason"], data["pair"])
            view = self.participant(data["pid"])
        elif action == "changes":
            self.rate("dm", 60, 5)
            from_feed = "moderation_version" in data
            if from_feed and not self.g.moderation_target(self.uid, data["pid"], data["moderation_version"]):
                raise Refused(t("errors.profile_changed"))
            self.g.request_changes(self.uid, data["pid"], data["reason"], data["revision"], self.event)
            view = self.moderation_feed(send_new=True) if from_feed else self.participant(data["pid"])
        elif action == "dm":
            self.rate("dm", 60, 5)
            person = self.g.participant(data["pid"])
            self.g.enqueue("dm", person["telegram_id"], person["id"], {"text": data["text"]},
                           f"dm:{self.event}", self.uid)
            self.g.audit(self.uid, "message", person["id"], result=t("status.queued"))
            view = View(t("admin.message_enqueued"),
                        (button(t("buttons.deliveries"), "delivery:0"), button(t("buttons.admin"), "admin")))
        elif action == "broadcast":
            count = self.g.broadcast(self.uid, data["text"])
            view = View(t("admin.broadcast_enqueued", count=count),
                        (button(t("buttons.deliveries"), "delivery:0"), button(t("buttons.admin"), "admin")))
        else:
            raise Refused(t("errors.confirmation_unknown"))
        self.clear()
        return view

    def on_callback(self, raw):
        if not isinstance(raw, str) or not 1 <= len(raw) <= 64:
            raise Refused(t("errors.button_stale"))
        command, *args = raw.split(":")
        counts = {"home": 0, "task": 0, "profile": 0, "rules": 0, "participation": 0, "form": 0, "referrals": 0,
                  "absence": 0, "return_from_absence": 0, "exit": 0, "rank": 1, "task_history": 1,
                  "choose": 1, "ans": 2, "skip": 1, "skip_ok": 2,
                  "skip_description": 1, "edit_field": 2, "ok": 1, "admin": 0,
                  "readmission_list": 1, "readmission_review": 1, "readmission_decide": 2,
                  "people": 1, "pairs": 1, "delivery": 1, "person": 1,
                  "start_game": 1, "pause_game": 1, "resume_game": 2, "finish_season": 1, "new_season": 1,
                  "season_rank": 2, "admin_account": 1,
                  "skip_history": 1, "broadcast": 0, "moderation": 0, "moderate": 3,
                  "pdetail": 1, "hist": 2, "search": 0, "all_people": 0, "changes": 1, "pair_first": 1,
                  "pair_second": 1, "first": 1, "second": 1, "dm": 1, "break": 1, "bk": 2, "dq": 1,
                  "create_pair": 0, "queued_pair_first": 1, "queued_pair_second": 1,
                  "queued_first": 1, "queued_second": 1}
        if counts.get(command) != len(args):
            raise Refused(t("errors.button_stale"))
        if command == "admin":
            return self.admin()
        menus = {"home": self.main, "task": self.task, "profile": self.profile,
                 "rules": self.rules, "participation": self.participation, "referrals": self.referrals}
        if command in menus:
            self.clear()
            return menus[command]()
        if command == "form":
            return self.edit_menu()
        if command == "edit_field":
            step, data, nonce = self.get_dialog()
            if nonce != args[0]:
                raise Refused(t("errors.button_stale"))
            if step == "edit_choose" and args[1] in EDIT_FIELDS:
                self.g.check_form(self.uid)
                field = args[1]
                return self.edit_prompt(field, self.dialog("edit_field", {"field": field}))
            raise Refused(t("errors.button_stale"))
        if command in {"absence", "exit"}:
            return self.participation_confirm(command)
        if command == "return_from_absence":
            self.g.return_from_absence(self.uid)
            self.clear()
            return self.participation()
        if command == "rank":
            return self.ranking(self.number(args[0]))
        if command == "season_rank":
            sequence, page = map(self.number, args)
            row = self.g.one("SELECT id FROM seasons WHERE series=? AND sequence=? AND state='ended'",
                             self.g.c.id, sequence)
            if not row:
                raise Refused(t("errors.button_stale"))
            archive = Game(self.g.db, self.g.c, self.g.now, season_id=row["id"])
            return Interface(archive, self.uid, self.event).ranking(page, f"season_rank:{sequence}")
        if command == "task_history":
            return self.task_history(self.number(args[0]))
        if command == "ok":
            return self.on_confirm(args[0])
        if command == "skip_description":
            step, data, nonce = self.get_dialog()
            if nonce == args[0] and (step == "form_description" or
                                     (step == "edit_field" and data["field"] == "description")):
                return self.input_description(step, "", data)
            raise Refused(t("errors.button_stale"))
        if command in {"choose", "ans", "skip", "skip_ok"}:
            pid = self.number(args[0])
            if command == "choose":
                return self.task(pid, choosing=True)
            if command == "ans":
                self.clear()
                result = self.g.answer(self.uid, pid, args[1])
                return self.task(pid) if result == "waiting" else self.result(result)
            if command == "skip":
                person, _ = self.g.own_active(self.uid, pid)
                if person["last_skip"] is not None and self.g.now < person["last_skip"] + SKIP_SECONDS:
                    raise Refused(t("task.skip_cooldown", date=self.g.date(person['last_skip'] + SKIP_SECONDS)))
                return self.confirm("skip", {"pair": pid}, t("task.confirm_skip"),
                                    t("buttons.confirm_skip"), "task")
            step, data, nonce = self.get_dialog()
            if step != "skip" or nonce != args[1] or data["pair"] != pid:
                raise Refused(t("errors.confirmation_stale"))
            self.g.skip_and_rematch(self.uid, pid)
            self.clear()
            return self.result("skip")
        self.g.admin(self.uid)
        return self.admin_callback(command, args)

    @staticmethod
    def number(value):
        if not value.isascii() or not value.isdecimal() or len(value) > 18:
            raise Refused(t("errors.button_stale"))
        return int(value)

    def admin_callback(self, command, args):
        if command == "moderation":
            _, data, _ = self.get_dialog()
            if "moderation_version" in data:
                self.clear()
            return self.moderation_feed()
        if command == "moderate":
            return self.moderate(self.number(args[0]), self.number(args[1]), args[2])
        if command == "broadcast":
            self.dialog("write_broadcast", {})
            return View(t("admin.broadcast_prompt"), (button(t("buttons.cancel"), "admin"),))
        if command == "skip_history":
            return self.skip_history(self.number(args[0]))
        if command in {"readmission_list", "readmission_review", "readmission_decide"}:
            value = self.number(args[0])
            if command == "readmission_list":
                return self.readmission_list(value)
            if command == "readmission_review":
                return self.readmission_review(value)
            if args[1] in {"dq", "changes"}:
                person = self.g.correction_target(self.uid, value)
                data = {"pid": person["id"], "correction_request": value}
                if args[1] == "dq":
                    pair = self.g.active(person["id"])
                    self.dialog("dq_reason", {**data, "pair": pair["id"] if pair else None})
                    return View(t("admin.disqualification_reason_prompt"), (button(t("buttons.cancel"), "admin"),))
                self.dialog("changes_reason", {**data, "revision": form_revision(person)})
                return View(t("admin.changes_prompt"), (button(t("buttons.cancel"), "admin"),))
            if args[1] not in {"0", "1"}:
                raise Refused(t("errors.button_stale"))
            self.g.decide_readmission(self.uid, value, args[1] == "1")
            return self.readmission_list(0)
        if command in {"start_game", "finish_season", "new_season"}:
            if self.number(args[0]) != self.g.season()["sequence"]:
                raise Refused(t("errors.button_stale"))
            if command == "start_game":
                self.g.start_game(self.uid)
            elif command == "finish_season":
                self.g.finish(self.uid)
            else:
                filename = self.g.new_season(self.uid)
                panel = self.admin()
                return panel._replace(text=t("admin.new_season_started", filename=filename) + "\n\n" + panel.text)
            return self.admin()
        if command in {"pause_game", "resume_game"}:
            if self.number(args[0]) != self.g.season()["sequence"]:
                raise Refused(t("errors.button_stale"))
            if command == "pause_game":
                self.g.pause_game(self.uid)
            else:
                self.g.resume_game(self.uid, self.number(args[1]))
            return self.admin()
        if command == "search":
            self.dialog("search_text", {})
            return View(t("admin.search_prompt"), (button(t("buttons.cancel"), "admin"),))
        if command == "all_people":
            self.clear()
            return self.people(0)
        if command == "create_pair":
            self.g.require_pairing_open()
            self.clear()
            return View(t("admin.pair_mode"), (button(t("buttons.create_pair_now"), "pair_first:0"),
                        button(t("buttons.queue_pair"), "queued_pair_first:0"),
                        button(t("buttons.cancel"), "admin")))
        if command == "bk":
            step, data, nonce = self.get_dialog()
            if step != "break_choice" or nonce != args[0] or args[1] not in {"0", "1"}:
                raise Refused(t("errors.confirmation_stale"))
            self.g.break_pair(self.uid, data["pair"], data["reason"], args[1] == "1")
            self.clear()
            return self.pair_detail(data["pair"])
        pid = self.number(args[0])
        if command == "admin_account":
            if pid not in self.g.c.admins:
                raise Refused(t("errors.player_unavailable"))
            person = self.g.person(pid)
            if person is not None:
                return self.participant(person["id"])
            return View(t("admin.unregistered_admin", id=pid), (button(t("buttons.people"), "people:0"),))
        screens = {"people": self.people, "pairs": self.pairs, "delivery": self.deliveries,
                   "person": self.participant, "pdetail": self.pair_detail}
        if command in screens:
            return screens[command](pid)
        if command == "hist":
            return self.history(pid, self.number(args[1]))
        if command == "break":
            pair = self.g.pair(pid)
            if not pair or pair["closed"] is not None:
                raise Refused(t("errors.pair_already_closed"))
            self.dialog("break_reason", {"pair": pid})
            return View(t("admin.break_reason_prompt"), (button(t("buttons.cancel"), "admin"),))
        if command in {"pair_first", "pair_second", "queued_pair_first", "queued_pair_second"}:
            self.g.require_pairing_open()
            if command.endswith("_first"):
                self.clear()
            return self.people(pid, command)
        if command in {"first", "queued_first"}:
            queued = command == "queued_first"
            self.g.require_pairing_open()
            if not self.g.eligible(self.g.participant(pid), manual=True, allow_paired=queued):
                raise Refused(t("errors.player_unavailable_now"))
            mode = "queued_pair_second" if queued else "pair_second"
            self.dialog(mode, {"first": pid})
            return self.people(0, mode)
        if command in {"second", "queued_second"}:
            queued = command == "queued_second"
            self.g.require_pairing_open()
            mode = "queued_pair_second" if queued else "pair_second"
            step, data, _ = self.get_dialog()
            first = self.g.participant(data["first"]) if step == mode else None
            second = self.g.participant(pid)
            if not first or not second or first["id"] == pid:
                raise Refused(t("errors.two_players_required"))
            action = "queue_pair" if queued else "manual"
            preview = t("admin.queued_pair_preview", first=first["alias"], second=second["alias"]) if queued else t(
                "admin.manual_pair_preview", first=first["alias"], second=second["alias"])
            return self.confirm(action, {"first": first["id"], "second": pid}, preview, cancel="admin")
        person = self.g.participant(pid)
        if not person:
            raise Refused(t("errors.player_unavailable"))
        if command == "changes":
            if person["status"] in {"dq", "exited"}:
                raise Refused(t("errors.profile_unavailable"))
            self.dialog("changes_reason", {"pid": pid, "revision": form_revision(person)})
            return View(t("admin.changes_prompt"), (button(t("buttons.cancel"), "admin"),))
        if command == "dm":
            self.dialog("write_dm", {"pid": pid})
            return View(t("admin.message_prompt", alias=person['alias']), (button(t("buttons.cancel"), "admin"),))
        if command == "dq":
            pair = self.g.active(pid)
            self.dialog("dq_reason", {"pid": pid, "pair": pair["id"] if pair else None})
            return View(t("admin.disqualification_reason_prompt"), (button(t("buttons.cancel"), "admin"),))
        raise Refused(t("errors.button_stale"))
