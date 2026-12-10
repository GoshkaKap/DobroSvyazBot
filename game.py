"""Игровые переходы. Все публичные операции выполняются внутри транзакции БД."""
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, time as day_time, timedelta
from pathlib import Path
from random import SystemRandom

from config import FORM_LIMITS, PAIR_SECONDS, SKIP_SECONDS, TICK_SECONDS, normalize
from copy_text import t


class Refused(Exception):
    """Сообщение, которое разрешено показать игроку."""


OUTCOMES = {
    "success": t("outcome.success"), "wrong": t("outcome.wrong"),
    "skip": t("outcome.skip"), "expired": t("outcome.expired"), "absence": t("outcome.absence"),
    "exit": t("outcome.exit"), "break": t("outcome.break"),
    "dq": t("outcome.disqualified"), "end": t("outcome.season_end"), "changes": t("outcome.changes"),
}
STATUSES = {
    "inactive": t("status.inactive"), "queued": t("status.queued"), "paired": t("status.paired"),
    "absent": t("status.absent"), "exited": t("status.exited"), "dq": t("status.disqualified"),
    "completed": t("status.completed"), "ended": t("status.ended"),
}
ADMISSION = {
    "pending": t("admission.pending"), "approved": t("admission.approved"), "changes": t("admission.changes"),
}
RANDOM = SystemRandom()
CLASS_LABEL = re.compile(r"(6|7|8|9|10|11)[ \t]*([А-Яа-яЁёA-Za-z])")
CLASS_LETTERS = str.maketrans("ABCEHKMOPTXY", "АВСЕНКМОРТХУ")
SAME_CLASS_CHANCE = 0.10


def class_category(label):
    match = CLASS_LABEL.fullmatch(label)
    if match:
        return "6–8" if int(match[1]) <= 8 else "9–11"
    return None


def form_revision(person):
    fields = [person[key] for key in ("name", "class", "alias", "description")]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()[:20]


def validate_form_field(field, value):
    low, high = FORM_LIMITS[field]
    if field == "description":
        if not low <= len(value) <= high or any(not char.isprintable() and char != "\n" for char in value):
            raise Refused(t("validation.description_length", limit=high))
        return
    if not low <= len(value) <= high or not value.isprintable():
        raise Refused(t("validation.field_length", min_length=low, max_length=high))


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def migrate(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = connect(path)
    try:
        db.execute("PRAGMA journal_mode = WAL")
        for file in sorted(Path(__file__).with_name("migrations").glob("*.sql")):
            version = int(file.name.split("_", 1)[0])
            if db.execute("PRAGMA user_version").fetchone()[0] < version:
                db.executescript(f"BEGIN IMMEDIATE;\n{file.read_text(encoding='utf-8')}\n"
                                 f"PRAGMA user_version = {version};\nCOMMIT;")
    finally:
        db.close()


@contextmanager
def transaction(path):
    db = connect(path)
    try:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    finally:
        db.close()


class Game:
    def __init__(self, db, config, now=None, *, season_id=None):
        self.db = db
        self.c = config
        self.now = int(time.time()) if now is None else now
        latest = self.one("SELECT id FROM seasons WHERE series=? ORDER BY sequence DESC LIMIT 1", config.id)
        self.id = season_id or (latest["id"] if latest else config.id)

    def one(self, sql, *params):
        return self.db.execute(sql, params).fetchone()

    def all(self, sql, *params):
        return self.db.execute(sql, params).fetchall()

    def run(self, sql, *params):
        return self.db.execute(sql, params)

    def initialize(self):
        self.run("INSERT OR IGNORE INTO seasons(id,zone,version,series) VALUES(?,?,?,?)",
                 self.id, self.c.zone.key, self.c.version, self.c.id)
        self.update_season_settings()
        for admin in self.c.admins:
            self.sync_review_notices(admin)

    def update_season_settings(self):
        if self.season()["zone"] != self.c.zone.key:
            raise ValueError("Для другого часового пояса создайте новый сезон")
        self.run("UPDATE seasons SET version=? WHERE id=?", self.c.version, self.id)
        phrases = json.dumps(self.c.phrases, ensure_ascii=False)
        self.run("INSERT OR IGNORE INTO banks VALUES(?,?,?)", self.id, self.c.bank_version, phrases)

    def season(self):
        return self.one("SELECT * FROM seasons WHERE id=?", self.id)

    def date(self, epoch):
        return datetime.fromtimestamp(epoch, self.c.zone).strftime("%d.%m.%Y %H:%M")

    def next_day(self, epoch):
        date = datetime.fromtimestamp(epoch, self.c.zone).date() + timedelta(days=1)
        return int(datetime.combine(date, day_time.min, self.c.zone).timestamp())

    def user(self, telegram_id, reachable=False):
        self.run("INSERT OR IGNORE INTO users(telegram_id,created_at) VALUES(?,?)", telegram_id, self.now)
        if reachable:
            self.run("UPDATE users SET deliverable=1 WHERE telegram_id=?", telegram_id)

    def set_username(self, telegram_id, username):
        if username:
            self.run("""UPDATE users SET username=NULL,username_checked_at=NULL
                        WHERE username=? AND telegram_id<>?""", username, telegram_id)
        self.run("UPDATE users SET username=?,username_checked_at=? WHERE telegram_id=?",
                 username or None, self.now, telegram_id)

    def person(self, telegram_id):
        return self.one("SELECT * FROM participants WHERE season=? AND telegram_id=?", self.id, telegram_id)

    def participant(self, person_id):
        return self.one("SELECT * FROM participants WHERE season=? AND id=?", self.id, person_id)

    def referral_code(self, telegram_id):
        self.run("""INSERT INTO referral_codes(telegram_id,code) VALUES(?,?)
                    ON CONFLICT(telegram_id) DO NOTHING""", telegram_id, secrets.token_hex(16))
        return self.one("SELECT code FROM referral_codes WHERE telegram_id=?", telegram_id)["code"]

    def bind_referral(self, telegram_id, code):
        self.run("""INSERT INTO referrals(invited,inviter)
                    SELECT ?,telegram_id FROM referral_codes WHERE code=? AND telegram_id<>?
                    AND NOT EXISTS (SELECT 1 FROM participants WHERE telegram_id=?)
                    ON CONFLICT(invited) DO NOTHING""", telegram_id, code, telegram_id, telegram_id)

    def referral_count(self, telegram_id):
        return self.one("""SELECT COUNT(*) FROM referrals r WHERE r.inviter=?
                           AND EXISTS (SELECT 1 FROM participants p WHERE p.telegram_id=r.invited)""",
                        telegram_id)[0]

    def pair(self, pair_id):
        return self.one("SELECT * FROM pairs WHERE season=? AND id=?", self.id, pair_id)

    def active(self, person_id):
        return self.one("SELECT p.* FROM active_slots s JOIN pairs p ON p.id=s.pair "
                        "WHERE s.participant=? AND p.season=?", person_id, self.id)

    def assignment(self, pair_id, person_id):
        return self.one("SELECT * FROM assignments WHERE pair=? AND participant=?", pair_id, person_id)

    def stats(self, person_id):
        return self.one(
            """SELECT COUNT(*) AS assigned,
                COALESCE(SUM(p.outcome='success'),0) AS successes,
                COALESCE(SUM(p.outcome='success' AND p.closed>=?),0) AS recent,
                COALESCE((SELECT SUM(delta) FROM point_entries WHERE participant=?),0) AS balance,
                COALESCE(SUM(p.outcome='skip' AND p.actor=a.participant),0) AS skips,
                COALESCE(SUM(p.outcome='wrong' AND p.actor=a.participant),0) AS errors
               FROM assignments a JOIN pairs p ON p.id=a.pair
               WHERE a.participant=?""", self.now - self.c.activity_hours * 3600, person_id, person_id)

    def assignment_history(self, person_id, limit, offset):
        return self.all("""SELECT p.*,a.description,a.partner_class,a.answered,l.delta
                           FROM assignments a JOIN pairs p ON p.id=a.pair
                           LEFT JOIN ledger l ON l.pair=a.pair AND l.participant=a.participant
                           WHERE p.season=? AND a.participant=?
                           ORDER BY p.created DESC,p.id DESC LIMIT ? OFFSET ?""",
                        self.id, person_id, limit, offset)

    def rated(self):
        if self.season()["state"] == "ended":
            return self.all("SELECT * FROM final_ranking WHERE season=? ORDER BY place,alias,participant", self.id)
        return self.all(
            """WITH balances AS (
                SELECT p.id AS participant,p.alias,
                    COALESCE((SELECT SUM(delta) FROM point_entries WHERE participant=p.id),0) AS balance,
                    p.status='completed' AS completed
                FROM participants p
                WHERE p.season=? AND p.approved_at IS NOT NULL AND p.status NOT IN ('exited','dq')
            ) SELECT *,DENSE_RANK() OVER (ORDER BY balance DESC) AS place
              FROM balances ORDER BY place,alias,participant""", self.id)

    def admin(self, telegram_id):
        if telegram_id not in self.c.admins:
            raise Refused(t("errors.admin_required"))

    def audit(self, admin, action, target, reason="", result=t("admin.audit_success")):
        return self.run("INSERT INTO audit(season,admin,action,target,reason,happened,result) VALUES(?,?,?,?,?,?,?)",
                        self.id, admin, action, target, reason, self.now, result).lastrowid

    def enqueue(self, kind, recipient, object_id, payload, event_key, admin=None):
        self.run("""INSERT INTO outbox(season,kind,recipient,object_id,event_key,payload,next_attempt,admin)
                    VALUES(?,?,?,?,?,?,?,?)""",
                 self.id, kind, recipient, object_id, event_key,
                 json.dumps(payload, ensure_ascii=False), self.now, admin)

    def broadcast(self, admin, text):
        self.admin(admin)
        recipients = self.all("SELECT telegram_id FROM users WHERE deliverable=1 ORDER BY telegram_id")
        if not recipients:
            raise Refused(t("errors.broadcast_no_recipients"))
        broadcast_id = self.audit(admin, "broadcast", 0, result=t("status.queued"))
        for recipient in recipients:
            uid = recipient["telegram_id"]
            self.enqueue("broadcast", uid, broadcast_id, {"text": text}, f"broadcast:{broadcast_id}:{uid}", admin)
        return len(recipients)

    def set_status(self, person_id, status):
        self.run("UPDATE participants SET status=? WHERE id=?", status, person_id)
        if status != "queued":
            self.run("DELETE FROM queue WHERE participant=?", person_id)
        if status in {"exited", "dq"}:
            self.run("DELETE FROM queued_pairs WHERE season=? AND (a=? OR b=?)",
                     self.id, person_id, person_id)

    def queue(self, person_id, joined=None, auto_after=None):
        person = self.participant(person_id)
        if person["status"] in {"exited", "dq", "completed", "ended", "absent", "paired"}:
            return
        if person["admission"] == "approved":
            self.set_status(person_id, "queued")
            self.run("INSERT OR IGNORE INTO queue VALUES(?,?,?)",
                     person_id, self.now if joined is None else joined,
                     self.now if auto_after is None else auto_after)

    def check_form(self, telegram_id, *, allow_readmission=False):
        person = self.person(telegram_id)
        if person and person["admission"] == "pending" and person["status"] != "dq":
            raise Refused(t("correction.pending"))
        if person and (person["status"] == "exited" or (person["status"] == "dq" and not allow_readmission)):
            raise Refused(t("errors.profile_edit_unavailable"))
        return person

    def needs_readmission(self, telegram_id):
        latest = self.one("""SELECT p.status FROM participants p JOIN seasons s ON s.id=p.season
                             WHERE p.telegram_id=? AND s.series=? ORDER BY s.sequence DESC LIMIT 1""",
                          telegram_id, self.c.id)
        return bool(latest and latest["status"] == "dq")

    def readmission_status(self, telegram_id):
        row = self.one("""SELECT status FROM readmission_requests WHERE season=? AND telegram_id=? AND kind='readmission'
                          ORDER BY id DESC LIMIT 1""", self.id, telegram_id)
        return row["status"] if row else None

    def class_label(self, value):
        match = CLASS_LABEL.fullmatch(value.strip())
        if not match:
            raise Refused(t("validation.class_format"))
        number, letter = match.groups()
        return number + letter.upper()

    def save_form(self, telegram_id, data):
        person = self.check_form(telegram_id, allow_readmission=True)
        if person and person["status"] != "dq" and person["admission"] == "changes":
            raise Refused(t("correction.edit_required"))
        name, alias, description = (data.get(key, "").strip() for key in ("name", "alias", "description"))
        label = self.class_label(data["class"])
        validate_form_field("alias", alias)
        validate_form_field("description", description)
        if name:
            validate_form_field("name", name)
        if self.needs_readmission(telegram_id):
            self.submit_readmission(telegram_id, {"name": name, "class": label, "alias": alias, "description": description})
            return False
        self.store_profile(telegram_id, name, label, alias, description)
        return True

    def store_profile(self, telegram_id, name, label, alias, description):
        previous = self.person(telegram_id)
        if previous and label != previous["class"] and self.active(previous["id"]):
            raise Refused(t("errors.class_change_active"))
        self.write_profile("""INSERT INTO participants(season,telegram_id,name,class,alias,alias_key,description,
                                description_key,admission,approved_at)
                            VALUES(?,?,?,?,?,?,?,?,'approved',?) ON CONFLICT(season,telegram_id) DO UPDATE SET
                            name=excluded.name,class=excluded.class,alias=excluded.alias,alias_key=excluded.alias_key,
                            description=excluded.description,description_key=excluded.description_key,
                            admission=excluded.admission,
                            moderation_version=participants.moderation_version+CASE WHEN
                                participants.description<>excluded.description OR participants.status='dq' THEN 1 ELSE 0 END,
                            moderation_approved=CASE WHEN participants.description<>excluded.description
                                OR participants.status='dq' THEN 0 ELSE participants.moderation_approved END,
                            absent_until=CASE WHEN participants.status='dq' THEN NULL ELSE participants.absent_until END,
                            status=CASE WHEN participants.status='dq' THEN 'inactive' ELSE participants.status END,
                            approved_at=COALESCE(participants.approved_at,excluded.approved_at)""",
                           self.id, telegram_id, name, label, alias, normalize(alias), description,
                           normalize(description), self.now)
        if self.season()["state"] == "running":
            self.admit(self.person(telegram_id)["id"])
            if previous:
                self.refresh_class_completion(previous["class"], label)

    def submit_readmission(self, telegram_id, profile):
        status = self.readmission_status(telegram_id)
        if status != "approved" and status is not None:
            raise Refused(t("readmission.pending") if status == "pending" else t("readmission.denied"))
        for field in ("alias", "description"):
            key = normalize(profile[field])
            if field == "alias" and self.one("SELECT 1 FROM participants WHERE season=? AND telegram_id<>? AND alias_key=?",
                                            self.id, telegram_id, key):
                raise Refused(t("errors.duplicate_alias"))
            if field == "description" and self.one("SELECT 1 FROM participants WHERE season=? AND telegram_id<>? AND description_key=?",
                                                   self.id, telegram_id, key):
                raise Refused(t("errors.duplicate_description"))
        self.enqueue_review(telegram_id, profile, "readmission")

    def enqueue_review(self, telegram_id, profile, kind):
        self.run("INSERT INTO readmission_requests(season,telegram_id,profile,kind) VALUES(?,?,?,?)",
                 self.id, telegram_id, json.dumps(profile, ensure_ascii=False), kind)
        for admin in sorted(self.c.admins):
            self.sync_review_notices(admin)

    def sync_review_notices(self, admin):
        if admin not in self.c.admins:
            return
        self.run("""INSERT OR IGNORE INTO outbox(season,kind,recipient,object_id,event_key,payload,next_attempt)
                    SELECT r.season,'readmission',u.telegram_id,r.id,
                           'readmission:' || r.id || ':' || u.telegram_id,'{}',?
                    FROM readmission_requests r JOIN users u ON u.telegram_id=?
                    WHERE r.season=? AND r.status='pending' AND u.deliverable=1""",
                 self.now, admin, self.id)

    def readmission(self, request_id):
        return self.one("SELECT * FROM readmission_requests WHERE season=? AND id=?", self.id, request_id)

    def decide_readmission(self, admin, request_id, approved):
        self.admin(admin)
        request = self.readmission(request_id)
        if not request or request["status"] != "pending":
            raise Refused(t("errors.readmission_unavailable"))
        uid = request["telegram_id"]
        if request["kind"] == "correction":
            if not approved:
                raise Refused(t("errors.button_stale"))
            person = self.correction_target(admin, request_id)
            self.run("UPDATE participants SET admission='approved',moderation_approved=1 WHERE id=?", person["id"])
            season = self.season()
            if season["state"] == "running":
                self.admit(person["id"])
                pair = self.active(person["id"])
                if pair and season["paused_at"] is None:
                    self.resume_pairs(pair["id"])
            self.run("UPDATE readmission_requests SET status='approved' WHERE id=?", request_id)
            self.audit(admin, "correction_approved", request_id)
            self.enqueue("correction_approved", uid, request_id, {}, f"correction_approved:{request_id}")
            return
        if approved:
            profile = json.loads(request["profile"])
            self.store_profile(uid, profile["name"], profile["class"], profile["alias"], profile["description"])
        status = "approved" if approved else "denied"
        self.run("UPDATE readmission_requests SET status=? WHERE id=?", status, request_id)
        event = self.audit(admin, f"readmission_{status}", request_id)
        self.enqueue("readmission_result", uid, request_id, {"approved": approved}, f"readmission_result:{event}")

    def correction_target(self, admin, request_id):
        self.admin(admin)
        request = self.readmission(request_id)
        if not request or request["kind"] != "correction" or request["status"] != "pending":
            raise Refused(t("errors.readmission_unavailable"))
        person = self.person(request["telegram_id"])
        if not person or person["admission"] != "pending" or person["status"] in {"exited", "dq"}:
            raise Refused(t("errors.readmission_unavailable"))
        return person

    def moderation_next(self, admin):
        self.admin(admin)
        return self.one("""SELECT * FROM participants WHERE season=? AND telegram_id<>?
                         AND moderation_approved=0 AND admission IN ('approved','pending')
                         AND status NOT IN ('dq','exited') ORDER BY id LIMIT 1""", self.id, admin)

    def moderation_target(self, admin, pid, version):
        self.admin(admin)
        person = self.participant(pid)
        if (person and person["telegram_id"] != admin and person["moderation_version"] == version
                and not person["moderation_approved"] and person["admission"] in {"approved", "pending"}
                and person["status"] not in {"dq", "exited"}):
            return person
        return None

    def approve_moderation(self, admin, pid, version):
        person = self.moderation_target(admin, pid, version)
        if person is None:
            raise Refused(t("errors.profile_changed"))
        if person["admission"] == "pending":
            correction = self.one("""SELECT id FROM readmission_requests WHERE season=? AND telegram_id=?
                                     AND kind='correction' AND status='pending'""", self.id, person["telegram_id"])
            if not correction:
                raise Refused(t("errors.readmission_unavailable"))
            self.decide_readmission(admin, correction["id"], True)
        else:
            self.run("UPDATE participants SET moderation_approved=1 WHERE id=?", pid)
            self.audit(admin, "moderation_approved", pid)

    def update_profile_field(self, telegram_id, field, value):
        person = self.check_form(telegram_id)
        if not person:
            raise Refused(t("profile.required"))
        columns = {"alias": "alias=?,alias_key=?", "description": "description=?,description_key=?",
                   "class": "class=?", "name": "name=?"}
        if field not in columns:
            raise Refused(t("errors.button_stale"))
        value = value.strip()
        if field == "class":
            value = self.class_label(value)
            if value != person["class"] and self.active(person["id"]):
                raise Refused(t("errors.class_change_active"))
        elif field != "name" or value:
            validate_form_field(field, value)
        needs_review = person["admission"] == "changes"
        if needs_review and value == person[field]:
            raise Refused(t("correction.must_change"))
        refresh_review = needs_review or (field == "description" and value != person[field])
        values = (value, normalize(value)) if field in {"alias", "description"} else (value,)
        self.write_profile(f"""UPDATE participants SET {columns[field]},admission=?,
                               moderation_version=moderation_version+?,
                               moderation_approved=CASE WHEN ? THEN 0 ELSE moderation_approved END,
                               approved_at=COALESCE(approved_at,?) WHERE id=?""",
                           *values, "pending" if needs_review else "approved", refresh_review, refresh_review,
                           self.now, person["id"])
        if needs_review:
            profile = {key: value if key == field else person[key] for key in columns}
            self.enqueue_review(telegram_id, profile, "correction")
        elif self.season()["state"] == "running":
            self.admit(person["id"])
        if field == "class" and self.season()["state"] == "running":
            self.refresh_class_completion(person["class"], value)

    def write_profile(self, sql, *params):
        try:
            self.run(sql, *params)
        except sqlite3.IntegrityError as error:
            if "participants.description_key" in str(error):
                raise Refused(t("errors.duplicate_description")) from None
            if "participants.alias_key" in str(error):
                raise Refused(t("errors.duplicate_alias")) from None
            raise

    def admit(self, person_id):
        person = self.participant(person_id)
        joined = self.run("INSERT OR IGNORE INTO roster VALUES(?,?)", self.id, person_id).rowcount
        category = class_category(person["class"])
        if joined and category is not None:
            for candidate in self.all("SELECT id,class FROM participants WHERE season=? AND status='completed'", self.id):
                if class_category(candidate["class"]) == category and not self.has_completed(candidate["id"]):
                    self.set_status(candidate["id"], "inactive")
                    self.queue(candidate["id"])
        if not joined and person["status"] == "inactive" and self.has_completed(person_id):
            self.set_status(person_id, "completed")
        else:
            self.queue(person_id)

    def request_changes(self, admin, person_id, reason, revision, event):
        self.admin(admin)
        person = self.participant(person_id)
        if not person or person["status"] in {"dq", "exited"}:
            raise Refused(t("errors.profile_unavailable"))
        if revision != form_revision(person):
            raise Refused(t("errors.profile_changed"))
        self.cancel_correction(person["telegram_id"])
        self.run("UPDATE participants SET admission='changes' WHERE id=?", person_id)
        self.run("""UPDATE pairs SET paused_at=? WHERE id=(SELECT pair FROM active_slots WHERE participant=?)
                    AND paused_at IS NULL AND deadline>?""", self.now, person_id, self.now)
        if person["status"] in {"queued", "completed"}:
            self.set_status(person_id, "inactive")
        self.enqueue("changes", person["telegram_id"], person_id, {"reason": reason},
                     f"changes:{event}", admin)
        self.audit(admin, "changes", person_id, reason)

    def cancel_correction(self, telegram_id):
        self.run("""UPDATE readmission_requests SET status='denied'
                    WHERE season=? AND telegram_id=? AND status='pending' AND kind='correction'""",
                 self.id, telegram_id)

    def eligible(self, person, *, manual=False, allow_paired=False):
        statuses = {"queued", "completed"} if manual else {"queued"}
        if allow_paired:
            statuses.add("paired")
        return bool(person and person["admission"] == "approved" and person["moderation_approved"]
                    and person["status"] in statuses
                    and self.one("SELECT deliverable FROM users WHERE telegram_id=?", person["telegram_id"])[0])

    def compatible(self, a, b):
        if a == b:
            return False
        return not self.one("""SELECT 1 FROM pairs WHERE season=? AND a=? AND b=?
                               AND (closed IS NULL OR block_repeat=1 OR repeat_at>?) LIMIT 1""",
                            self.id, *sorted((a, b)), self.now)

    def penalty(self, successes, balance):
        if successes < self.c.protected_meetings:
            return 0
        return min(10, math.ceil(2 * math.log1p(max(balance, 0) / 10)))

    def assign(self, first, second, admin=None):
        if admin is not None:
            self.admin(admin)
        return self._assign(first, second, admin)

    def require_pairing_open(self):
        season = self.season()
        if season["state"] != "running":
            raise Refused(t("errors.season_inactive"))
        if season["paused_at"] is not None:
            raise Refused(t("task.season_paused"))

    def _assign(self, first, second, admin):
        self.require_pairing_open()
        if first == second:
            raise Refused(t("errors.two_players_required"))
        a, b = sorted((first, second))
        people = [self.participant(a), self.participant(b)]
        if any(self.active(person_id) for person_id in (a, b)):
            raise Refused(t("errors.player_already_paired"))
        if not all(self.eligible(p, manual=admin is not None) for p in people):
            raise Refused(t("errors.match_unavailable"))
        if admin is None:
            first_category, second_category = (class_category(p["class"]) for p in people)
            if first_category is None or first_category != second_category:
                raise Refused(t("errors.match_unavailable"))
            if not self.compatible(a, b):
                raise Refused(t("errors.repeat_forbidden"))
        pair_id = self.run("""INSERT INTO pairs(season,a,b,created,deadline,manual,bank_version)
                              VALUES(?,?,?,?,?,?,?)""",
                           self.id, a, b, self.now, self.now + PAIR_SECONDS,
                           int(admin is not None), self.c.bank_version).lastrowid
        phrases = RANDOM.sample(self.c.phrases, 2)
        for index, person in enumerate(people):
            other = 1 - index
            pid = person["id"]
            phrase, correct_phrase = phrases[index], phrases[other]
            decoys = RANDOM.sample([p for p in self.c.phrases if p not in phrases], 3)
            choices = [(secrets.token_urlsafe(8), value) for value in [correct_phrase, *decoys]]
            correct = choices[0][0]
            RANDOM.shuffle(choices)
            stats = self.stats(pid)
            self.run("""INSERT INTO assignments(pair,participant,description,partner_class,phrase,options,correct,
                        start_successes,start_balance,penalty) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                     pair_id, pid, people[other]["description"], people[other]["class"], phrase,
                     json.dumps(choices, ensure_ascii=False),
                     correct, stats["successes"], stats["balance"], self.penalty(stats["successes"], stats["balance"]))
            self.run("INSERT INTO active_slots VALUES(?,?)", pid, pair_id)
            self.set_status(pid, "paired")
            self.enqueue("new", person["telegram_id"], pair_id, {"participant": pid}, f"new:{pair_id}:{pid}")
        if admin is not None:
            self.audit(admin, "manual_pair", pair_id)
        return pair_id

    def queue_pair(self, admin, first, second):
        self.admin(admin)
        self.require_pairing_open()
        if first == second:
            raise Refused(t("errors.two_players_required"))
        a, b = sorted((first, second))
        people = [self.participant(pid) for pid in (a, b)]
        if not all(self.eligible(p, manual=True, allow_paired=True) for p in people):
            raise Refused(t("errors.match_unavailable"))
        # All writes run in an immediate transaction, including checks across both columns.
        if self.one("SELECT 1 FROM queued_pairs WHERE season=? AND (a IN (?,?) OR b IN (?,?))",
                    self.id, a, b, a, b):
            raise Refused(t("errors.player_already_queued"))
        if all(self.eligible(p, manual=True) for p in people):
            return self._assign(a, b, admin)
        queued = self.run("INSERT INTO queued_pairs(season,a,b,admin) VALUES(?,?,?,?)", self.id, a, b, admin)
        self.audit(admin, "queue_pair", queued.lastrowid)
        return None

    def activate_queued_pairs(self):
        season = self.season()
        if season["state"] != "running" or season["paused_at"] is not None:
            return []
        created = []
        ready = self.all("""SELECT q.* FROM queued_pairs q
                            WHERE q.season=? AND NOT EXISTS (
                                SELECT 1 FROM active_slots s WHERE s.participant IN (q.a,q.b))
                            ORDER BY q.id""", self.id)
        for row in ready:
            people = (self.participant(row[side]) for side in ("a", "b"))
            if all(self.eligible(p, manual=True) for p in people):
                created.append(self._assign(row["a"], row["b"], row["admin"]))
                self.run("DELETE FROM queued_pairs WHERE id=?", row["id"])
        return created

    def matching_queue(self):
        rows = self.all("""SELECT p.id,p.class,q.joined FROM queue q JOIN participants p ON p.id=q.participant
                           JOIN users u ON u.telegram_id=p.telegram_id
                           WHERE p.season=? AND p.status='queued' AND p.admission='approved'
                           AND p.moderation_approved=1 AND u.deliverable=1 AND q.auto_after<=?""", self.id, self.now)

        def priority(row):
            stats = self.stats(row["id"])
            return (stats["successes"], stats["balance"], -stats["recent"], row["joined"])

        valid = [row for row in rows if class_category(row["class"]) is not None]
        RANDOM.shuffle(valid)
        return {row["id"]: row["class"] for row in sorted(valid, key=priority)}

    def choose_partner(self, pid, label, candidates):
        category = class_category(label)
        class_key = label.translate(CLASS_LETTERS)
        same_class = other_class = None
        for other, other_label in candidates.items():
            if class_category(other_label) != category or not self.compatible(pid, other):
                continue
            if class_key == other_label.translate(CLASS_LETTERS):
                if same_class is None:
                    same_class = other
            elif other_class is None:
                other_class = other
            if same_class is not None and other_class is not None:
                return same_class if RANDOM.random() < SAME_CLASS_CHANCE else other_class
        return other_class if other_class is not None else same_class

    def match(self):
        season = self.season()
        if season["state"] != "running" or season["paused_at"] is not None:
            return []
        created = self.activate_queued_pairs()
        remaining = self.matching_queue()
        for pid in list(remaining):
            if pid not in remaining:
                continue
            label = remaining.pop(pid)
            other = self.choose_partner(pid, label, remaining)
            if other is None:
                continue
            created.append(self.assign(pid, other))
            del remaining[other]
        return created

    def has_completed(self, pid):
        person = self.participant(pid)
        category = class_category(person["class"]) if person else None
        if category is None:
            return False
        roster = {row["id"] for row in self.all("""SELECT p.id,p.class FROM roster r
                                                  JOIN participants p ON p.id=r.participant WHERE r.season=?""", self.id)
                  if class_category(row["class"]) == category}
        if pid not in roster or len(roster) < 2:
            return False
        met = {row[0] for row in self.all("""SELECT CASE WHEN a=? THEN b ELSE a END FROM pairs
                                           WHERE season=? AND outcome='success' AND (a=? OR b=?)""",
                                        pid, self.id, pid, pid)}
        return roster - {pid} <= met

    def refresh_class_completion(self, previous, current):
        old_category, new_category = class_category(previous), class_category(current)
        if old_category == new_category:
            return
        players = self.all("""SELECT id,class,status FROM participants WHERE season=? AND admission='approved'
                              AND status IN ('completed','inactive','queued','absent')""", self.id)
        for player in players:
            if class_category(player["class"]) not in (old_category, new_category):
                continue
            pid = player["id"]
            if self.has_completed(pid):
                self.set_status(pid, "completed")
            elif player["status"] == "completed":
                self.set_status(pid, "inactive")
                self.queue(pid)

    def award_referrals(self, pair, closing):
        referrals = self.all("""SELECT friend.id AS invited, inviter.id AS recipient, r.inviter,
                                    COALESCE((SELECT SUM(delta) FROM point_entries
                                              WHERE participant=inviter.id),0) AS balance
                                FROM participants friend JOIN referrals r ON r.invited=friend.telegram_id
                                JOIN participants inviter ON inviter.telegram_id=r.inviter
                                    AND inviter.season=friend.season
                                WHERE friend.id IN (?,?) ORDER BY friend.id""", pair["a"], pair["b"])
        for referral in referrals:
            points = max(1, 5 - max(0, referral["balance"]) // 10)
            self.run("INSERT INTO referral_ledger VALUES(?,?,?,?,?)",
                     pair["id"], referral["invited"], referral["recipient"], points, closing)
            self.enqueue("referral_bonus", referral["inviter"], pair["id"], {"points": points},
                         f"referral_bonus:{pair['id']}:{referral['invited']}")

    def close(self, pair, outcome, actor=None, *, happened=None, forbid_repeat=False):
        pair_id = pair["id"]
        closing = self.now if happened is None else happened
        a, b = pair["a"], pair["b"]
        scores = {"success": (10, 10), "wrong": (-10, 0), "skip": (0, 5)}
        permanent = outcome in scores or forbid_repeat
        repeat_at = None
        if outcome == "expired":
            repeat_at = closing + self.c.retry_hours * 3600
        elif outcome == "absence":
            repeat_at = self.next_day(closing)
        result = self.run("""UPDATE pairs SET closed=?,outcome=?,actor=?,block_repeat=?,repeat_at=?
                             WHERE id=? AND closed IS NULL""",
                          closing, outcome, actor, int(permanent), repeat_at, pair_id)
        if not result.rowcount:
            raise Refused(t("errors.pair_closed"))
        if outcome == "success":
            self.award_referrals(pair, closing)
        self.run("DELETE FROM active_slots WHERE pair=?", pair_id)
        if outcome == "expired":
            deltas = tuple(-self.assignment(pair_id, pid)["penalty"] for pid in (a, b))
        else:
            deltas = scores.get(outcome, (0, 0))
            if actor == b and outcome != "end":
                deltas = deltas[::-1]
        for pid, delta in zip((a, b), deltas):
            self.run("INSERT INTO ledger VALUES(?,?,?,?)", pair_id, pid, delta, closing)
            person = self.participant(pid)
            if person["status"] == "paired":
                self.set_status(pid, "inactive")
                if (outcome == "success" or pair["manual"]) and self.has_completed(pid):
                    self.set_status(pid, "completed")
                elif outcome != "end":
                    auto_after = self.now + TICK_SECONDS if outcome == "break" else self.now
                    self.queue(pid, closing, auto_after)
            info = {"delta": delta, "balance": self.stats(pid)["balance"], "participant": pid, "outcome": outcome}
            kind = "expired" if outcome == "expired" else "pair_closed"
            self.enqueue(kind, person["telegram_id"], pair_id, info, f"{kind}:{pair_id}:{pid}")

    def own_active(self, telegram_id, pair_id, *, allow_paused=False):
        person = self.person(telegram_id)
        pair = self.pair(pair_id)
        if not person or not pair or person["id"] not in (pair["a"], pair["b"]):
            raise Refused(t("errors.task_unavailable"))
        if pair["closed"] is not None:
            raise Refused(t("task.closed_with_reason", outcome=OUTCOMES[pair['outcome']]))
        if not allow_paused and self.season()["paused_at"] is not None:
            raise Refused(t("task.season_paused"))
        if pair["paused_at"] is not None and not allow_paused:
            raise Refused(t("task.paused"))
        if pair["paused_at"] is None and self.now >= pair["deadline"]:
            raise Refused(t("errors.task_deadline"))
        return person, pair

    def answer(self, telegram_id, pair_id, option):
        person, pair = self.own_active(telegram_id, pair_id)
        assignment = self.assignment(pair_id, person["id"])
        if assignment["answered"] is not None:
            raise Refused(t("errors.answer_already_sent"))
        if option not in dict(json.loads(assignment["options"])):
            raise Refused(t("errors.answer_invalid"))
        self.run("UPDATE assignments SET answer=?,answered=? WHERE pair=? AND participant=?",
                 option, self.now, pair_id, person["id"])
        if option != assignment["correct"]:
            self.close(pair, "wrong", person["id"])
            return "wrong"
        partner = pair["b"] if person["id"] == pair["a"] else pair["a"]
        other = self.assignment(pair_id, partner)
        if other["answer"] == other["correct"]:
            self.close(pair, "success", person["id"])
            return "success"
        return "waiting"

    def skip(self, telegram_id, pair_id):
        person, pair = self.own_active(telegram_id, pair_id)
        last = person["last_skip"]
        if last is not None and self.now < last + SKIP_SECONDS:
            raise Refused(t("task.skip_cooldown", date=self.date(last + SKIP_SECONDS)))
        self.run("UPDATE participants SET last_skip=? WHERE id=?", self.now, person["id"])
        self.close(pair, "skip", person["id"])

    def skip_and_rematch(self, telegram_id, pair_id):
        self.skip(telegram_id, pair_id)
        self.activate_queued_pairs()
        pid = self.person(telegram_id)["id"]
        waiting = self.matching_queue()
        if pid in waiting:
            label = waiting.pop(pid)
            partner = self.choose_partner(pid, label, waiting)
            if partner is not None:
                self.assign(pid, partner)

    def participation(self, telegram_id, action, expected_pair):
        person = self.person(telegram_id)
        state = self.season()["state"]
        if not person or state != "running" or person["status"] in {
            "exited", "dq", "ended", "completed"
        }:
            raise Refused(t("errors.participation_unavailable"))
        if action == "absence" and (person["admission"] != "approved" or person["status"] == "absent"):
            raise Refused(t("errors.absence_unavailable"))
        pid = person["id"]
        pair = self.active(pid)
        if (pair["id"] if pair else None) != expected_pair:
            raise Refused(t("errors.task_changed"))
        if action == "absence":
            self.run("UPDATE participants SET absent_until=? WHERE id=?", self.next_day(self.now), pid)
        else:
            self.cancel_correction(telegram_id)
        self.set_status(pid, "absent" if action == "absence" else "exited")
        if pair:
            self.close(pair, action, pid)

    def break_pair(self, admin, pair_id, reason, forbid):
        self.admin(admin)
        pair = self.pair(pair_id)
        if not pair or pair["closed"] is not None:
            raise Refused(t("errors.pair_already_closed"))
        self.close(pair, "break", forbid_repeat=forbid)
        self.audit(admin, "break", pair_id, reason, t("admin.repeat_forbidden") if forbid else t("admin.repeat_allowed"))

    def return_from_absence(self, telegram_id):
        person = self.person(telegram_id)
        if self.season()["state"] != "running" or not person or person["status"] != "absent":
            raise Refused(t("errors.return_unavailable"))
        self.resume_participation(person["id"], self.now)

    def resume_participation(self, person_id, joined):
        self.run("UPDATE participants SET absent_until=NULL WHERE id=?", person_id)
        self.set_status(person_id, "inactive")
        self.queue(person_id, joined)

    def disqualify(self, admin, pid, reason, expected_pair):
        self.admin(admin)
        person = self.participant(pid)
        if not person or person["status"] in {"dq", "exited"}:
            raise Refused(t("errors.disqualification_unavailable"))
        pair = self.active(pid)
        if (pair["id"] if pair else None) != expected_pair:
            raise Refused(t("errors.admin_pair_changed"))
        self.set_status(pid, "dq")
        self.cancel_correction(person["telegram_id"])
        if pair:
            self.close(pair, "dq", pid)
        if self.season()["state"] == "running":
            self.run("DELETE FROM roster WHERE season=? AND participant=?", self.id, pid)
            for candidate in self.all("""SELECT id FROM participants WHERE season=? AND admission='approved'
                                         AND status IN ('queued','inactive','absent')""", self.id):
                if self.has_completed(candidate["id"]):
                    self.set_status(candidate["id"], "completed")
        event = self.audit(admin, "disqualify", pid, reason)
        self.enqueue("removed", person["telegram_id"], pid, {}, f"removed:{event}")

    def start_game(self, admin, *, pair_now=True, previous_season=None):
        self.admin(admin)
        if self.season()["state"] != "preparation":
            raise Refused(t("errors.season_already_started"))
        self.run("UPDATE seasons SET state='running' WHERE id=?", self.id)
        for person in self.all("""SELECT u.telegram_id FROM users u LEFT JOIN participants p
                                  ON p.telegram_id=u.telegram_id AND p.season=?
                                  WHERE u.deliverable=1 AND COALESCE(p.status,'inactive') NOT IN ('exited','dq')
                                  AND NOT EXISTS (
                                      SELECT 1 FROM participants old WHERE old.season=? AND
                                      old.telegram_id=u.telegram_id AND old.status IN ('exited','dq'))
                                  ORDER BY u.telegram_id""", self.id, previous_season):
            uid = person["telegram_id"]
            self.enqueue("started", uid, 0, {}, f"started:{self.id}:{uid}")
        for person in self.all("""SELECT id FROM participants WHERE season=? AND admission='approved'
                                  AND status='inactive'""", self.id):
            self.admit(person["id"])
        self.audit(admin, "start_game", 0)
        if pair_now:
            self.scheduled_pairing()
        else:
            self.run("UPDATE seasons SET next_pairing=? WHERE id=?",
                     self.now + self.c.match_interval_minutes * 60, self.id)

    def pause_game(self, admin):
        self.admin(admin)
        season = self.season()
        if season["state"] != "running" or season["paused_at"] is not None:
            raise Refused(t("errors.pause_unavailable"))
        self.advance(activate_queue=False)
        self.run("UPDATE seasons SET paused_at=? WHERE id=?", self.now, self.id)
        self.run("""UPDATE pairs SET paused_at=? WHERE season=? AND closed IS NULL AND paused_at IS NULL""",
                 self.now, self.id)
        self.audit(admin, "pause_game", 0)

    def resume_game(self, admin, paused_at):
        self.admin(admin)
        season = self.season()
        if season["state"] != "running" or season["paused_at"] is None or season["paused_at"] != paused_at:
            raise Refused(t("errors.resume_unavailable"))
        self.run("UPDATE seasons SET paused_at=NULL,next_pairing=next_pairing+? WHERE id=?",
                 self.now - paused_at, self.id)
        self.resume_pairs()
        self.audit(admin, "resume_game", 0)

    def resume_pairs(self, pair_id=None):
        self.run("""UPDATE pairs SET deadline=deadline+?-paused_at,paused_at=NULL
                    WHERE season=? AND closed IS NULL AND paused_at IS NOT NULL AND id=COALESCE(?,id)
                    AND NOT EXISTS (SELECT 1 FROM participants p WHERE p.id IN (pairs.a,pairs.b)
                                    AND p.admission<>'approved')""", self.now, self.id, pair_id)

    def archive_season(self):
        season = self.season()
        participants = []
        for person in self.all("SELECT * FROM participants WHERE season=? ORDER BY id", self.id):
            pid = person["id"]
            participants.append({
                "profile": dict(person),
                "statistics": dict(self.stats(pid)),
                "pair_history": [dict(row) for row in self.assignment_history(pid, -1, 0)],
                "answers": [dict(row) for row in self.all(
                    """SELECT a.pair,a.answered,a.answer=a.correct AS correct,a.penalty
                       FROM assignments a JOIN pairs p ON p.id=a.pair
                       WHERE p.season=? AND a.participant=? ORDER BY a.pair""", self.id, pid)],
            })
        archive = {
            "season": dict(season),
            "archived_at": self.now,
            "participants": participants,
            "ranking": [dict(row) for row in self.rated()],
            "points_ledger": [dict(row) for row in self.all(
                "SELECT l.* FROM ledger l JOIN pairs p ON p.id=l.pair WHERE p.season=? ORDER BY l.pair,l.participant", self.id)],
            "referral_ledger": [dict(row) for row in self.all(
                """SELECT l.* FROM referral_ledger l JOIN pairs p ON p.id=l.pair
                   WHERE p.season=? ORDER BY l.pair,l.invited""", self.id)],
        }
        directory = Path(self.one("PRAGMA database_list")["file"]).parent / "archives"
        suffix = hashlib.sha256(self.id.encode()).hexdigest()[:12]
        path = directory / f"season-{season['sequence']}-{suffix}.json"
        directory.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as file:
            temporary = Path(file.name)
            try:
                json.dump(archive, file, ensure_ascii=False, indent=2)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
                file.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        return path

    def new_season(self, admin):
        self.admin(admin)
        previous = self.season()
        if previous["state"] != "ended":
            raise Refused(t("errors.new_season_unavailable"))
        try:
            archive = self.archive_season()
        except OSError as error:
            raise Refused(t("errors.season_archive_failed")) from error
        old_id = self.id
        new_id = uuid.uuid4().hex
        self.run("INSERT INTO seasons(id,zone,version,series,sequence) VALUES(?,?,?,?,?)",
                 new_id, self.c.zone.key, self.c.version, self.c.id, previous["sequence"] + 1)
        self.run("""INSERT INTO participants(season,telegram_id,name,class,alias,alias_key,description,
                                             description_key,admission,approved_at,moderation_approved)
                    SELECT ?,telegram_id,name,class,alias,alias_key,description,description_key,
                           CASE WHEN admission='pending' THEN 'changes' ELSE admission END,approved_at,moderation_approved
                    FROM participants WHERE season=? AND status NOT IN ('exited','dq')""", new_id, old_id)
        self.audit(admin, "archive_season", previous["sequence"], archive.name)
        self.id = new_id
        self.update_season_settings()
        self.start_game(admin, pair_now=False, previous_season=old_id)
        return archive.name

    def scheduled_pairing(self):
        season = self.season()
        if season["state"] != "running" or season["paused_at"] is not None:
            return []
        if season["next_pairing"] is not None and self.now < season["next_pairing"]:
            return []
        self.run("UPDATE seasons SET next_pairing=? WHERE id=?", self.now + self.c.match_interval_minutes * 60, self.id)
        return self.match()

    def advance(self, *, activate_queue=True):
        season = self.season()
        if season["state"] != "running" or season["paused_at"] is not None:
            return False
        due = self.all("""SELECT * FROM pairs WHERE season=? AND closed IS NULL AND paused_at IS NULL AND deadline<=?
                          ORDER BY deadline,id""", self.id, self.now)
        for pair in due:
            self.close(pair, "expired", happened=pair["deadline"])
        resumed = self.all("""SELECT id,absent_until FROM participants WHERE season=? AND status='absent'
                              AND absent_until<=?""", self.id, self.now)
        for row in resumed:
            self.resume_participation(row["id"], row["absent_until"])
        created = self.activate_queued_pairs() if activate_queue else []
        return bool(resumed or due or created)

    def finish(self, admin):
        self.admin(admin)
        if self.season()["state"] != "running":
            raise Refused(t("errors.finish_unavailable"))
        self.advance(activate_queue=False)
        self.run("DELETE FROM queued_pairs WHERE season=?", self.id)
        for pair in self.all("SELECT * FROM pairs WHERE season=? AND closed IS NULL", self.id):
            self.close(pair, "end")
        ranking = self.rated()
        for row in ranking:
            self.run("INSERT INTO final_ranking VALUES(?,?,?,?,?,?)", self.id, row["participant"],
                     row["alias"], row["balance"], row["place"], row["completed"])
        places = {row["participant"]: row["place"] for row in ranking}
        winners = [row["alias"] for row in ranking if row["place"] == 1]
        completed = [row["alias"] for row in ranking if row["completed"]]
        for person in self.all("SELECT * FROM participants WHERE season=? AND status NOT IN ('exited','dq')", self.id):
            pid = person["id"]
            place = places.get(pid, t("ranking.unranked"))
            lines = [t("notifications.final_summary", balance=self.stats(pid)['balance'], place=place),
                     t("notifications.winners"), *(winners or [t("notifications.no_winners")]),
                     t("notifications.completed"), *(completed or [t("notifications.no_completed")])]
            parts = [lines[0]]
            for line in lines[1:]:
                if len(parts[-1]) + len(line) + 1 <= 1850:
                    parts[-1] += "\n" + line
                else:
                    parts.append(line)
            self.enqueue("final", person["telegram_id"], pid, {"parts": parts}, f"final:{self.id}:{pid}")
            if person["status"] != "completed":
                self.set_status(pid, "ended")
        self.run("UPDATE seasons SET state='ended',next_pairing=NULL,paused_at=NULL WHERE id=?", self.id)
        self.audit(admin, "finish_season", 0)
