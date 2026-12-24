"""Independent, virtual-only experiment. The legacy bot's files are not used."""
import json
import logging
import sqlite3
import time
from contextlib import contextmanager, closing
from datetime import datetime, timedelta
from pathlib import Path

import parsers
from config import (
    MOSCOW_TZ, GAME_CYCLE, CLEANUP_HOUR, CLEANUP_MINUTE,
    FINALIZE_WAIT_SECONDS, START_BALANCE, WIN_COEF, DOGON_MULT,
)
from bank import get_first_bet  # pure calculation; never read/write the old bank

ALGORITHM = "Bas_v2.1"
DB_FILE = "player_suits.sqlite3"
STATS_FILE = "stats_player_suits.html"
MAX_DOGON = 2
FRESH_SECONDS = 120
TTL = 48 * 3600
log = logging.getLogger(__name__)


def game_seq(number, post_time):
    """Daily numbering repeats after GAME_CYCLE; use the original post date."""
    local = datetime.fromtimestamp(post_time, MOSCOW_TZ)
    day = (local - timedelta(hours=CLEANUP_HOUR, minutes=CLEANUP_MINUTE)).date()
    return day.toordinal() * GAME_CYCLE + number - 1


def number(seq):
    return seq % GAME_CYCLE + 1


def trigger_suit(game):
    cards = game.get("player_cards") or []
    if not cards:
        return None
    if not (game.get("dealer_cards") or is_finished(game)):
        return None
    suit = parsers.normalize_suit(cards[-1].get("suit"))
    return suit if suit in ("♠️", "♥️") else None


def is_finished(game):
    raw = game.get("raw_text", "")
    return "✅" in raw or "🔰" in raw


class PlayerSuits:
    def __init__(self, path=DB_FILE):
        self.path = str(Path(path).resolve())
        with self.db() as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS games (
                seq INTEGER PRIMARY KEY, game_id TEXT, cards TEXT NOT NULL,
                first_finish REAL, finalized INTEGER NOT NULL DEFAULT 0,
                seen REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS series (
                id INTEGER PRIMARY KEY, trigger_seq INTEGER NOT NULL UNIQUE,
                trigger_id TEXT UNIQUE, suit TEXT NOT NULL, created REAL NOT NULL,
                base REAL NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                dogon INTEGER NOT NULL DEFAULT 0, closed REAL
            );
            CREATE TABLE IF NOT EXISTS attempts (
                series_id INTEGER NOT NULL REFERENCES series(id),
                dogon INTEGER NOT NULL, seq INTEGER NOT NULL,
                stake REAL NOT NULL, created REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', pnl REAL NOT NULL DEFAULT 0,
                settled REAL, message_id INTEGER, notified INTEGER NOT NULL DEFAULT 0,
                edited INTEGER NOT NULL DEFAULT 0, edit_tries INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(series_id, dogon)
            );
            CREATE INDEX IF NOT EXISTS attempt_state ON attempts(status, seq);
            CREATE INDEX IF NOT EXISTS series_state ON series(status, created);
            """)

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    @staticmethod
    def balance(db):
        pnl = db.execute("SELECT COALESCE(SUM(pnl),0) FROM attempts").fetchone()[0]
        return round(START_BALANCE + pnl, 2)

    @staticmethod
    def _add_attempt(db, series_id, trigger_seq, base, dogon, now):
        stake = round(base * DOGON_MULT ** dogon, 2)
        db.execute("""INSERT INTO attempts(series_id,dogon,seq,stake,created)
                      VALUES(?,?,?,?,?)""",
                   (series_id, dogon, trigger_seq + dogon + 1, stake, now))

    def observe(self, game_number, game, post_time, event_time=None,
                now=None, allow_trigger=True):
        """Accept both initial posts and edits; trigger early, settle only finals."""
        now = time.time() if now is None else now
        event_time = post_time if event_time is None else event_time
        if not (1 <= game_number <= GAME_CYCLE):
            return False
        seq = game_seq(game_number, post_time)
        fresh = -30 <= now - event_time <= FRESH_SECONDS
        cards = [parsers.card_to_text(c) for c in (game or {}).get("player_cards", [])]
        game_id = (game or {}).get("game_id")
        finished = bool(game and is_finished(game))
        suit = trigger_suit(game) if game else None
        with self.db() as db:
            last = db.execute("SELECT MAX(seq) FROM games").fetchone()[0]
            prev = db.execute("SELECT * FROM games WHERE seq=?", (seq,)).fetchone()
            # Do not let a conflicting identifier overwrite an existing game.
            if prev and prev["game_id"] and game_id and prev["game_id"] != game_id:
                return False
            if prev is None:
                db.execute("INSERT INTO games(seq,game_id,cards,first_finish,seen) VALUES(?,?,?,?,?)",
                           (seq, game_id, json.dumps(cards), now if finished else None, now))
            elif not prev["finalized"] and game:
                # A non-final correction must not be interpreted as a final result.
                first_finish = (prev["first_finish"] if prev["first_finish"] is not None
                                else now) if finished else None
                db.execute("""UPDATE games SET game_id=COALESCE(game_id,?),cards=?,
                              first_finish=?,seen=? WHERE seq=?""",
                           (game_id, json.dumps(cards), first_finish, now, seq))
            if not (allow_trigger and fresh and suit and (last is None or seq >= last)):
                return False
            # One independent series per source game, regardless of edits or restart.
            base = get_first_bet(self.balance(db))
            cur = db.execute("""INSERT OR IGNORE INTO series(trigger_seq,trigger_id,suit,created,base)
                                 VALUES(?,?,?,?,?)""", (seq, game_id, suit, now, base))
            if not cur.rowcount:
                return False
            self._add_attempt(db, cur.lastrowid, seq, base, 0, now)
            return True

    def settle(self, now=None):
        """Finalization and result checks are separate from prompt generation."""
        now = time.time() if now is None else now
        changed = 0
        with self.db() as db:
            db.execute("""UPDATE games SET finalized=1
                          WHERE first_finish IS NOT NULL AND first_finish<=?
                          AND cards!='[]'""", (now - FINALIZE_WAIT_SECONDS,))
            # Several overlapping predictions may settle on the same game.
            # Repeat to catch already-finalized follow-up games in order.
            for _ in range(MAX_DOGON + 1):
                rows = db.execute("""SELECT a.*,s.suit,s.base,s.trigger_seq,g.cards
                    FROM attempts a JOIN series s ON s.id=a.series_id
                    JOIN games g ON g.seq=a.seq
                    WHERE a.status='pending' AND s.status='pending' AND g.finalized=1
                    ORDER BY a.seq,a.series_id""").fetchall()
                if not rows:
                    break
                for a in rows:
                    found = any(c.endswith(a["suit"]) for c in json.loads(a["cards"]))
                    status = "win" if found else "lose"
                    pnl = round(a["stake"] * (WIN_COEF - 1), 2) if found else -a["stake"]
                    db.execute("""UPDATE attempts SET status=?,pnl=?,settled=?
                                  WHERE series_id=? AND dogon=?""",
                               (status, pnl, now, a["series_id"], a["dogon"]))
                    if found or a["dogon"] == MAX_DOGON:
                        db.execute("UPDATE series SET status=?,dogon=?,closed=? WHERE id=?",
                                   (status, a["dogon"], now, a["series_id"]))
                    else:
                        step = a["dogon"] + 1
                        db.execute("UPDATE series SET dogon=? WHERE id=?", (step, a["series_id"]))
                        self._add_attempt(db, a["series_id"], a["trigger_seq"], a["base"], step, now)
                    changed += 1
            expired = db.execute("""UPDATE series SET status='expired',closed=?
                                    WHERE status='pending' AND created<?""",
                                 (now, now - TTL)).rowcount
            db.execute("""UPDATE attempts SET status='expired',settled=?
                          WHERE status='pending' AND series_id IN
                          (SELECT id FROM series WHERE status='expired')""", (now,))
            db.execute("DELETE FROM games WHERE seen<?", (now - TTL - 3600,))
        return changed + expired

    @staticmethod
    def message(row, result=False):
        mark = {"win": "✅", "lose": "❌", "expired": "⚪️"}.get(row["status"], "") if result else ""
        return (f"🎯 Игра: <b>#N{number(row['seq'])}</b> {row['suit']}{mark}\n"
                f"💰 Виртуальная ставка: <b>{row['stake']:.0f}</b> (Д{row['dogon']})\n"
                f"🧠 Алгоритм: <b>{ALGORITHM}</b>\n"
                "🧪 Тестовый учёт" + (f"\nРезультат: {row['pnl']:+.2f} ед." if result and row["status"] in ("win", "lose") else ""))

    @staticmethod
    def series_message(row, steps):
        """A losing intermediate attempt is not a losing series."""
        first, current = steps[0], steps[-1]
        target = f"#N{number(first['seq'])}"
        if first["seq"] != current["seq"]:
            target += f" → #N{number(current['seq'])}"
        marks = {"win": "✅", "lose": "❌", "expired": "⚪️", "pending": "⏳"}
        series_status = row["series_status"]
        mark = marks[series_status]
        overview = " · ".join(f"Д{x['dogon']} {marks[x['status']]}" for x in steps)
        pnl = sum(x["pnl"] for x in steps)
        label = "Промежуточный результат" if series_status == "pending" else "Итог серии"
        return (f"🎯 Игра: <b>{target}</b> {row['suit']}{mark}\n"
                f"💰 Виртуальная ставка: <b>{current['stake']:.0f}</b> (Д{current['dogon']})\n"
                f"🧠 Алгоритм: <b>{ALGORITHM}</b>\n"
                f"🧪 Тестовый учёт\n{overview}\n{label}: {pnl:+.2f} ед.")

    def deliver_one(self, send, edit, now=None):
        """Publish at most one card per series; edit it for every later step.

        Existing databases may have multiple message IDs per series. The
        earliest published step is canonical; never publish or refresh the
        duplicate follow-up cards. All attempts remain in the virtual ledger.
        """
        now = time.time() if now is None else now
        with self.db() as db:
            latest = db.execute("SELECT MAX(seq) FROM games").fetchone()[0]
            db.execute("""UPDATE attempts SET notified=1 WHERE notified=0
                          AND (status!='pending' OR created<? OR seq<=?)""",
                       (now - FRESH_SECONDS, latest if latest is not None else -1))
            # A follow-up is displayed by editing the series' first card,
            # even if it is still early enough to send a separate message.
            db.execute("""UPDATE attempts SET notified=1 WHERE notified=0
                          AND EXISTS (SELECT 1 FROM attempts published
                             WHERE published.series_id=attempts.series_id
                             AND published.message_id IS NOT NULL)""")
            row = db.execute("""SELECT a.*,s.suit,s.status AS series_status
                    FROM attempts a JOIN series s ON s.id=a.series_id
                    WHERE a.status='pending' AND a.notified=0
                    AND NOT EXISTS (SELECT 1 FROM attempts published
                        WHERE published.series_id=a.series_id
                        AND published.message_id IS NOT NULL)
                    ORDER BY a.created,a.series_id LIMIT 1""").fetchone()
            editing = False
            steps = []
            if row is None:
                # The series version advances even when a follow-up Telegram
                # notification was skipped because its game already started.
                row = db.execute("""WITH revisions AS (
                       SELECT series_id, 10+COUNT(*) AS version FROM attempts
                       WHERE status!='pending' GROUP BY series_id
                    )
                    SELECT a.*,s.suit,s.status AS series_status,r.version
                    FROM attempts a JOIN series s ON s.id=a.series_id
                    JOIN revisions r ON r.series_id=a.series_id
                    WHERE a.message_id IS NOT NULL AND a.edited<r.version
                    AND a.dogon=(SELECT MIN(published.dogon) FROM attempts published
                        WHERE published.series_id=a.series_id
                        AND published.message_id IS NOT NULL)
                    ORDER BY s.created,a.dogon LIMIT 1""").fetchone()
                editing = True
            if row is not None and (editing or row["dogon"] > 0):
                steps = db.execute("SELECT * FROM attempts WHERE series_id=? ORDER BY dogon",
                                   (row["series_id"],)).fetchall()
        if row is None:
            return False
        if editing:
            ok = edit(row["message_id"], self.series_message(row, steps))
            with self.db() as db:
                if ok:
                    db.execute("""UPDATE attempts SET edited=?,edit_tries=0
                                  WHERE series_id=? AND dogon=?""",
                               (row["version"], row["series_id"], row["dogon"]))
                elif row["edit_tries"] >= 4:
                    db.execute("""UPDATE attempts SET edited=?,edit_tries=0
                                  WHERE series_id=? AND dogon=?""",
                               (row["version"], row["series_id"], row["dogon"]))
                    log.warning("Bas_v2.1: результат сохранён, но сообщение не отредактировано")
                else:
                    db.execute("""UPDATE attempts SET edit_tries=edit_tries+1
                                  WHERE series_id=? AND dogon=?""",
                               (row["series_id"], row["dogon"]))
        else:
            # If D0 never reached Telegram, the first available follow-up
            # becomes the canonical card and includes the prior result.
            mid = send(self.series_message(row, steps) if steps else self.message(row))
            if mid:
                version = 10 + sum(x["status"] != "pending" for x in steps) if steps else 0
                with self.db() as db:
                    db.execute("""UPDATE attempts SET notified=1,message_id=?,edited=?
                                  WHERE series_id=? AND dogon=?""",
                               (mid, version, row["series_id"], row["dogon"]))
        return True

    def worker(self, stop, send, edit):
        while not stop.is_set():
            try:
                work = self.deliver_one(send, edit)
                stop.wait(3.2 if work else 1)
            except Exception:
                log.exception("Ошибка отправки Bas_v2.1")
                stop.wait(5)

    def report(self):
        """Existing web template receives separate virtual results and account."""
        def stamp(t):
            return datetime.fromtimestamp(t, MOSCOW_TZ).isoformat()
        with self.db() as db:
            series = db.execute("SELECT * FROM series ORDER BY id").fetchall()
            history = []
            balance = START_BALANCE
            staked = 0
            attempts = db.execute("SELECT * FROM attempts ORDER BY settled,series_id,dogon").fetchall()
            for a in attempts:
                if a["status"] in ("win", "lose"):
                    staked += a["stake"]
                    balance = round(balance + a["pnl"], 2)
                    history.append({"time": stamp(a["settled"]), "balance_after": balance})
            predictions = []
            for s in series:
                predictions.append(dict(
                    algorithm=ALGORITHM, status=s["status"], target_number=number(s["trigger_seq"]+1),
                    predicted_suit=s["suit"], created_at=stamp(s["created"]),
                    dogon=s["dogon"] if s["status"] != "pending" else None,
                    bet_amount=s["base"], bets=[round(s["base"]*DOGON_MULT**d,2)
                                                 for d in range(MAX_DOGON+1)]))
        return predictions, dict(balance=balance,start_balance=START_BALANCE,
                                 history=history,current_bet=get_first_bet(balance),
                                 step=0), staked
