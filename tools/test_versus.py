import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from tools import versus


class SimulatedClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        if self.now > 5:
            raise AssertionError("the simulated match failed to finish")
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ScriptedEngine:
    def __init__(self, name, clock, cold_clear_ready):
        self.name = name
        self.clock = clock
        self.cold_clear_ready = cold_clear_ready
        self.requested = False
        self.info = {}

    def send(self, message):
        if message["type"] == "suggest":
            if self.requested:
                raise AssertionError("duplicate suggestion request")
            self.requested = True

    def poll(self):
        if not self.requested:
            return None
        self.requested = False
        ready = self.name != "cold-clear-2" or self.clock.now >= self.cold_clear_ready
        return {"type": "suggestion", "moves": [{"player": self.name}] if ready else []}

    def close(self):
        pass


class ScriptedRules:
    def __init__(self, lock_frames):
        self.lock_frames = lock_frames
        self.planned = []

    def call(self, board, pieces, move=None):
        if move is None:
            return {"legal": True}
        player = move["player"]
        self.planned.append(player)
        return {
            "board": board,
            "lines": 1,
            "attack": 0,
            "death": player == "hikari",
            "consumed": 1,
            "frames": self.lock_frames,
        }


class VersusTimingTests(unittest.TestCase):
    def run_match(self, lock_frames=90, cold_clear_ready=0, seconds=1, **options):
        clock = SimulatedClock()
        rules = ScriptedRules(lock_frames)
        args = argparse.Namespace(countdown=0, seconds=seconds, main=None, **options)
        players = ["hikari", "cold-clear-2"]
        commands = {name: [name] for name in players}

        def engine(command, log):
            return ScriptedEngine(command[0], clock, cold_clear_ready)

        with patch.object(versus, "Engine", engine), patch.object(versus, "time", clock):
            result = versus.game(args, 0, 2, players, commands, rules, None)
        return result, rules

    def test_finite_game_keeps_the_same_gameplay_duration_at_high_speed(self):
        for options, speed in (({}, 1), ({"speed": 4}, 4)):
            with self.subTest(speed=speed):
                result, _ = self.run_match(**options)
                self.assertEqual(result["reason"], "time_limit")
                self.assertIsNone(result["winner"])
                self.assertEqual(result["seconds"], 1)
                self.assertAlmostEqual(result["wall_seconds"], 59 / 60 / speed)

    def test_unlimited_game_runs_past_the_old_limit_to_top_out(self):
        result, _ = self.run_match(speed=4, seconds=None)
        self.assertEqual(result["reason"], "top_out")
        self.assertEqual(result["winner"], "cold-clear-2")
        self.assertGreater(result["seconds"], 1)
        self.assertAlmostEqual(result["wall_seconds"], (result["seconds"] * 60 - 1) / 240)

    def test_cold_clear_retry_timeout_uses_wall_clock_at_high_speed(self):
        # A response after one wall second is valid despite 240 simulated frames.
        result, rules = self.run_match(
            speed=4, seconds=None, lock_frames=300, cold_clear_ready=1
        )
        self.assertEqual(result["reason"], "top_out")
        self.assertIn("cold-clear-2", rules.planned)

    def test_persistent_empty_suggestion_still_times_out(self):
        with self.assertRaisesRegex(RuntimeError, "no playable suggestion"):
            self.run_match(speed=4, seconds=None, lock_frames=900, cold_clear_ready=10)


class VersusParallelTests(unittest.TestCase):
    class MatchRules:
        def __init__(self, binary):
            self.closed = False

        def close(self):
            self.closed = True

    @contextmanager
    def mock_arena(self, record_game):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            binary = directory / "test-executable"
            binary.touch()
            output = directory / "matches"
            argv = [
                "versus.py", "--hikari", str(binary), "--cold-clear", str(binary),
                "--rules", str(binary), "--output", str(output), "--games", "2",
                "--seed", "8",
            ]
            with patch.object(versus, "Rules", self.MatchRules), patch.object(
                versus, "game", record_game
            ), patch.object(sys, "argv", argv), patch("builtins.print"):
                yield output

    def test_parallel_games_keep_separate_rules_and_swap_sides(self):
        barrier = Barrier(2, timeout=5)
        active_rules = []

        def record_game(args, number, seed, order, commands, rules, out, **_):
            active_rules.append(rules)
            barrier.wait()
            return {"game": number, "seed": seed, "order": order, "winner": None, "events": []}

        with self.mock_arena(record_game) as output:
            versus.main()
            results = json.loads((output / "summary.json").read_text())["results"]
            manifest = json.loads((output / "manifest.json").read_text())

        self.assertEqual(manifest["speed"], 1)
        self.assertIsNone(manifest["seconds"])
        self.assertEqual(manifest["jobs"], 6)
        self.assertEqual(len(active_rules), 2)
        self.assertIsNot(active_rules[0], active_rules[1])
        self.assertTrue(all(rules.closed for rules in active_rules))
        self.assertEqual(
            [(game["seed"], game["order"]) for game in results],
            [(8, ["hikari", "cold-clear-2"]), (8, ["cold-clear-2", "hikari"])],
        )

if __name__ == "__main__":
    unittest.main()
