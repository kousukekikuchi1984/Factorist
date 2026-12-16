import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.measurements import (  # noqa: E402
    MeasurementService,
    normalize_worker_usage,
    summarize_dimensions,
    token_totals,
    validate_metrics,
)
from factorist.store import InvalidPayload  # noqa: E402
from test_product_execution import ExecutionTestCase  # noqa: E402

NOW = "2026-01-01T00:00:00Z"


def counts(**overrides):
    base = {
        "input_tokens": 100,
        "cached_input_tokens": 40,
        "cache_write_tokens": 10,
        "output_tokens": 50,
        "reasoning_tokens": 20,
        "total_tokens": 200,
    }
    base.update(overrides)
    return base


class NormalizeTest(unittest.TestCase):
    def test_codex_reasoning_is_subset_of_output(self):
        metrics, completeness = normalize_worker_usage(
            {
                "completeness": "reported",
                "prompt_usage": {
                    "scope": "codex:prompt",
                    "output": "includes_reasoning",
                    "counts": counts(),
                },
            },
            "codex",
            NOW,
        )
        self.assertEqual(completeness, "reported")
        self.assertEqual(metrics["output_tokens"]["value"], 50)
        self.assertEqual(metrics["reasoning_tokens"]["value"], 20)
        self.assertIn("subset-of-output", metrics["reasoning_tokens"]["scope"])
        # Computed total follows the within-scope sum (no double count).
        self.assertEqual(metrics["computed_total_tokens"]["value"], 200)
        self.assertEqual(metrics["total_tokens_reported"]["value"], 200)
        self.assertEqual(metrics["charge"]["status"], "unsupported")
        self.assertIsNone(metrics["charge"]["value"])

    def test_opencode_excludes_reasoning_and_partial_scope(self):
        metrics, completeness = normalize_worker_usage(
            {
                "completeness": "partial",
                "prompt_usage": {
                    "scope": "opencode:final-message",
                    "output": "excludes_reasoning",
                    "counts": counts(reasoning_tokens=None, total_tokens=200),
                },
            },
            "opencode",
            NOW,
        )
        self.assertEqual(completeness, "partial")
        self.assertEqual(metrics["reasoning_tokens"]["status"], "unavailable")
        self.assertEqual(
            metrics["computed_total_tokens"]["reason"], "components_unavailable"
        )

    def test_claude_model_rows_never_merge_with_main_loop(self):
        metrics, _ = normalize_worker_usage(
            {
                "completeness": "reported",
                "prompt_usage": {
                    "scope": "claude:main-loop",
                    "output": "includes_reasoning",
                    "counts": counts(input_tokens=1000, output_tokens=200, total_tokens=1240),
                },
                "model_usage": [
                    {
                        "model": "model-a",
                        "counts": counts(input_tokens=800, total_tokens=900),
                    },
                    {
                        "model": "model-b",
                        "counts": counts(input_tokens=500, total_tokens=600),
                    },
                ],
            },
            "claude",
            NOW,
        )
        observations = [{"metrics": metrics}]
        totals = token_totals(observations)
        self.assertEqual(
            totals["claude:main-loop"]["token"]["input_tokens"]["measured_total"], 1000
        )
        self.assertEqual(
            totals["claude:main-loop:model-rows"]["token"]["model:model-a:input_tokens"][
                "measured_total"
            ],
            800,
        )
        self.assertEqual(
            totals["claude:main-loop:model-rows"]["token"]["model:model-b:input_tokens"][
                "measured_total"
            ],
            500,
        )
        # No cross-scope grand total exists.
        self.assertNotIn("all", totals)

    def test_measured_zero_preserved_and_missing_cache_unavailable(self):
        metrics, _ = normalize_worker_usage(
            {
                "completeness": "reported",
                "prompt_usage": {
                    "counts": counts(
                        input_tokens=0,
                        cached_input_tokens=None,
                        output_tokens=0,
                        reasoning_tokens=0,
                        total_tokens=0,
                    )
                },
            },
            "codex",
            NOW,
        )
        self.assertEqual(metrics["input_tokens"]["value"], 0)
        self.assertEqual(metrics["input_tokens"]["status"], "measured")
        self.assertEqual(metrics["cache_read_tokens"]["status"], "unavailable")
        self.assertEqual(
            metrics["computed_total_tokens"]["status"], "unavailable"
        )

    def test_invalid_counter_is_unavailable_not_zero(self):
        # P12-C: unknown/invalid must never collapse to measured 0.
        metrics, _ = normalize_worker_usage(
            {
                "completeness": "reported",
                "prompt_usage": {
                    "counts": {
                        "input_tokens": -1,
                        "cached_input_tokens": True,
                        "cached_output_tokens": None,
                        "output_tokens": 1.5,
                        "reasoning_tokens": 3,
                        "total_tokens": 10,
                    }
                },
            },
            "codex",
            NOW,
        )
        for name in ("input_tokens", "cache_read_tokens", "output_tokens"):
            self.assertEqual(metrics[name]["status"], "unavailable", name)
            self.assertEqual(metrics[name]["reason"], "invalid_counter", name)
            self.assertIsNone(metrics[name]["value"], name)
        self.assertEqual(
            metrics["computed_total_tokens"]["status"], "unavailable"
        )

    def test_charge_and_entitlement_unsupported_from_worker_report(self):
        metrics, _ = normalize_worker_usage(
            {
                "completeness": "reported",
                "prompt_usage": {"counts": counts()},
            },
            "codex",
            NOW,
        )
        for name in ("charge", "entitlement_consumed", "context_occupancy_tokens"):
            self.assertEqual(metrics[name]["status"], "unsupported", name)
            self.assertIsNone(metrics[name]["value"], name)
        # A provider-billed measured zero charge is a different,
        # recordable observation -- and validates as measured.
        validate_metrics(
            {
                "charge": {
                    "value": 0,
                    "status": "measured",
                    "unit": "currency",
                    "scope": "provider:billing",
                    "source": "provider-billing",
                    "observed_at": NOW,
                }
            }
        )

    def test_opencode_measured_reasoning_included_in_computed_total(self):
        metrics, _ = normalize_worker_usage(
            {
                "completeness": "partial",
                "prompt_usage": {
                    "scope": "opencode:final-message",
                    "output": "excludes_reasoning",
                    "counts": counts(reasoning_tokens=7, total_tokens=None),
                },
            },
            "opencode",
            NOW,
        )
        self.assertEqual(metrics["reasoning_tokens"]["value"], 7)
        # 100 fresh + 40 cache read + 10 cache write + 50 output + 7 reasoning.
        self.assertEqual(metrics["computed_total_tokens"]["value"], 207)

    def test_invalid_metadata_completeness(self):
        metrics, completeness = normalize_worker_usage(
            {"completeness": "invalid_metadata", "omitted": "report_budget"},
            "codex",
            NOW,
        )
        self.assertEqual(completeness, "invalid_metadata")
        self.assertEqual(metrics["input_tokens"]["status"], "unavailable")
        self.assertEqual(metrics["input_tokens"]["reason"], "invalid_metadata")
        self.assertEqual(metrics["charge"]["status"], "unsupported")
        self.assertEqual(metrics["entitlement_consumed"]["status"], "unsupported")

    def test_unavailable_and_invalid_completeness(self):
        metrics, completeness = normalize_worker_usage(
            {"completeness": "unavailable"}, "codex", NOW
        )
        self.assertEqual(completeness, "unavailable")
        token_metrics = {k: v for k, v in metrics.items() if k.endswith("tokens")}
        self.assertTrue(
            all(m["status"] == "unavailable" for m in token_metrics.values())
        )
        self.assertEqual(metrics["charge"]["status"], "unsupported")
        metrics, completeness = normalize_worker_usage(None, "codex", NOW)
        self.assertEqual(completeness, "unavailable")

    def test_validate_metrics_rejects_bad_shapes(self):
        good = {
            "value": 0,
            "status": "measured",
            "unit": "token",
            "scope": "s",
            "source": "src",
            "observed_at": NOW,
        }
        validate_metrics({"input_tokens": good})
        with self.assertRaises(InvalidPayload):
            validate_metrics(
                {"input_tokens": {**good, "value": None, "status": "measured"}}
            )
        with self.assertRaises(InvalidPayload):
            validate_metrics(
                {
                    "input_tokens": {
                        **good,
                        "value": 5,
                        "status": "unavailable",
                        "reason": "x",
                    }
                }
            )
        with self.assertRaises(InvalidPayload):
            validate_metrics({"input_tokens": {**good, "status": "guessed"}})


def obs(metrics_by_name):
    return {"metrics": metrics_by_name}


def measured(value, unit="token", scope="s"):
    return {
        "value": value,
        "status": "measured",
        "unit": unit,
        "scope": scope,
        "source": "test",
        "observed_at": NOW,
    }


class AggregateTest(unittest.TestCase):
    def rows(self):
        return {
            "requests": [
                {"request_id": "R1", "created_at": "2026-01-01T00:00:00Z"}
            ],
            "admissions": [{"admission_id": "adm-1"}],
            "attempts": [
                {
                    "attempt_id": "a1",
                    "admission_id": "adm-1",
                    "request_id": "R1",
                    "identity_evidence": "present",
                    "state": "completed",
                    "created_at": "2026-01-01T00:10:00Z",
                    "finished_at": "2026-01-01T00:20:00Z",
                    "hold_reasons_json": "[]",
                },
                {
                    "attempt_id": "a2",
                    "admission_id": "adm-404",
                    "request_id": "R1",
                    "identity_evidence": "missing",
                    "state": "held",
                    "created_at": "2026-01-01T01:00:00Z",
                    "finished_at": None,
                    "hold_reasons_json": '["model_substitution"]',
                },
            ],
            "verifications": [
                {"attempt_id": "a1", "result": "passed", "created_at": "2026-01-01T00:20:00Z"},
                {"attempt_id": "a2", "result": "failed", "created_at": "2026-01-01T01:10:00Z"},
                {"attempt_id": "a2", "result": "passed", "created_at": "2026-01-01T01:20:00Z"},
            ],
            "acceptances": [
                {"attempt_id": "a1", "created_at": "2026-01-01T00:40:00Z"}
            ],
            "evaluations": [
                {"outcome": "selected", "admission_reason": None},
                {"outcome": "deferred", "admission_reason": None},
            ],
            "observations": [
                obs(
                    {
                        "charge": measured(100, unit="USD"),
                        "queue_ms": measured(50, unit="ms"),
                    }
                ),
                obs(
                    {
                        "charge": measured(150, unit="USD"),
                        "queue_ms": measured(30, unit="ms"),
                    }
                ),
            ],
            "facts": [{"kind": "stop_requested"}, {"kind": "stop_requested"}],
        }

    def test_hand_computed_dimensions(self):
        dims = summarize_dimensions(
            self.rows(), staffed_hours=2, now="2026-01-01T02:00:00Z", window_seconds=7200
        )
        self.assertEqual(dims["productivity"]["accepted_per_staffed_hour"]["value"], 0.5)
        # Request creation (00:00), not attempt creation (00:10), starts the clock.
        self.assertEqual(
            dims["productivity"]["median_request_to_acceptance_seconds"]["value"],
            2400.0,
        )
        self.assertEqual(
            dims["economics"]["charge_by_currency"]["USD"]["per_accepted"], 250.0
        )
        self.assertEqual(dims["quality"]["first_pass_rate"]["value"], 0.5)
        self.assertEqual(dims["quality"]["rework_rate"]["value"], 0.5)
        self.assertEqual(dims["capacity"]["slot_seconds"], 600.0)
        self.assertAlmostEqual(dims["capacity"]["utilization"], 600.0 / 7200.0)
        self.assertEqual(dims["capacity"]["queue_ms_mean"], 40.0)
        self.assertEqual(dims["autonomy"]["interventions_by_kind"], {"stop_requested": 2})
        self.assertIsNone(dims["autonomy"]["human_minutes_per_request"]["value"])
        # a2's admission_id has no admission row: only 1 of 2 attempts links.
        self.assertEqual(dims["governance"]["attempts_linked_to_approval"]["value"], 0.5)
        self.assertEqual(dims["governance"]["denied_evaluations"], 1)
        self.assertEqual(dims["governance"]["substitutions"], 1)
        self.assertEqual(dims["governance"]["missing_identity_evidence"], 1)
        self.assertEqual(dims["reliability"]["unresolved_rate"]["value"], 0.5)
        self.assertEqual(dims["reliability"]["oldest_hold_seconds"], 3600.0)
        self.assertEqual(dims["reliability"]["duplicate_launches"], 0)

    def test_null_ratios_for_empty_populations(self):
        dims = summarize_dimensions(
            {
                "attempts": [],
                "verifications": [],
                "acceptances": [],
                "evaluations": [],
                "observations": [],
                "facts": [],
            },
            staffed_hours=None,
            now=NOW,
        )
        self.assertIsNone(dims["productivity"]["accepted_per_staffed_hour"]["value"])
        self.assertIsNone(dims["quality"]["first_pass_rate"]["value"])
        self.assertIsNone(dims["governance"]["attempts_linked_to_approval"]["value"])
        self.assertIsNone(dims["reliability"]["unresolved_rate"]["value"])
        self.assertEqual(dims["economics"]["accepted_items"], 0)


class WindowAndUnitTest(ExecutionTestCase):
    def _record_charge(self, command_id, when, value, unit):
        service = MeasurementService(self.store)
        return service.record_observation(
            self.actor(),
            command_id,
            {
                "request_id": "R1",
                "product_id": "factorist",
                "role": "worker",
                "evidence_source": "test",
                "metrics": {
                    "charge": {
                        "value": value,
                        "status": "measured",
                        "unit": unit,
                        "scope": "attempt",
                        "source": "test",
                        "observed_at": when,
                    }
                },
            },
            when,
        )

    def test_token_totals_separate_units(self):
        self._record_charge("cmd-usd", NOW, 3, "USD")
        self._record_charge("cmd-jpy", NOW, 1000, "JPY")
        observations = self.store.list_observations(self.actor(), "R1", NOW)
        totals = token_totals(observations)
        self.assertEqual(
            totals["attempt"]["USD"]["charge"]["measured_total"], 3
        )
        self.assertEqual(
            totals["attempt"]["JPY"]["charge"]["measured_total"], 1000
        )

    def test_summarize_invalid_window_rejected_cleanly(self):
        service = MeasurementService(self.store)
        with self.assertRaises(InvalidPayload):
            service.summarize(
                self.actor(), "factorist", "not-a-time", "2026-01-01T00:00:01Z", NOW
            )

    def test_summarize_window_half_open_and_offsets(self):
        self._record_charge("cmd-w1", "2026-01-01T00:00:00.500000Z", 1, "USD")
        self._record_charge("cmd-w2", "2026-01-01T00:00:01Z", 2, "USD")
        service = MeasurementService(self.store)
        summary = service.summarize(
            self.actor(),
            "factorist",
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:00:01Z",
            NOW,
        )
        self.assertEqual(summary["coverage"]["observations"], 1)
        offset = service.summarize(
            self.actor(),
            "factorist",
            "2026-01-01T08:00:00+08:00",
            "2026-01-01T08:00:01+08:00",
            NOW,
        )
        self.assertEqual(offset["coverage"]["observations"], 1)


class WorkerObservationTest(ExecutionTestCase):
    def test_execution_records_worker_usage_observation(self):
        self.fake.report = {
            "model_selection": {
                "requested": "demo/m",
                "selected_before": "demo/m",
                "selected_after": "demo/m",
                "compliance": "unverified",
            },
            "exit_code": 0,
            "worker_usage": {
                "completeness": "reported",
                "prompt_usage": {
                    "scope": "final root-thread prompt aggregate",
                    "output": "includes_reasoning",
                    "counts": counts(),
                },
            },
        }
        outcome = self.service.execute(
            self.actor(), "cmd-exec-usage", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "completed")
        observations = self.store.list_observations(
            self.actor(), "R1", NOW
        )
        worker_obs = [o for o in observations if o["role"] == "worker"]
        self.assertEqual(len(worker_obs), 1)
        metrics = worker_obs[0]["metrics"]
        self.assertEqual(metrics["input_tokens"]["value"], 100)
        self.assertEqual(metrics["computed_total_tokens"]["value"], 200)
        self.assertEqual(metrics["charge"]["status"], "unsupported")

    def test_reconciliation_record_keys_present_on_worker_observation(self):
        # P12-D walkthrough gap: the synthetic billing/reconciliation
        # record for an attempt is the worker observation's route
        # block plus attempt linkage; charge stays unsupported
        # because provider billing evidence is a separate source.
        self.fake.report = {
            "model_selection": {
                "requested": "demo/m",
                "selected_before": "demo/m",
                "selected_after": "demo/m",
                "effective": "demo/m",
                "compliance": "unverified",
            },
            "exit_code": 0,
            "worker_usage": {
                "completeness": "reported",
                "prompt_usage": {"counts": counts()},
            },
        }
        outcome = self.service.execute(
            self.actor(), "cmd-exec-reconkeys", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "completed")
        observations = self.store.list_observations(self.actor(), "R1", NOW)
        worker_obs = [o for o in observations if o["role"] == "worker"]
        self.assertEqual(len(worker_obs), 1)
        obs = worker_obs[0]
        # Attempt linkage (reconciles to admission/receipt/report).
        self.assertEqual(obs["attempt_id"], outcome["attempt_id"])
        self.assertEqual(obs["request_id"], "R1")
        self.assertEqual(obs["work_id"], "W1")
        # Route block (reconciles to provider-visible model/account).
        route = obs["route"]
        self.assertEqual(route["requested_model"], "demo/m")
        self.assertEqual(route["selected_model"], "demo/m")
        self.assertEqual(route["effective_model"], "demo/m")
        self.assertEqual(route["provider"], "vendor")
        self.assertEqual(route["account"], "acct")
        self.assertEqual(route["usage_completeness"], "reported")
        # Billing counter cannot come from the worker report.
        self.assertEqual(obs["metrics"]["charge"]["status"], "unsupported")
        self.assertEqual(obs["metrics"]["charge"]["unit"], "currency")

    def test_execution_without_usage_records_unavailable(self):
        self.fake.report = {
            "model_selection": {
                "requested": "demo/m",
                "selected_before": "demo/m",
                "selected_after": "demo/m",
                "compliance": "unverified",
            },
            "exit_code": 0,
        }
        outcome = self.service.execute(
            self.actor(), "cmd-exec-nousage", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "completed")
        observations = self.store.list_observations(self.actor(), "R1", NOW)
        worker_obs = [o for o in observations if o["role"] == "worker"]
        self.assertEqual(len(worker_obs), 1)
        self.assertEqual(
            worker_obs[0]["metrics"]["input_tokens"]["status"], "unavailable"
        )

    def test_record_and_list_observation_scoped(self):
        service = MeasurementService(self.store)
        recorded = service.record_observation(
            self.actor(),
            "cmd-obs-1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "role": "reasoning",
                "evidence_source": "scripted-participant",
                "metrics": {
                    "input_tokens": {
                        "value": None,
                        "status": "unavailable",
                        "unit": "token",
                        "scope": "scripted",
                        "source": "participant",
                        "observed_at": NOW,
                        "reason": "scripted_participant_has_no_usage",
                    }
                },
            },
            NOW,
        )
        self.assertFalse(recorded["replayed"])
        listed = self.store.list_observations(self.actor(), "R1", NOW)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["metrics"]["input_tokens"]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
