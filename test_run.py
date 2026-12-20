import json
import random
import unittest
from pathlib import Path
from unittest.mock import patch

import run


class PairedComparisonTests(unittest.TestCase):
    def test_weighted_p90_matches_explicit_resampling(self):
        rng = random.Random(9)
        batches = [[rng.randrange(30) for _ in range(7)] for _ in range(12)]
        weighted = run.weighted_p90(batches)
        for _ in range(50):
            indices = rng.choices(range(len(batches)), k=len(batches))
            weights = [indices.count(index) for index in range(len(batches))]
            samples = [sample for index in indices for sample in batches[index]]
            self.assertEqual(weighted(weights), run.percentile90(samples))

    def test_bootstrap_preserves_pairs_and_uses_reported_ratio(self):
        case = {"score_metric": "punk_native_ratio"}
        runs = [[[4, 8], [16, 32]], [[8, 16], [32, 64]]]
        extra = {"native_call_seconds": [[[1, 2], [2, 4]], [[1, 2], [2, 4]]]}
        scores = run.score_batches(case, runs, extra)
        self.assertEqual(scores, [[[4, 4], [8, 8]], [[8, 8], [16, 16]]])
        comparison = run.compare_p90(scores, 15, looks=4)
        self.assertEqual(comparison["p90_change_percent"], 100)
        self.assertEqual(comparison["status"], "regression")
        self.assertEqual(comparison["p90_change_ci_percent"],
                         {"confidence_level": 0.9875, "lower": 100, "upper": 100})

    def test_limit_boundary_and_insufficient_pairs(self):
        scores = [[[1], [4]], [[2], [8]]]
        self.assertEqual(run.compare_p90(scores, 100)["status"], "within limit")
        self.assertEqual(run.compare_p90(scores, 99)["status"], "regression")
        comparison = run.compare_p90([[[1]], [[2]]], 100)
        self.assertIsNone(comparison["p90_change_ci_percent"])
        self.assertEqual(comparison["status"], "inconclusive")

    def measure(self, batches, limit, candidate_time):
        case = {
            "id": "1.1",
            "title": "Sample",
            "fixture": "sample.punk",
            "sampling": {"batches": batches, "executions_per_batch": 1, "warmup_executions": 0},
            "calls_per_execution": 3,
            "metrics": [],
        }
        order = []

        def sample(args):
            executable = args[args.index("--executable") + 1]
            elapsed = candidate_time(len(order) // 2) if executable == "candidate" else 1
            order.append(executable)
            return json.dumps({"calls_per_execution": 3, "seconds": [elapsed]})

        with patch.object(run, "command", side_effect=sample), patch.object(run, "progress"):
            result = run.measure(["baseline", "candidate"], Path("harness.py"), case, Path("."),
                                 regression_limit=limit)
        expected_order = ["baseline", "candidate", "candidate", "baseline"]
        self.assertEqual(order, [expected_order[index % 4] for index in range(len(order))])
        return result[-1], len(order)

    def test_decisive_regression_stops_after_initial_pairs(self):
        comparison, launches = self.measure(100, 15, lambda _: 1.5)
        self.assertEqual(launches, 200)
        self.assertEqual(comparison["status"], "regression")
        self.assertEqual([stage["paired_batches"] for stage in comparison["sampling_history"]], [100])

    def test_uncertain_case_reuses_pairs_through_800(self):
        # Exactly 10% of the batches are slow, leaving the p90 near a jump in the distribution.
        comparison, launches = self.measure(100, 15, lambda pair: 1.5 if pair % 10 == 0 else 1)
        self.assertEqual(launches, 1600)
        self.assertEqual(comparison["status"], "inconclusive")
        self.assertEqual([stage["paired_batches"] for stage in comparison["sampling_history"]],
                         [100, 200, 400, 800])

    def test_uncertain_case_can_resolve_at_an_intermediate_stage(self):
        comparison, launches = self.measure(100, 15, lambda pair: 1.5 if pair < 100 and pair % 10 == 0 else 1)
        self.assertEqual(launches, 400)
        self.assertEqual(comparison["status"], "within limit")
        self.assertEqual([stage["paired_batches"] for stage in comparison["sampling_history"]], [100, 200])

    def test_batch_override_can_be_fixed_or_start_an_adaptive_run(self):
        comparison, launches = self.measure(200, None, lambda _: 1)
        self.assertEqual(launches, 400)
        self.assertIsNone(comparison["status"])
        self.assertEqual(comparison["p90_change_ci_percent"]["confidence_level"], 0.95)
        comparison, launches = self.measure(200, 15, lambda _: 1)
        self.assertEqual(launches, 400)
        self.assertEqual(comparison["status"], "within limit")
        self.assertAlmostEqual(comparison["p90_change_ci_percent"]["confidence_level"], 1 - 0.05 / 3)


if __name__ == "__main__":
    unittest.main()
