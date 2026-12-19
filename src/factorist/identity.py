"""Post-execution model identity verdicts (P12-Q, D4; RM07).

Pure evaluator implementing docs/model-identity-verdict.md.
`selected_before`/`selected_after` are configuration IDs in the
selector namespace; `effective` is a native assistant label
(Claude same-session usage only) whose exact-ID adjudication
Delegist already records via `compliance`/`first_effective_mismatch`,
so a differing bare label alone cannot diagnose substitution.

RM07: mandatory observations are derived from the trusted route
policy (route authority/binding), not from the admission claim.
Provider/account observations are compared only when the route
policy requires them and the observation is present in a
compatible namespace; a required-but-missing observation is
insufficient evidence. A required observation that the pinned
adapter cannot produce is reported as unsupported by the adapter
so callers can reject before launch when the limitation is known.
A completed receipt or a present report alone never implies
acceptance.
"""

# Pinned Delegist adapter capability (offline, synthetic evidence
# only): no provider/account identity observations are emitted by
# the pinned report contract. Routes that require them are
# unsupported before launch.
PINNED_ADAPTER_CAPABILITIES = {
    "provider_observation": False,
    "account_observation": False,
}


def required_observations(route_policy=None):
    """Return the observation names required by trusted route policy.

    Selector/model-selection proof is always required. Provider and
    account observations are required only when the trusted route
    policy binds them (a route authority is present). This derives
    the requirement from policy, not from admission claims or from
    what a report happens to contain.
    """
    required = {
        "requested", "selected_before", "selected_after",
        "provider_observation", "account_observation",
    }
    if not isinstance(route_policy, dict):
        # Legacy/no trusted route authority: keep selector proof
        # mandatory; provider/account observations are advisory
        # when present (pinned adapter cannot prove them).
        required.discard("provider_observation")
        required.discard("account_observation")
        return required
    required_fields = route_policy.get("required_observations")
    if isinstance(required_fields, (list, set, tuple)):
        # Explicit policy wins (only known names).
        known = {
            "requested", "selected_before", "selected_after",
            "provider_observation", "account_observation",
        }
        return {name for name in required_fields if name in known} | {
            "requested", "selected_before", "selected_after"
        }
    bindings = route_policy.get("permitted_bindings")
    if isinstance(bindings, list) and bindings:
        # P12-RM02-F: provider/account observations are mandatory only
        # when a permitted binding actually constrains that field.
        # (Previously any non-empty bindings required both; that
        # over-requirement made every authority-bound route hold
        # under the pinned adapter. P12-RM07-F further validates
        # this policy surface.)
        required.discard("provider_observation")
        required.discard("account_observation")
        for binding in bindings:
            if isinstance(binding, dict):
                if "provider" in binding:
                    required.add("provider_observation")
                if "account" in binding:
                    required.add("account_observation")
        return required
    # Policy object present but no binding constraints: selector only.
    required.discard("provider_observation")
    required.discard("account_observation")
    return required


def unsupported_required_observations(route_policy=None, adapter_capabilities=None):
    """Required observations the adapter is known not to provide.

    Used before launch to reject unsupported routes when the
    limitation is known (no dispatch, no uncertain charge).
    """
    caps = PINNED_ADAPTER_CAPABILITIES if adapter_capabilities is None else adapter_capabilities
    unsupported = []
    for name in sorted(required_observations(route_policy)):
        if name in ("requested", "selected_before", "selected_after"):
            continue
        if not (isinstance(caps, dict) and caps.get(name) is True):
            unsupported.append(name)
    return unsupported


def _ident(value, default_namespace="selector"):
    if value is None:
        return None
    if isinstance(value, dict):
        raw = value.get("value")
        if not isinstance(raw, str) or not raw.strip():
            return None
        namespace = value.get("namespace")
        return raw, default_namespace if namespace is None else namespace
    if isinstance(value, str) and value.strip():
        return value, default_namespace
    return None


def evaluate_identity(admission, report, receipt_status="completed", route_policy=None, adapter_capabilities=None):
    """Return (verdict, violations, missing) for one execution report.

    verdict is identity_confirmed, identity_violation, or
    insufficient_evidence. Violations outrank missing proof.
    route_policy is the trusted route authority/policy; it
    determines which observations are mandatory. adapter_capabilities
    declares what the pinned adapter can prove (known limitations).
    """
    violations = []
    missing = []
    if report is None:
        return "insufficient_evidence", [], ["report_missing"]
    if not isinstance(report, dict):
        return "insufficient_evidence", [], ["malformed_report"]

    report_status = report.get("status")
    if (
        report_status is not None
        and receipt_status is not None
        and report_status != receipt_status
    ):
        missing.append("contradictory_report")

    selector = admission.get("selector") if isinstance(admission, dict) else None
    required = required_observations(route_policy)
    caps = PINNED_ADAPTER_CAPABILITIES if adapter_capabilities is None else adapter_capabilities
    namespace_seen = False

    def compare_selector(field, raw):
        nonlocal namespace_seen
        ident = _ident(raw, default_namespace="selector")
        if ident is None:
            missing.append(f"{field}_missing")
            return
        value, namespace = ident
        if namespace != "selector":
            if not namespace_seen:
                missing.append("incompatible_namespace")
                namespace_seen = True
            return
        if value != selector:
            violations.append(f"{field}_mismatch")

    model_selection = report.get("model_selection")
    if model_selection is not None and not isinstance(model_selection, dict):
        missing.append("malformed_report")
        model_selection = {}
    if model_selection is None:
        model_selection = {}

    for field in ("requested", "selected_before", "selected_after"):
        compare_selector(field, model_selection.get(field))

    # Effective identity: a selector-namespace dict compares
    # directly; a bare/dict native label is advisory (Delegist's
    # exact-ID policy already adjudicates it into compliance /
    # first_effective_mismatch). A present label that differs
    # while the policy did not fire is unverified, not proof.
    if (
        model_selection.get("compliance") is not None
        and not isinstance(model_selection.get("compliance"), str)
    ):
        missing.append("malformed_report")
    effective = model_selection.get("effective")
    if isinstance(effective, dict) and _ident(effective) is None:
        missing.append("malformed_report")
    elif isinstance(effective, dict):
        ident = _ident(effective)
        if ident is not None and ident[1] == "selector" and ident[0] != selector:
            violations.append("effective_mismatch")
    elif isinstance(effective, str) and effective.strip() and effective != selector:
        if not (
            model_selection.get("compliance") == "violation"
            or model_selection.get("first_effective_mismatch") is True
            or (
                isinstance(model_selection.get("first_effective_mismatch"), str)
                and model_selection.get("first_effective_mismatch").strip()
            )
        ):
            missing.append("effective_unverified")

    if model_selection.get("compliance") == "violation":
        violations.append("compliance_violation")
    flag = model_selection.get("first_effective_mismatch")
    if flag is True or (isinstance(flag, str) and flag.strip()):
        violations.append("first_effective_mismatch")
    elif flag is not None and flag is not False:
        missing.append("malformed_report")

    usage = report.get("worker_usage")
    if usage is not None and not isinstance(usage, dict):
        missing.append("malformed_report")
    elif isinstance(usage, dict) and usage.get("requested_model") is not None:
        compare_selector("usage_requested_model", usage.get("requested_model"))

    # Provider/account observations (RM07): mandatory when the
    # trusted route policy requires them. Never infer an observed
    # identity from the admission claim. A required but missing
    # observation is insufficient evidence (missing required
    # observation) — not confirmation and not a substitution.
    # When the adapter is known unable to produce a required
    # observation, record it as unsupported by the adapter so the
    # caller can reject before launch / hold without guessing.
    # Observations present in incompatible namespaces are
    # insufficient evidence, never a mismatch.
    admission = admission if isinstance(admission, dict) else {}
    for field, key in (
        ("provider", "provider_observation"),
        ("account", "account_observation"),
    ):
        observation_present = key in report and report.get(key) is not None
        required_here = key in required
        if not observation_present:
            if required_here:
                if not (isinstance(caps, dict) and caps.get(key) is True):
                    missing.append(f"{key}_unsupported_by_adapter")
                else:
                    missing.append(f"{key}_missing")
            # Not required: absence is unavailable evidence; never
            # manufactured from admission.
            continue
        raw = report.get(key)
        ident = _ident(raw, default_namespace=field)
        if ident is None:
            missing.append("malformed_report")
            continue
        value, namespace = ident
        if namespace != field:
            if not namespace_seen:
                missing.append("incompatible_namespace")
                namespace_seen = True
            continue
        # Compare to the route-policy/admission-bound identity.
        expected = admission.get(field)
        if value != expected:
            violations.append(f"{field}_mismatch")

    if violations:
        return "identity_violation", violations, missing
    if missing:
        return "insufficient_evidence", violations, missing
    return "identity_confirmed", violations, missing
