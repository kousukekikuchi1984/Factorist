"""LR03 test-only decision table. No runtime bindings or launch authority."""

from dataclasses import dataclass, replace
import unittest
from unittest.mock import patch


NOW = 10
# Fictional, separately approved profiles. Never derive expectations from the
# observations under test. Values and source labels model protected inputs.
PROFILES = {
    "reasoning": ("account-r", "model-r", "variant-r", "policy-r7"),
    "coding": ("account-c", "model-c", "variant-c", "policy-c3"),
}


def requirements(role):
    account, model, variant, policy = PROFILES[role]
    return {
        "account": ("owner", account),
        "model": ("runtime", model),
        "variant": ("runtime", variant),
        "identity": ("observer", "effective-per-request"),
        "policy": ("owner", policy),
        "mediation": ("host", "exclusive"),
        "charge": ("billing", 0),
    }


@dataclass(frozen=True)
class Fact:
    role: str
    source: str
    value: object
    observed: int = 9
    expires: int = 11
    supported: bool = True


def assess(role, route, facts, now=NOW):
    """First matching rule wins. Only the fictional control can qualify."""
    if role not in PROFILES:
        return "unknown_role"
    if route in ("opaque", "acp-local", "delegist"):
        return "fanout_unenforceable"
    if (role, route) == ("reasoning", "scripted"):
        return "no_inference_client"
    if route in ("isolated-worker", "local-relay"):
        return "exclusive_mediation_unproven"
    if route != "synthetic":
        return "unknown_route"
    for field, (source, expected) in requirements(role).items():
        fact = facts.get(field)
        if fact is None:
            return f"{field}:missing"
        if not isinstance(fact, Fact) or fact.role != role or fact.source != source:
            return f"{field}:untrusted"
        if fact.supported is not True:
            return f"{field}:unsupported"
        if (type(fact.observed) is not int or type(fact.expires) is not int
                or not fact.observed <= now < fact.expires):
            return f"{field}:stale"
        if type(fact.value) is not type(expected) or fact.value != expected:
            return f"{field}:contradictory"
    return "qualified_offline"


class EligibilityTest(unittest.TestCase):
    def check_decision(self, role, route, facts, expected):
        # Observe process starts independently of the returned decision.
        # The table has no in-process sender or real client binding.
        with patch("subprocess.Popen") as start:
            result = assess(role, route, facts)
        start.assert_not_called()
        self.assertEqual(result, expected)

    def controls(self):
        for role in ("reasoning", "coding"):
            facts = {k: Fact(role, source, v)
                     for k, (source, v) in requirements(role).items()}
            yield role, facts

    def test_complete_only_qualifies_offline(self):
        for role, facts in self.controls():
            self.check_decision(role, "synthetic", facts, "qualified_offline")

    def test_one_field_at_a_time(self):
        fields = ("account", "model", "variant", "identity", "policy", "mediation", "charge")
        for role, facts in self.controls():
            for field in fields:
                original = facts[field]
                for reason, bad in (
                    ("missing", None),
                    ("stale", replace(original, expires=NOW)),
                    ("stale", replace(original, observed=NOW + 1, expires=NOW + 2)),
                    ("contradictory", replace(original, value=1 if field == "charge" else "other")),
                    ("unsupported", replace(original, supported=False)),
                    ("untrusted", replace(original, source="adapter")),
                    ("untrusted", replace(original, role="coding" if role == "reasoning" else "reasoning")),
                ):
                    with self.subTest(role=role, field=field, reason=reason, fact=bad):
                        changed = facts.copy()
                        if bad is None:
                            del changed[field]
                        else:
                            changed[field] = bad
                        self.check_decision(role, "synthetic", changed, f"{field}:{reason}")

    def test_zero_requires_explicit_integer_evidence(self):
        for role, facts in self.controls():
            for value in (False, None, "free", "0", 0.0):
                with self.subTest(role=role, value=value):
                    changed = dict(facts, charge=replace(facts["charge"], value=value))
                    self.check_decision(role, "synthetic", changed, "charge:contradictory")

    def test_route_denials_even_with_complete_facts(self):
        for role, facts in self.controls():
            for route, reason in (
                ("opaque", "fanout_unenforceable"),
                ("isolated-worker", "exclusive_mediation_unproven"),
                ("local-relay", "exclusive_mediation_unproven"),
                ("other", "unknown_route"),
            ):
                self.check_decision(role, route, facts, reason)
            if role == "reasoning":
                self.check_decision(role, "scripted", facts, "no_inference_client")
            else:
                for route in ("delegist", "acp-local"):
                    self.check_decision(role, route, facts, "fanout_unenforceable")
        self.check_decision("other", "synthetic", {}, "unknown_role")
