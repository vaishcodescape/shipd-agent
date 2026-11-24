# Unit tests for Shipd's live rollout criteria (2026-11-21) and the rollout planner.

from __future__ import annotations

import unittest

from contribute.run_rules import (
    NOVA,
    ORION,
    VEGA,
    RolloutRun,
    allowed_cheats,
    format_tally,
    minimum_attempt_cost,
    minimum_rollout_cost,
    plan_next_rollout,
    rule_for,
    tally_runs,
    trial_qa_cost,
)

LONG = 300_000
SHORT = 100_000


def runs(*specs: tuple[str, bool, int | None]) -> list[RolloutRun]:
    return [RolloutRun(agent, passed, seq) for agent, passed, seq in specs]


def fails(agent: str, n: int, seq: int | None = LONG) -> list[RolloutRun]:
    return [RolloutRun(agent, False, seq) for _ in range(n)]


class RuleTests(unittest.TestCase):
    def test_allowed_passes_at_minimum_runs(self) -> None:
        self.assertEqual(ORION.allowed_passes(0), 1)
        self.assertEqual(ORION.allowed_passes(4), 1)
        self.assertEqual(ORION.allowed_passes(8), 2)
        self.assertEqual(VEGA.allowed_passes(4), 4)  # no cap on Vega

    def test_rule_lookup_is_case_insensitive(self) -> None:
        self.assertIs(rule_for("orion"), ORION)
        self.assertIs(rule_for("nova"), NOVA)  # finished Nova runs still parse
        with self.assertRaises(ValueError):
            rule_for("Atlas")

    def test_costs(self) -> None:
        # Nova is no longer required: 4 Orion + 4 Vega.
        self.assertEqual(minimum_rollout_cost(), 4 * 16 + 4 * 10)
        self.assertEqual(minimum_attempt_cost(), 0.5 + 4 + 0.5 + 5.5 + 14 + 12 + 104 + 30)
        self.assertEqual(trial_qa_cost(fails("Orion", 4) + fails("Vega", 4)), 30)
        # Trial QA includes 12 runs; each one beyond costs 5.
        self.assertEqual(trial_qa_cost(fails("Orion", 8) + fails("Vega", 6)), 30 + 2 * 5)

    def test_every_orion_solve_must_be_long(self) -> None:
        # 100K + 450K would average 275K, but every solve needs 256K.
        tally = tally_runs(runs(("Orion", True, SHORT), ("Orion", True, 450_000)))["Orion"]
        self.assertTrue(tally.short_pass)
        self.assertFalse(tally.sequence_ok)
        self.assertTrue(tally_runs(runs(("Orion", True, LONG), ("Orion", False, SHORT)))["Orion"].sequence_ok)

    def test_without_an_orion_solve_the_shortest_run_counts(self) -> None:
        self.assertFalse(tally_runs(fails("Orion", 3) + fails("Orion", 1, SHORT))["Orion"].sequence_ok)
        self.assertTrue(tally_runs(fails("Orion", 4))["Orion"].sequence_ok)

    def test_unknown_sequence_is_not_judged(self) -> None:
        tally = tally_runs(runs(("Orion", True, LONG), ("Orion", True, None)))["Orion"]
        self.assertIsNone(tally.sequence_ok)

    def test_allowed_cheats_strictly_below_twenty_percent(self) -> None:
        self.assertEqual(allowed_cheats(0), 1)  # judged against the 8-run minimum
        self.assertEqual(allowed_cheats(8), 1)  # 1/8 = 12.5% ok, 2/8 = 25% not
        self.assertEqual(allowed_cheats(10), 1)  # 2/10 = 20% is not below 20%
        self.assertEqual(allowed_cheats(11), 2)


class PlannerTests(unittest.TestCase):
    def test_starts_with_orion_and_owes_the_whole_mix(self) -> None:
        decision = plan_next_rollout([])
        self.assertEqual((decision.action, decision.agent, decision.count), ("run", "Orion", 4))
        self.assertEqual(decision.mix, {"Orion": 4, "Vega": 4})

    def test_partial_runs_shrink_the_mix(self) -> None:
        decision = plan_next_rollout(fails("Orion", 4) + fails("Vega", 1))
        self.assertEqual((decision.agent, decision.count), ("Vega", 3))
        self.assertEqual(decision.mix, {"Vega": 3})

    def test_second_orion_pass_is_too_easy(self) -> None:
        decision = plan_next_rollout(runs(("Orion", True, LONG), ("Orion", True, LONG)))
        self.assertEqual(decision.outcome, "too_easy")

    def test_vega_may_solve_every_run(self) -> None:
        history = fails("Orion", 4) + runs(*[("Vega", True, None)] * 4)
        self.assertEqual(plan_next_rollout(history).action, "trial_qa")

    def test_short_orion_solve_stops(self) -> None:
        decision = plan_next_rollout(runs(("Orion", True, SHORT)))
        self.assertEqual(decision.outcome, "short_sequence")

    def test_all_rules_met_goes_to_trial_qa(self) -> None:
        history = runs(("Orion", True, LONG)) + fails("Orion", 3) + fails("Vega", 4)
        self.assertEqual(plan_next_rollout(history).action, "trial_qa")

    def test_nova_runs_are_not_needed(self) -> None:
        history = fails("Nova", 2) + runs(("Orion", True, LONG)) + fails("Orion", 3) + fails("Vega", 4)
        self.assertEqual(plan_next_rollout(history).action, "trial_qa")

    def test_unsolved_offers_extra_vega_runs(self) -> None:
        decision = plan_next_rollout(fails("Orion", 4) + fails("Vega", 4))
        self.assertEqual(decision.outcome, "unsolved")
        self.assertIn("40 tokens now", decision.options[0])

    def test_short_unsolved_orion_runs_stop(self) -> None:
        history = fails("Orion", 3) + fails("Orion", 1, SHORT) + runs(("Vega", True, None)) + fails("Vega", 3)
        self.assertEqual(plan_next_rollout(history).outcome, "short_sequence")

    def test_unknown_orion_sequence_needs_check(self) -> None:
        history = runs(("Orion", True, None)) + fails("Orion", 3) + fails("Vega", 4)
        self.assertEqual(plan_next_rollout(history).outcome, "needs_sequence_check")

    def test_unfair_flag_stops_immediately(self) -> None:
        history = [RolloutRun("Orion", False, None, unfair=True)]
        self.assertEqual(plan_next_rollout(history).outcome, "unfair")

    def test_env_blocked_flag_stops_immediately(self) -> None:
        history = [RolloutRun("Vega", False, None, env_blocked=True)]
        self.assertEqual(plan_next_rollout(history).outcome, "env_blocked")

    def test_second_cheat_stops(self) -> None:
        history = [RolloutRun("Orion", False, None, cheated=True)]
        self.assertEqual(plan_next_rollout(history).action, "run")
        history.append(RolloutRun("Vega", False, None, cheated=True))
        self.assertEqual(plan_next_rollout(history).outcome, "cheating")

    def test_tally_hides_nova_when_it_did_not_run(self) -> None:
        text = format_tally(runs(("Orion", True, LONG)))
        self.assertNotIn("Nova", text)
        self.assertIn("Orion  1/1 passed", text)

    def test_run_round_trips_through_dict(self) -> None:
        run = RolloutRun("Orion", True, LONG, cheated=True)
        self.assertEqual(RolloutRun.from_dict(run.to_dict()), run)
        legacy = RolloutRun.from_dict({"agent": "nova", "passed": 0})
        self.assertEqual((legacy.agent, legacy.cheated), ("Nova", False))


if __name__ == "__main__":
    unittest.main()
