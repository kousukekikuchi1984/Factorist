"""Post-execution model identity verdicts (P12-Q, D4).

Pure evaluator implementing docs/model-identity-verdict.md as
amended by the pinned Delegist report contract
(docs/worker-usage.md at the pinned revision): `selected_before`
and `selected_after` are configuration IDs in the selector
namespace; `effective` is a native assistant label (Claude
same-session usage only) whose exact-ID adjudication Delegist
already records via `compliance`/`first_effective_mismatch`, so a
differing bare label alone cannot diagnose substitution;
provider/account observations are evaluated when the report
carries them and are otherwise unavailable in pinned reports
(never manufactured). A completed receipt or a present report
alone never implies acceptance.
"""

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


def evaluate_identity(admission, report, receipt_status="completed"):
    """Return (verdict, violations, missing) for one execution report.

    verdict is identity_confirmed, identity_violation, or
    insufficient_evidence. Violations outrank missing proof.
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

    # Provider/account observations: evaluated when the report
    # carries them; pinned reports may not provide them at all,
    # in which case they are unavailable evidence (documented),
    # never manufactured from the admission claim.
    admission = admission if isinstance(admission, dict) else {}
    for field, key in (
        ("provider", "provider_observation"),
        ("account", "account_observation"),
    ):
        if key not in report or report.get(key) is None:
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
        if value != admission.get(field):
            violations.append(f"{field}_mismatch")

    if violations:
        return "identity_violation", violations, missing
    if missing:
        return "insufficient_evidence", violations, missing
    return "identity_confirmed", violations, missing
