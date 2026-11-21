# Unit tests for the Olympus 17/11 rollout rules and the rollout planner.

from __future__ import annotations

import unittest

from contribute.run_rules import (
    NOVA,
    ORION,
    RolloutRun,
    allowed_cheats,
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


def fails(agent: str, n: int) -> list[RolloutRun]:
    return [RolloutRun(agent, False, None) for _ in range(n)]


class RuleTests(unittest.TestCase):
    def test_allowed_passes_at_minimum_runs(self) -> None:
        self.assertEqual(NOVA.allowed_passes(0), 1)
        self.assertEqual(NOVA.allowed_passes(4), 1)
        self.assertEqual(ORION.allowed_passes(8), 2)

    def test_rule_lookup_is_case_insensitive(self) -> None:
        self.assertIs(rule_for("orion"), ORION)
        with self.assertRaises(ValueError):
            rule_for("Atlas")

    def test_costs(self) -> None:
        self.assertEqual(minimum_rollout_cost(), 4 * 8 + 4 * 16 + 4 * 10)
        self.assertEqual(minimum_attempt_cost(), 4 + 0.5 + 12 + 12 + 136 + 30)
        extra = fails("Nova", 4) + fails("Orion", 6) + fails("Vega", 4)
        self.assertEqual(trial_qa_cost(extra), 30 + 2 * 5)

    def test_orion_sequence_bar_is_an_average(self) -> None:
        # 100K + 450K averages 275K: clears the 256K bar although one solve is short.
        tally = tally_runs(runs(("Orion", True, SHORT), ("Orion", True, 450_000)))["Orion"]
        self.assertEqual(tally.passes, 2)
        self.assertEqual(tally.avg_pass_sequence, 275_000)
        self.assertTrue(tally.sequence_ok)
        short = tally_runs(runs(("Orion", True, SHORT), ("Orion", True, LONG)))["Orion"]
        self.assertFalse(short.sequence_ok)

    def test_unknown_sequence_is_not_judged(self) -> None:
        tally = tally_runs(runs(("Orion", True, LONG), ("Orion", True, None)))["Orion"]
        self.assertIsNone(tally.sequence_ok)

    def test_allowed_cheats_strictly_below_twenty_percent(self) -> None:
        self.assertEqual(allowed_cheats(0), 2)  # judged against the 12-run minimum
        self.assertEqual(allowed_cheats(12), 2)  # 2/12 = 16.7% ok, 3/12 = 25% not
        self.assertEqual(allowed_cheats(15), 2)  # 3/15 = 20% is not below 20%
        self.assertEqual(allowed_cheats(16), 3)


class PlannerTests(unittest.TestCase):
    def test_starts_with_one_nova(self) -> None:
        decision = plan_next_rollout([])
        self.assertEqual((decision.action, decision.agent), ("run", "Nova"))

    def test_first_nova_pass_stops(self) -> None:
        decision = plan_next_rollout(runs(("Nova", True, None)))
        self.assertEqual((decision.action, decision.outcome), ("stop", "too_easy"))

    def test_orion_follows_first_nova(self) -> None:
        decision = plan_next_rollout(fails("Nova", 1))
        self.assertEqual((decision.agent, decision.count), ("Orion", 4))
        decision = plan_next_rollout(fails("Nova", 1) + fails("Orion", 1))
        self.assertEqual((decision.agent, decision.count), ("Orion", 3))

    def test_second_orion_pass_is_too_easy(self) -> None:
        history = fails("Nova", 1) + runs(("Orion", True, LONG), ("Orion", True, LONG))
        decision = plan_next_rollout(history)
        self.assertEqual(decision.outcome, "too_easy")

    def test_short_orion_pass_stops(self) -> None:
        history = fails("Nova", 1) + runs(("Orion", True, SHORT))
        decision = plan_next_rollout(history)
        self.assertEqual(decision.outcome, "short_sequence")

    def test_remaining_order_nova_then_vega(self) -> None:
        history = fails("Nova", 1) + runs(("Orion", True, LONG)) + fails("Orion", 3)
        self.assertEqual(plan_next_rollout(history).agent, "Nova")
        history += fails("Nova", 3)
        self.assertEqual(plan_next_rollout(history).agent, "Vega")

    def test_second_vega_pass_stops(self) -> None:
        history = (
            fails("Nova", 4)
            + runs(("Orion", True, LONG))
            + fails("Orion", 3)
            + runs(("Vega", True, None), ("Vega", True, None))
        )
        self.assertEqual(plan_next_rollout(history).outcome, "too_easy")

    def test_all_rules_met_goes_to_trial_qa(self) -> None:
        history = (
            fails("Nova", 1)
            + runs(("Orion", True, LONG))
            + fails("Orion", 3)
            + fails("Nova", 2)
            + runs(("Nova", True, None))
            + fails("Vega", 3)
            + runs(("Vega", True, None))
        )
        self.assertEqual(plan_next_rollout(history).action, "trial_qa")

    def test_orion_unsolved_offers_extra_runs(self) -> None:
        history = fails("Nova", 4) + fails("Orion", 4) + fails("Vega", 4)
        decision = plan_next_rollout(history)
        self.assertEqual(decision.outcome, "unsolved")
        self.assertIn("64 tokens now", decision.options[0])

    def test_unknown_orion_sequence_needs_check(self) -> None:
        history = (
            fails("Nova", 4)
            + runs(("Orion", True, None))
            + fails("Orion", 3)
            + fails("Vega", 4)
        )
        self.assertEqual(plan_next_rollout(history).outcome, "needs_sequence_check")

    def test_unfair_flag_stops_immediately(self) -> None:
        history = [RolloutRun("Nova", False, None, unfair=True)]
        self.assertEqual(plan_next_rollout(history).outcome, "unfair")

    def test_env_blocked_flag_stops_immediately(self) -> None:
        history = [RolloutRun("Nova", False, None, env_blocked=True)]
        self.assertEqual(plan_next_rollout(history).outcome, "env_blocked")

    def test_third_cheat_stops(self) -> None:
        history = [RolloutRun("Nova", False, None, cheated=True)] + [
            RolloutRun("Orion", False, None, cheated=True)
        ]
        self.assertEqual(plan_next_rollout(history).action, "run")
        history.append(RolloutRun("Orion", False, None, cheated=True))
        self.assertEqual(plan_next_rollout(history).outcome, "cheating")

    def test_run_round_trips_through_dict(self) -> None:
        run = RolloutRun("Orion", True, LONG, cheated=True)
        self.assertEqual(RolloutRun.from_dict(run.to_dict()), run)
        legacy = RolloutRun.from_dict({"agent": "nova", "passed": 0})
        self.assertEqual((legacy.agent, legacy.cheated), ("Nova", False))


if __name__ == "__main__":
    unittest.main()
