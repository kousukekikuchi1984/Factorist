import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = [
    "README.md",
    "AGENTS.md",
    "docs/task-index.md",
    "workspace/README.md",
    "docs/limited-trial-runbook.md",
    "docs/trial-decision-record.md",
    "docs/real-agent-gap-assessment.md",
    "docs/evidence-rules.md",
    "docs/operator-walkthrough.md",
    "docs/readiness-assessment.md",
    "docs/entitlement-evidence.md",
    "docs/product/trial.md",
    "docs/allowance-reservation.md",
    "docs/route-identity-checks.md",
    "docs/evidence-freshness.md",
    "docs/model-identity-verdict.md",
    "docs/billing-reconciliation.md",
    "docs/handoff-snapshots.md",
    "docs/p12-w-rehearsal.md",
    "docs/trust-boundaries.md",
]
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
SCRIPT_RE = re.compile(r"scripts/[A-Za-z0-9_./-]+")


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class DocsTest(unittest.TestCase):
    def test_readme_links_agents_and_task_index(self):
        readme = read("README.md")
        self.assertIn("(AGENTS.md)", readme)
        self.assertIn("(docs/task-index.md)", readme)

    def test_relative_links_resolve(self):
        for rel in DOCS:
            text = read(rel)
            for target in LINK_RE.findall(text):
                if target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                path = target.split("#", 1)[0]
                if not path:
                    continue
                resolved = (ROOT / rel).parent / path
                self.assertTrue(
                    resolved.exists(), f"{rel}: broken relative link [{target}]"
                )

    def test_documented_scripts_exist(self):
        for rel in DOCS:
            for token in SCRIPT_RE.findall(read(rel)):
                token = token.rstrip(".,;:)")
                self.assertTrue((ROOT / token).exists(), f"{rel}: missing {token}")

    def test_agents_covers_clients_and_marks_unverified(self):
        agents = read("AGENTS.md")
        for client in ["Codex Local", "Codex Cloud", "Cursor", "Claude Code", "OpenCode"]:
            self.assertIn(client, agents)
        self.assertIn("unverified", agents.lower())

    def test_agents_covers_fetch_and_write_boundaries(self):
        agents = read("AGENTS.md")
        self.assertIn("--component", agents)
        self.assertIn("fetch_workspace.py", agents)
        lowered = agents.lower()
        self.assertIn("write boundar", lowered)
        self.assertIn("worktree", lowered)
        self.assertIn("separate clone", lowered)

    def _runbook_sections(self):
        text = read("docs/limited-trial-runbook.md")
        sections = {}
        current = "intro"
        buffer = []
        for line in text.splitlines():
            if line.startswith("## "):
                sections[current] = "\n".join(buffer)
                current = line[3:].strip().lower()
                buffer = []
            else:
                buffer.append(line)
        sections[current] = "\n".join(buffer)
        return sections

    def test_runbook_covers_required_topics_in_pre_trial_decisions(self):
        sections = self._runbook_sections()
        decisions = sections["pre-trial decisions"].lower()
        for topic in [
            "ownership",
            "budget",
            "destination",
            "effective model",
            "billing account",
            "retention",
            "stop condition",
            "credential revocation",
            "reconciliation",
        ]:
            self.assertIn(topic, decisions, topic)

    def test_runbook_separates_simulated_from_open_and_authorizes_nothing(self):
        text = read("docs/limited-trial-runbook.md")
        lowered = text.lower()
        sections = self._runbook_sections()
        normalized_intro = " ".join(sections["intro"].lower().split())
        self.assertIn("does not authorize a trial", normalized_intro)
        simulated_at = lowered.index("## simulated results")
        open_at = lowered.index("## open questions")
        shutdown_at = lowered.index("## shutdown and recovery walkthrough")
        self.assertLess(simulated_at, open_at)
        self.assertLess(open_at, shutdown_at)
        shutdown = sections["shutdown and recovery walkthrough (synthetic data)"].lower()
        self.assertIn("synthetic", shutdown)
        self.assertIn("## simulated results", text.lower())
        self.assertIn("## open questions", text.lower())

    def test_decision_record_template_covers_required_fields(self):
        text = read("docs/trial-decision-record.md")
        record = text.lower()
        sections = {}
        current = "intro"
        buffer = []
        for line in text.splitlines():
            if line.startswith("## "):
                sections[current] = "\n".join(buffer)
                current = line[3:].strip().lower()
                buffer = []
            else:
                buffer.append(line)
        sections[current] = "\n".join(buffer)
        roles = sections["roles and decision authority"].lower()
        role_rows = "\n".join(
            line.lower()
            for line in roles.splitlines()
            if line.startswith("|")
        )
        for role in [
            "trial owner",
            "operator",
            "approver",
            "credential custodian",
            "billing owner",
            "data owner",
            "independent reviewer",
            "replacement actor",
        ]:
            self.assertIn(role, role_rows, role)
        self.assertIn("development reviewer", roles)
        self.assertIn("decision log", sections["roles and decision authority"].lower())
        routes = sections["routes, data, and budget"].lower()
        for topic in [
            "hard cap",
            "alert threshold",
            "subscription allowance",
            "retention",
            "revocation",
            "reasoning route",
            "coding route",
        ]:
            self.assertIn(topic, record, topic)
        self.assertIn("57adbdc6992ee321625d9e90100f99367bf7f61c", record)
        self.assertIn("scripts/validate_manifest.py", record)
        incomplete = sections["incomplete example (blocking)"].lower()
        self.assertIn("expired", incomplete)
        self.assertIn("no-go", incomplete)
        self.assertIn("not an authorization", record)
        self.assertIn("synthetic example", record)

    def test_gap_assessment_covers_seams_handoffs_and_limits(self):
        text = read("docs/real-agent-gap-assessment.md")
        lowered = text.lower()
        # Handoff map must carry every boundary column and every stage.
        for column in [
            "identity boundary",
            "process boundary",
            "filesystem boundary",
            "network boundary",
            "enforced by",
        ]:
            self.assertIn(column, lowered, column)
        for stage in [
            "authorized evidence",
            "proposal",
            "admission",
            "execution",
            "verification",
            "replacement actor",
        ]:
            self.assertIn(stage, lowered, stage)
        # Each seam names its owner, a reproducer, and route status.
        for seam in [
            "reasoning participant seam",
            "coding agent seam",
            "identity seam",
            "filesystem seam",
            "network seam",
        ]:
            self.assertIn(seam, lowered, seam)
        self.assertIn("owner:", lowered)
        self.assertIn("reproducer:", lowered)
        # Every seam section individually carries an owner and a
        # reproducer, not just somewhere in the document.
        seam_sections = {}
        current = None
        for line in text.splitlines():
            if line.startswith("### "):
                current = line[4:].strip().lower()
                seam_sections[current] = []
            elif current is not None:
                seam_sections[current].append(line)
        for seam in [
            "reasoning participant seam",
            "coding agent seam",
            "identity seam",
            "filesystem seam",
            "network seam",
        ]:
            body = "\n".join(seam_sections[seam]).lower()
            self.assertIn("owner:", body, seam)
            self.assertIn("reproducer:", body, seam)
        # The CLI composition root is traced explicitly.
        self.assertIn("src/factorist/cli.py", text)
        self.assertIn("--participant", text)
        self.assertIn("execute-attempt", text)
        self.assertIn("adapter_not_configured", text)
        self.assertIn("unresolved route", lowered)
        self.assertIn("no route", lowered)
        # Offline doubles and remaining human checks are distinguished.
        self.assertIn("scriptedparticipant", lowered)
        self.assertIn("mock acp", lowered)
        self.assertIn("usability", lowered)
        self.assertIn("untested", lowered)
        self.assertIn("what a mock cannot prove", lowered)
        self.assertIn("offline validation procedure", lowered)

    def test_evidence_rules_cover_matrix_reconciliation_and_divergences(self):
        text = read("docs/evidence-rules.md")
        lowered = text.lower()
        for topic in [
            "requested",
            "selected",
            "effective",
            "approved account",
            "observed account",
            "selection_unenforceable",
            "stale_facts",
            "stale_snapshot",
            "account_mismatch",
            "model_substitution",
            "missing_identity_evidence",
            "observation-only",
            "unknown ≠ zero",
            "cached vs uncached",
            "unsupported",
            "reconciliation",
            "stop rules",
            "expected vs observed",
        ]:
            self.assertIn(topic, lowered, topic)
        # Every named divergence D1-D7 is documented (D1-D3 implemented since P12-M).
        for marker in ["D1", "D2", "D3", "D4", "D5", "D6", "D7"]:
            self.assertIn(f"**{marker} —", text, marker)
        self.assertIn("no account lookup", lowered)
        self.assertIn("unverified", lowered)

    def test_operator_walkthrough_covers_scenarios_and_pending_attestation(self):
        text = read("docs/operator-walkthrough.md")
        lowered = text.lower()
        for topic in [
            "controller checkout",
            "read-only",
            "disposable worker",
            "protected verifier",
            "evidence location",
            "credentials",
            "normal shutdown",
            "interruption",
            "missing",
            "residual",
            "duplicate",
            "held slot",
            "restart",
            "backup",
            "handoff without chat",
            "zero blind retries",
            "budget mismatch stop",
            "simulated revocation",
            "containment",
            "evidence expiry",
            "cleanup",
            "seven reconciliation",
            "pending",
            "not yet attested",
        ]:
            self.assertIn(topic, lowered, topic)
        for scenario in [f"s{i}" for i in range(1, 15)]:
            self.assertIn(scenario, lowered, scenario)
        # No real credential may be issued/revoked/tested here.
        self.assertIn("no real credential is issued", lowered)
        # The in-repo attestation table itself must stay pending:
        # every §7 field value is the placeholder, never a signature.
        attestation = text.split("## 7. Operator attestation")[1].split("## 8.")[0]
        for field in ["Operator (role label", "Date performed", "Scenarios performed", "Exceptions"]:
            row = next(line for line in attestation.splitlines() if field in line)
            self.assertIn("`<pending>`", row, field)
        self.assertIn("not yet attested", attestation.lower())

    def test_readiness_assessment_records_no_go_for_all_ten_gates(self):
        text = read("docs/readiness-assessment.md")
        lowered = text.lower()
        self.assertIn("**no-go**", lowered)
        self.assertIn("not authorized", lowered)
        self.assertIn("remains **open and blocked**", lowered)
        self.assertIn("49417397183", text)
        self.assertIn("17/17", text)
        for pin in [
            "fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a",
            "891abe31e53b21dc17904e3a9c2707d5ab9d2d12",
            "9f16babe48b06df74608a25d75dcba05d53d1bf5",
            "57adbdc6992ee321625d9e90100f99367bf7f61c",
            "6bc3407b8308499a9404fa3e326d29580c1afd17",
        ]:
            self.assertIn(pin, text, pin)
        # All ten gates are mapped, and none is marked go/checked.
        for gate in range(1, 11):
            self.assertIn(f"| {gate} |", text, gate)
        self.assertNotIn("| GO |", text)
        self.assertNotIn("**GO**", text)
        # The headline and conclusion decisions cannot be flipped
        # to GO without failing here, and every gate status cell is
        # one of the two NO-GO forms (gate 8 carries partial evidence).
        self.assertIn("**Decision: NO-GO.**", text)
        self.assertIn("**NO-GO for the live trial.**", text)
        for line in text.splitlines():
            for gate in range(1, 11):
                if line.startswith(f"| {gate} |"):
                    status = line.split("|")[3].strip()
                    self.assertIn(
                        status,
                        ("**NO-GO**", "**NO-GO** (partial evidence)"),
                        (gate, status),
                    )
        self.assertIn("independent reviewer", lowered)
        for topic in [
            "manual negative test",
            "unchecked gate blocks",
            "pending",
            "trial-decision-record.md",
            "never cited as proof for a changed revision",
            "untested",
            "simulated controls",
            "decisions reserved for humans",
        ]:
            self.assertIn(topic, lowered, topic)

    def test_entitlement_contract_covers_fields_outcomes_and_limits(self):
        text = read("docs/entitlement-evidence.md")
        lowered = text.lower()
        for topic in [
            "allowance_key",
            "denominator",
            "rolling",
            "whole_attempt",
            "verified_zero",
            "unknown_consumption",
            "unsupported_source",
            "stale_evidence",
            "partial_coverage",
            "ambiguous_sharing",
            "incompatible_unit",
            "missing_denominator",
            "unsupported_enforcement",
            "estimated_consumption",
            "remaining_capacity",
            "never establish",
            "shared",
            "independent",
        ]:
            self.assertIn(topic, lowered, topic)
        self.assertIn("target specification", lowered)
        self.assertIn("charge", lowered)
        self.assertIn("requires external proof", lowered)

    def test_allowance_reservation_spec_covers_model_and_boundaries(self):
        text = read("docs/allowance-reservation.md")
        lowered = text.lower()
        for topic in [
            "confirmed",
            "outstanding",
            "safe_remaining",
            "headroom",
            "warning threshold",
            "hard_limit_exceeded",
            "unknown_maximum_cost",
            "unbounded_fallback",
            "insufficient_capacity",
            "unknown_effects_outstanding",
            "duplicate_request_conflict",
            "already_settled",
            "actor_mismatch",
            "effects_unknown",
            "overrun",
            "rollover",
            "never silently resets",
            "allocist remains",
            "no production ledger",
        ]:
            self.assertIn(topic, lowered, topic)
        self.assertIn("target specification", lowered)
        self.assertIn("invented", lowered)

    def test_route_identity_spec_covers_authorities_and_reasons(self):
        text = read("docs/route-identity-checks.md")
        lowered = text.lower()
        for topic in [
            "route_authority_missing",
            "binding_field_missing",
            "unsupported_binding",
            "account_mismatch",
            "resource_identity_mismatch",
            "provider_mismatch",
            "model_mismatch",
            "resource_selector_mismatch",
            "selector_mismatch",
            "profile_mismatch",
            "adapter_version_mismatch",
            "selection_unenforceable",
            "selector_not_advertised",
            "model id",
            "selector",
            "no reservation",
            "dispatch intent acted on",
            "no fallback",
            "characterization",
        ]:
            self.assertIn(topic, lowered, topic)
        self.assertIn("target specification", lowered)
        self.assertIn("**not** an allocist contract field", lowered)

    def test_freshness_spec_covers_clocks_boundaries_and_reasons(self):
        text = read("docs/evidence-freshness.md")
        lowered = text.lower()
        for topic in [
            "evaluation time",
            "admission time",
            "admission_time_invalid",
            "freshness_policy_missing",
            "evaluation_time_invalid",
            "future_evaluation",
            "stale_snapshot",
            "availability_evidence_missing",
            "availability_expiry_missing",
            "availability_stale",
            "availability_expired_by_admission",
            "availability_unavailable",
            "discovery_evidence_missing",
            "discovery_expiry_missing",
            "discovery_stale",
            "discovery_expired_by_admission",
            "resource_unavailable",
            "exactly at the bound",
            "can never substitute for underlying evidence",
            "characterization",
        ]:
            self.assertIn(topic, lowered, topic)
        self.assertIn("target specification", lowered)
        self.assertIn("no value is endorsed here", lowered)

    def test_model_identity_spec_covers_sources_and_verdicts(self):
        text = read("docs/model-identity-verdict.md")
        lowered = text.lower()
        for topic in [
            "identity_confirmed",
            "identity_violation",
            "insufficient_evidence",
            "selected_before",
            "selected_after",
            "effective",
            "first_effective_mismatch",
            "incompatible_namespace",
            "report_missing",
            "malformed_report",
            "contradictory_report",
            "provider_mismatch",
            "account_mismatch",
            "never implies independent acceptance",
            "characterization",
        ]:
            self.assertIn(topic, lowered, topic)

    def test_billing_reconciliation_spec_covers_seven_records_and_d_table(self):
        text = read("docs/billing-reconciliation.md")
        lowered = text.lower()
        for topic in [
            "seven records",
            "allocist decision",
            "external launch",
            "receipt",
            "artifact verdict",
            "contextist",
            "billing line",
            "outside git",
            "orphan",
            "duplicate",
            "window_conflict",
            "counter_scope_incompatible",
            "billing_delayed",
            "cross_attempt_reuse",
            "malformed_record",
            "receipt_not_completed",
            "billing_amount_invalid",
            "settled_reservation_unresolved",
            "block_work",
            "measured amount",
            "preserved",
            "never double-settles",
            "never turns a receipt into acceptance",
            "d1",
            "d7",
            "no-go",
        ]:
            self.assertIn(topic, lowered, topic)
        self.assertIn("target specification", lowered)
        self.assertIn("fictional", lowered)

    def test_handoff_snapshot_spec_covers_allowlist_and_immutability(self):
        text = read("docs/handoff-snapshots.md")
        lowered = text.lower()
        for topic in [
            "allowlist",
            "content-addressed",
            "immutable",
            "unresolved",
            "no reader access",
            "chat",
            "prompts",
            "full revision",
            "schema v16",
        ]:
            self.assertIn(topic, lowered, topic)

    def test_no_personal_paths_or_secrets(self):
        for rel in DOCS:
            text = read(rel)
            self.assertNotIn("/Users/", text, rel)
            self.assertNotIn("PRIVATE KEY", text, rel)


if __name__ == "__main__":
    unittest.main()
