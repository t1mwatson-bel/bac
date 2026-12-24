import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import bank
import config
import parsers
import stats
from config import DOGON_MULT, FINALIZE_WAIT_SECONDS, MOSCOW_TZ, START_BALANCE, WIN_COEF
from player_suits import PlayerSuits, ALGORITHM, game_seq, trigger_suit

NOW = MOSCOW_TZ.localize(datetime(2026, 12, 24, 15, 0)).timestamp()


def game(n, player="6♦️K♠️", dealer="A♣️", marker="", tag=""):
    text = f"#N{n}. {marker}16({player}) - 24({dealer}) #T40 {tag} (ID: {100000+n})"
    return parsers.parse_game_message(text)


class PlayerSuitsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name)/"player_suits.sqlite3"
        self.lab = PlayerSuits(self.db)
        self.send = Mock(side_effect=range(100, 120))
        self.edit = Mock(return_value=True)

    def put(self, n, player="6♦️K♠️", dealer="A♣️", marker="", at=0, allow=True, tag=""):
        g = game(n, player, dealer, marker, tag)
        return self.lab.observe(n, g, NOW+at, NOW+at, NOW+at, allow)

    def finish(self, n, player, at, marker="✅"):
        self.put(n, player, marker=marker, at=at, allow=False)
        return self.lab.settle(NOW+at+FINALIZE_WAIT_SECONDS)

    def report(self):
        return self.lab.report()

    def test_exact_trigger_only_player_last_card(self):
        self.assertEqual(trigger_suit(game(10, "6♥️K♠️", "A♦️", tag="#R")), "♠️")
        self.assertEqual(trigger_suit(game(10, "6♠️7♥️", "", "✅")), "♥️")
        self.assertEqual(trigger_suit(game(10, "6♠️7♥️", "", "🔰")), "♥️")
        for p in ("6♠️K♦️", "6♥️K♣️"):
            self.assertIsNone(trigger_suit(game(10, p, "A♥️", "✅")))
        self.assertIsNone(trigger_suit(game(10, "6♦️K♠️", "", "")))

    def test_early_send_no_wait_dedup_restart(self):
        self.assertTrue(self.put(100))
        self.assertTrue(self.lab.deliver_one(self.send, self.edit, NOW))
        msg = self.send.call_args.args[0]
        self.assertIn("#N101", msg)
        self.assertIn("Д0", msg)
        self.assertIn(ALGORITHM, msg)
        self.assertNotIn("#N100", msg)
        self.assertNotIn("K♠️", msg)
        self.assertFalse(self.put(100, marker="✅", at=5))
        self.lab = PlayerSuits(self.db)
        self.assertFalse(self.put(100, marker="✅", at=6))
        self.assertFalse(self.lab.deliver_one(self.send, self.edit, NOW+6))
        self.send.assert_called_once()
        self.assertEqual(len(self.report()[0]), 1)

    def test_win_d2_and_bank(self):
        self.put(100)
        self.lab.deliver_one(self.send, self.edit, NOW)
        for n, at in [(101, 120), (102, 240)]:
            self.finish(n, "6♦️K♣️", at)
            self.lab.deliver_one(self.send, self.edit, NOW+at+30)
            self.lab.deliver_one(self.send, self.edit, NOW+at+31)
        self.send.assert_called_once()
        self.assertIn("Д2 ⏳", self.edit.call_args.args[1])
        self.assertEqual(self.edit.call_args.args[0], 100)
        self.finish(103, "6♠️K♦️", 360)
        self.lab.deliver_one(self.send, self.edit, NOW+390)
        series, bank_state, staked = self.report()
        self.assertEqual((series[0]["status"], series[0]["dogon"]), ("win", 2))
        # The same initial card receives every revision of the series.
        while self.lab.deliver_one(self.send, self.edit, NOW+391):
            pass
        self.assertGreaterEqual(self.edit.call_count, 3)
        self.assertIn("✅", self.edit.call_args.args[1])
        self.assertIn("Д2 ✅", self.edit.call_args.args[1])
        self.assertIn("Итог серии", self.edit.call_args.args[1])
        bets = series[0]["bets"]
        self.assertEqual(staked, sum(bets))
        self.assertAlmostEqual(bank_state["balance"], START_BALANCE-bets[0]-bets[1]+bets[2]*(WIN_COEF-1), places=2)

    def test_real_example_d1_hit_edits_initial_card_even_if_d1_notice_skipped(self):
        # #N485 missed, #N486 already started before 485 finalization.
        self.put(484)
        self.lab.deliver_one(self.send, self.edit, NOW)
        self.put(485, "6♥️K♦️", marker="✅", at=120, allow=False)
        self.put(486, "6♥️7♠️8♣️", dealer="", at=140, allow=False)
        self.lab.settle(NOW+150)
        self.assertTrue(self.lab.deliver_one(self.send, self.edit, NOW+150))
        mid, msg = self.edit.call_args.args
        self.assertEqual(mid, 100)
        self.assertIn("Д0 ❌ · Д1 ⏳", msg)
        self.assertNotIn("Итог серии", msg)
        self.send.assert_called_once()
        # Simulate the old version's already-edited D0 card. The migration
        # requires no database reset; the next delivery revises the same card.
        with self.lab.db() as db:
            db.execute("UPDATE attempts SET edited=1 WHERE dogon=0")
        self.lab = PlayerSuits(self.db)
        self.put(486, "6♥️7♠️8♣️", dealer="", marker="✅", tag="#O", at=240, allow=False)
        self.lab.settle(NOW+270)
        self.assertTrue(self.lab.deliver_one(self.send, self.edit, NOW+270))
        mid, msg = self.edit.call_args.args
        self.assertEqual(mid, 100)
        self.assertIn("#N485 → #N486", msg)
        self.assertIn("♠️✅", msg)
        self.assertIn("Д0 ❌ · Д1 ✅", msg)
        self.assertIn("Итог серии: +31.00 ед.", msg)
        series, state, staked = self.report()
        self.assertEqual((series[0]["status"], series[0]["dogon"]), ("win", 1))
        self.assertEqual(state["balance"], START_BALANCE+31)
        self.assertEqual(staked, 185)
        self.assertFalse(self.lab.deliver_one(self.send, self.edit, NOW+271))

    def test_duplicate_example_d1_reuses_initial_card_and_survives_restart(self):
        self.put(522, "6♦️K♥️")
        self.lab.deliver_one(self.send, self.edit, NOW)
        self.finish(523, "6♦️K♣️", 120)
        self.assertTrue(self.lab.deliver_one(self.send, self.edit, NOW+150))
        mid, msg = self.edit.call_args.args
        self.assertEqual(mid, 100)
        self.assertIn("#N523 → #N524", msg)
        self.assertIn("Д0 ❌ · Д1 ⏳", msg)
        self.send.assert_called_once()
        self.lab = PlayerSuits(self.db)
        self.assertFalse(self.lab.deliver_one(self.send, self.edit, NOW+151))
        self.finish(524, "6♥️K♦️", 240)
        self.assertTrue(self.lab.deliver_one(self.send, self.edit, NOW+270))
        self.assertEqual(self.edit.call_args.args[0], 100)
        self.assertIn("Д1 ✅", self.edit.call_args.args[1])
        self.assertFalse(self.lab.deliver_one(self.send, self.edit, NOW+271))
        self.send.assert_called_once()

    def test_upgrade_ignores_existing_duplicate_card(self):
        self.put(522, "6♦️K♥️")
        self.lab.deliver_one(self.send, self.edit, NOW)
        self.finish(523, "6♦️K♣️", 120)
        with self.lab.db() as db:
            db.execute("UPDATE attempts SET message_id=101,notified=1 WHERE dogon=1")
            db.execute("UPDATE attempts SET edited=11")
        self.lab = PlayerSuits(self.db)
        self.assertFalse(self.lab.deliver_one(self.send, self.edit, NOW+151))
        self.finish(524, "6♥️K♦️", 240)
        self.assertTrue(self.lab.deliver_one(self.send, self.edit, NOW+270))
        self.edit.assert_called_once()
        self.assertEqual(self.edit.call_args.args[0], 100)
        self.assertFalse(self.lab.deliver_one(self.send, self.edit, NOW+271))
        self.send.assert_called_once()

    def test_first_available_followup_card_when_d0_was_not_sent(self):
        self.put(522, "6♦️K♥️")
        self.finish(523, "6♦️K♣️", 120)
        self.assertTrue(self.lab.deliver_one(self.send, self.edit, NOW+150))
        self.assertIn("Д0 ❌ · Д1 ⏳", self.send.call_args.args[0])
        self.assertFalse(self.lab.deliver_one(self.send, self.edit, NOW+151))
        self.finish(524, "6♥️K♦️", 240)
        self.assertTrue(self.lab.deliver_one(self.send, self.edit, NOW+270))
        self.assertIn("Д1 ✅", self.edit.call_args.args[1])
        self.assertEqual(self.edit.call_args.args[0], 100)
        self.send.assert_called_once()

    def test_three_misses_no_d3(self):
        self.put(100)
        for i in range(1, 4):
            self.finish(100+i, "6♥️K♦️", i*120)
        series, state, staked = self.report()
        self.assertEqual((series[0]["status"], series[0]["dogon"]), ("lose", 2))
        self.assertAlmostEqual(state["balance"], START_BALANCE-staked, places=2)
        with self.lab.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 3)

    def test_result_only_after_final_and_correction(self):
        self.put(100)
        self.put(101, "6♠️7♦️", at=100, allow=False)
        self.assertEqual(self.lab.settle(NOW+140), 0)
        self.put(101, "6♠️7♦️", marker="✅", at=150, allow=False)
        self.put(101, "6♥️7♦️", marker="✅", at=160, allow=False)
        self.assertEqual(self.lab.settle(NOW+179), 0)
        self.assertEqual(self.lab.settle(NOW+180), 1)
        self.assertEqual(self.report()[0][0]["status"], "pending")
        self.assertEqual(self.report()[1]["balance"], START_BALANCE-50)

    def test_overlap_each_trigger_independent(self):
        self.put(100, "6♦️K♠️")
        self.put(101, "6♦️K♥️", marker="✅", at=120)
        self.lab.settle(NOW+150)
        self.assertEqual(len(self.report()[0]), 2)
        self.finish(102, "6♠️K♥️", 240)
        self.assertEqual([x["status"] for x in self.report()[0]], ["win", "win"])

    def test_sleep_stale_or_already_started_do_not_publish(self):
        self.assertFalse(self.put(100, allow=False))
        self.assertFalse(self.lab.observe(101, game(101), NOW, NOW, NOW+121))
        self.assertTrue(self.put(102, at=240))
        self.put(103, at=360, allow=False)
        self.assertFalse(self.lab.deliver_one(self.send, self.edit, NOW+360))
        self.send.assert_not_called()

    def test_retry_notified_and_no_duplicate_settlement(self):
        self.put(100)
        send = Mock(side_effect=[None, 5])
        self.lab.deliver_one(send, self.edit, NOW)
        self.lab.deliver_one(send, self.edit, NOW+2)
        self.assertFalse(self.lab.deliver_one(send, self.edit, NOW+3))
        self.finish(101, "6♠️K♣️", 120)
        state = self.report()[1]["balance"]
        self.lab = PlayerSuits(self.db)
        self.lab.settle(NOW+200)
        self.assertEqual(self.report()[1]["balance"], state)
        self.assertTrue(self.lab.deliver_one(send, self.edit, NOW+200))
        self.assertFalse(self.lab.deliver_one(send, self.edit, NOW+201))

    def test_old_bank_untouched_and_web_separate(self):
        old = Path(self.tmp.name)/"bank_bas.json"
        old.write_text('{"balance": 77777}', encoding="utf-8")
        with patch.object(bank, "BANK_FILE", str(old)):
            self.put(100)
            self.finish(101, "6♠️K♦️", 120)
            rows, state, staked = self.report()
            html = Path(self.tmp.name)/"stats_player_suits.html"
            stats.generate_html_for_algorithm(ALGORITHM, rows, state, html,
                                              virtual=True, total_staked_override=staked)
            self.assertEqual(old.read_text(), '{"balance": 77777}')
            page = html.read_text()
            self.assertIn("Виртуальный учёт", page)
            self.assertIn("Bas_v2.1", page)
            self.assertNotIn("#N100", page)
        original = game(50, "6♦️K♣️10♥️", "", "✅")
        self.assertEqual(parsers.get_last_card_prediction(original, 720)["target_number"], 53)

    def test_bot_entrypoint_routes_live_edit_and_legacy(self):
        # No network or writes to old files: use the real Telegram parser, mock I/O.
        with patch.object(config, "BOT_TOKEN", "dummy"), \
             patch.object(config, "CHANNEL_PROGNOZ", "-1"), \
             patch.object(config, "CHANNEL_STATS", "-2"):
            import bot
        update = dict(update_id=123, edited_channel_post=dict(
            chat={"id": -2}, text=game(100)["raw_text"], date=NOW, edit_date=NOW))
        with patch.object(bot, "player_lab", self.lab), patch.object(bot, "sleeping", False), \
             patch.object(bot, "is_sleep_time", return_value=False), \
             patch.object(bot.time, "time", return_value=NOW), \
             patch.object(bot.telegram_api, "get_updates", return_value=[update]), \
             patch.object(bot.telegram_api, "save_offset"), \
             patch.object(bot.telegram_api, "is_stats_channel", return_value=True), \
             patch.object(bot, "try_send_prediction") as old_send, \
             patch.object(bot, "pending_games", {}), patch.object(bot, "games_cache", {}):
            self.assertEqual(bot.process_telegram_updates(0), 124)
            old_send.assert_called_once_with(100)
            # Old game finalization doesn't see a dealer-only in-progress message.
            self.assertEqual(bot.pending_games, {})
            self.assertEqual(self.report()[0][0]["status"], "pending")
            self.assertTrue(self.lab.deliver_one(self.send, self.edit, NOW))
            self.assertIn("#N101", self.send.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
