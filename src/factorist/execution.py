"""One isolated Delegist attempt (P06).

Admission (P05) reserved the slot and recorded dispatch intent.
Execution revalidates authorization, pause, selector, and target
state, records the attempt before crossing the process boundary,
invokes the real Delegist CLI exactly once against an isolated
copy of the trial target, then classifies the receipt — keeping
dispatcher exit, adapter exit, execution status, selector/identity
evidence, path authorization, and patch digests as separate fields.
Anything uncertain is held; nothing is retried here (P07 owns
reconciliation/disposition). Launch counts are always verifiable
outside the host (the adapter's own launch log in the runner).
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .approvals import _digest as _approvals_digest
from .freshness import evaluate_freshness
from .identity import evaluate_identity, unsupported_required_observations
from .store import (
    AdmissionDenied,
    ChangedPayload,
    DuplicateRequest,
    InvalidPayload,
    SelectorMismatch,
    StoreError,
    authorize,
    payload_digest,
    route_authority_digest,
    validate_route_authority,
)

RECEIPT_EXIT = {"completed": 0, "failed": 1, "unknown": 2}
HEX = re.compile(r"\A[0-9a-f]+\Z")


class DelegistAdapter:
    """Runs the pinned Delegist binary exactly once per call.

    P12-RM06-F1: the pinned binary is opaque below this boundary —
    one invocation may contain many provider requests and no
    per-request count is observable here. Controlled (allowance-
    reserved) routes therefore refuse before launch unless a
    host binding verifies enforceable egress for a
    host-controlled implementation (P12-TB03 below).

    P12-TB03: the real pinned Delegist CLI remains an unsupported
    route for controlled dispatch. It exposes no mediated sender
    hook and carries no host-verified version-specific bound, so
    no HostAdapterBinding can authorize it; controlled routes
    dispatching through it are held (fanout_unenforceable) with
    zero invocations. A future route becomes admissible only
    with a host-controlled implementation whose every request is
    exclusively mediated, or a separately verified bounded
    guarantee bound by the host to the exact version.
    """

    fanout_enforcement = "opaque"

    def __init__(self, binary):
        self.binary = str(binary)

    def run_once(self, argv, env, timeout=600):
        return subprocess.run(
            argv, capture_output=True, text=True, env=env, timeout=timeout
        )


def _digest_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def tree_snapshot(root):
    """Map relative path -> content identity for every tree entry.

    Regular files digest to sha256; symlinks record their target;
    other types record their mode. ``.git`` is summarized as one
    entry over HEAD/config/hooks so repository tampering is visible
    without hashing the whole object store.
    """
    root = Path(root)
    snapshot = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root)
        if ".git" in rel_dir.parts:
            dirnames[:] = []
            continue
        if ".git" in dirnames:
            dirnames.remove(".git")
            if rel_dir != Path("."):
                snapshot[(rel_dir / ".git").as_posix()] = "gitdir"
        for name in list(dirnames):
            path = Path(dirpath) / name
            if path.is_symlink():
                snapshot[path.relative_to(root).as_posix()] = f"symlink:{os.readlink(path)}"
                dirnames.remove(name)
        for name in filenames:
            path = Path(dirpath) / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                snapshot[relative] = f"symlink:{os.readlink(path)}"
            elif path.is_file():
                snapshot[relative] = _digest_file(path)
            else:
                snapshot[relative] = f"other:{oct(path.lstat().st_mode)}"
    git_dir = root / ".git"
    if git_dir.is_symlink():
        snapshot[".git"] = f"symlink:{os.readlink(git_dir)}"
    elif git_dir.is_dir():
        digest = hashlib.sha256()
        watched = [git_dir / "HEAD", git_dir / "config"]
        hooks = git_dir / "hooks"
        if hooks.is_dir():
            watched.extend(sorted(p for p in hooks.rglob("*") if p.is_file()))
        for path in watched:
            if path.is_file() and not path.is_symlink():
                digest.update(path.relative_to(root).as_posix().encode())
                digest.update(path.read_bytes())
        snapshot[".git"] = digest.hexdigest()
    elif git_dir.is_file():
        snapshot[".git"] = _digest_file(git_dir)
    return snapshot


def _tree_digest(snapshot):
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _git(root, args):
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def _attempt_root_key(plan_id, work_id, admission_id=""):
    return re.sub(
        r"[^A-Za-z0-9._-]", "-", f"{plan_id}-{work_id}-{admission_id}"
    ) + "-" + hashlib.sha256(f"{plan_id}|{work_id}|{admission_id}".encode()).hexdigest()[:8]


def _path_allowed(path, allowed):
    for entry in allowed:
        if entry.endswith("/"):
            if path.startswith(entry):
                return True
        elif path == entry:
            return True
    return False


# Gate-decision token: ExecutionService (the final gate) passes a
# precomputed fanout_capability into CountingSender with this token;
# any capability supplied without it is ignored (opaque). The token
# is an accidental-misuse defense only — it is a module global any
# in-process code can import, not an authentication boundary (see
# docs/trust-boundaries.md §1 on in-process limits).
_GATE_DECISION_TOKEN = object()


@dataclass(frozen=True)
class HostAdapterBinding:
    """Host-controlled enforcement binding (TB03).

    Authority comes from this host record — never from adapter
    attributes, declarations, observers, or setters. The binding
    names the concrete installed implementation exactly as the
    protected admission record persists it (see
    ``AdmissionService.admit`` / the ``admissions`` table):
    ``launcher_agent`` (the approved ``--agent`` route),
    ``adapter_executable`` (the concrete adapter executable from
    the trusted catalog), and ``adapter_version`` (the exact
    catalog version). ``fanout_enforcement`` is the host's own
    verified egress scope for that identity:

    - ``"mediated"``: the host guarantees every internal request
      of this implementation is exclusively mediated through the
      host-installed CountingSender capability to the host-owned
      sink guard.
    - ``"bounded"``: the host guarantees at most
      ``max_internal_requests_per_invocation`` internal requests
      per invocation for this exact version (separately verified,
      version-specific enforcement covering every request).
    - ``"opaque"`` (default): no enforceable egress; controlled
      routes through this identity are held before invocation.
    """

    launcher_agent: str
    adapter_executable: str
    adapter_version: str
    fanout_enforcement: str = "opaque"  # mediated|bounded|opaque
    max_internal_requests_per_invocation: int | None = None

    def __post_init__(self):
        for field in ("launcher_agent", "adapter_executable", "adapter_version"):
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"HostAdapterBinding.{field} must be a non-empty string")
        if self.fanout_enforcement not in ("mediated", "bounded", "opaque"):
            raise ValueError("HostAdapterBinding.fanout_enforcement must be mediated, bounded, or opaque")
        if self.fanout_enforcement == "bounded":
            guaranteed = self.max_internal_requests_per_invocation
            if not isinstance(guaranteed, int) or isinstance(guaranteed, bool) or guaranteed < 1:
                raise ValueError("bounded HostAdapterBinding requires max_internal_requests_per_invocation >= 1")


def adapter_fanout_capability(adapter, host_binding=None, *, admission=None):
    """Classify adapter fan-out evidence (P12-RM06-F1/AC01/TB03).

    Returns (mode, guaranteed_max):
    - ("mediated", None): the host binding authorizes mediated
      egress for this exact launcher/executable/version and the
      concrete adapter exposes the host-wired sender hook.
    - ("bounded", N): the host binding authorizes a bounded
      guarantee for this exact launcher/executable/version.
    - ("opaque", None): no host-verified enforceable evidence.

    Adapter-declared attributes (``fanout_enforcement``,
    ``max_internal_requests_per_invocation``, observers, setters)
    never grant trust; they are not consulted. ``admission`` (the
    protected admission row, always supplied by the
    ExecutionService gate) is REQUIRED for any non-opaque result:
    the binding must match its persisted ``launcher_agent`` /
    ``adapter_executable`` / ``adapter_version`` exactly, and the
    concrete adapter's own ``adapter_version`` must equal the
    bound version. Any drift, missing field, or mismatch —
    including a missing admission row — is opaque (held before
    invocation).
    """
    binding = host_binding
    if not isinstance(binding, HostAdapterBinding):
        return "opaque", None
    if not isinstance(admission, dict):
        return "opaque", None
    # Defensive revalidation: a frozen dataclass can still be
    # rebuilt via object.__setattr__; never trust a malformed record.
    for value in (binding.launcher_agent, binding.adapter_executable, binding.adapter_version):
        if not isinstance(value, str) or not value.strip():
            return "opaque", None
    if binding.launcher_agent != admission.get("launcher_agent"):
        return "opaque", None
    if binding.adapter_executable != admission.get("adapter_executable"):
        return "opaque", None
    if binding.adapter_version != admission.get("adapter_version"):
        return "opaque", None
    version = getattr(adapter, "adapter_version", None)
    if not isinstance(version, str) or version != binding.adapter_version:
        return "opaque", None
    mode = binding.fanout_enforcement
    if mode == "mediated" and callable(getattr(adapter, "set_internal_sender", None)):
        return "mediated", None
    if mode == "bounded":
        guaranteed = binding.max_internal_requests_per_invocation
        if isinstance(guaranteed, int) and not isinstance(guaranteed, bool) and guaranteed >= 1:
            return "bounded", guaranteed
    return "opaque", None


class _BoundedSink:
    """Host-owned sink guard (P12-AC01).

    Independent upper bound at the sink itself so a direct call
    (bypassing the sender capability) is also refused. The sink is
    owned by the host, not exposed to the adapter.
    """

    def __init__(self, bound, sink=None):
        self._bound = bound
        self._sink = sink
        self.delivered = 0

    def __call__(self, payload=None):
        if self._bound is not None and self.delivered >= self._bound:
            raise FanoutExceeded(
                f"sink delivery {self.delivered + 1} exceeds proven bound {self._bound}"
            )
        self.delivered += 1
        if self._sink is not None:
            return self._sink(payload)
        return payload


class CountingSender:
    """Trusted sender boundary (P12-RM06/RM06-F1/AC01).

    Counts adapter invocations itself. For mediated adapters,
    every internal request must go through the narrow send
    capability installed by the host; the bound is enforced before
    forwarding to the host-owned sink. The adapter is handed only
    that send callable — not the sender object or sink directly.
    Arbitrary in-process code can still inspect Python internals
    (e.g. closure cells); confinement is NOT claimed (see
    docs/trust-boundaries.md §1) — only host-installed
    implementations are admitted. Observer-hook-only reporting is
    not accepted as enforceable evidence (AC01).
    """

    __slots__ = (
        "_adapter", "binary", "_bound", "count", "internal_sends",
        "_sender_used", "_sender_wired", "_on_invoke", "_sink", "_mode",
        "_cap_max", "_send_capability", "_attempted", "_delivered", "_refused",
    )

    def __init__(self, adapter, bound, on_invoke=None, sink=None,
                 host_binding=None, admission=None, *, fanout_capability=None,
                 _gate_token=None):
        self._adapter = adapter
        self.binary = getattr(adapter, "binary", None)
        self._bound = bound
        self.count = 0
        self.internal_sends = 0
        self._sender_used = False
        self._sender_wired = False
        self._attempted = 0
        self._delivered = 0
        self._refused = 0
        self._on_invoke = on_invoke
        # TB03: carry ONE consistent protected decision, computed by
        # the final gate (ExecutionService passes fanout_capability
        # with the module gate token) or derived here from the same
        # host binding + admission. A fanout_capability supplied
        # without the gate token is ignored (opaque): the token is
        # an accidental-misuse defense, not authentication against
        # in-process code (trust-boundaries §1). Adapter
        # declarations alone never yield a mediated/bounded mode.
        if fanout_capability is not None and _gate_token is _GATE_DECISION_TOKEN:
            mode, cap_max = fanout_capability
            if mode not in ("mediated", "bounded"):
                mode, cap_max = "opaque", None
            elif mode == "bounded" and not (
                isinstance(cap_max, int) and not isinstance(cap_max, bool) and cap_max >= 1
            ):
                mode, cap_max = "opaque", None
            self._mode, self._cap_max = mode, cap_max if mode == "bounded" else None
        else:
            self._mode, self._cap_max = adapter_fanout_capability(
                adapter, host_binding, admission=admission
            )
        # Host-owned sink guard: independent upper bound even if a
        # caller somehow reaches it directly. In bounded mode the
        # guard carries the tighter of reservation bound and the
        # host guarantee (defense in depth behind _send).
        sink_bound = bound
        if self._mode == "bounded" and self._cap_max is not None:
            sink_bound = self._cap_max if sink_bound is None else min(sink_bound, self._cap_max)
        self._sink = _BoundedSink(sink_bound, sink)
        self._send_capability = self._make_send_capability()

    @property
    def fanout_mode(self):
        """Protected capability mode carried from the gate (TB03)."""
        return self._mode

    @property
    def cap_max(self):
        """Host-verified bounded maximum, or None when not bounded."""
        return self._cap_max

    @property
    def bound(self):
        return self._bound

    @property
    def enforceable(self):
        return self._bound is not None

    @property
    def observed_internal_calls(self):
        """Actual internal sends when mediated, else invocations."""
        return self.internal_sends if self._mode == "mediated" else self.count

    @property
    def known_internal_sends(self):
        """Known internal send count, or None when unknown.

        TB04: for mediated adapters this is the count of sends
        admitted past the limit check and recorded before crossing
        to the sink (attempted-known; crash-conservative). It is
        never derived from, and must not be treated as, endpoint
        arrivals — arrivals are counted only at the independent
        sink (``delivered_sends`` here counts returns from it).
        """
        if self._mode == "mediated":
            return self.internal_sends
        return None

    @property
    def attempted_sends(self):
        """Send-capability entries, including refused attempts (TB04)."""
        return self._attempted

    @property
    def delivered_sends(self):
        """Sends whose sink call returned successfully (TB04)."""
        return self._delivered

    @property
    def refused_sends(self):
        """Attempts refused by the limit/sink guard before delivery (TB04)."""
        return self._refused

    def _make_send_capability(self):
        # Narrow closure: no access to sender internals/sink object.
        def send(payload=None):
            return self._send(payload)
        return send

    def _send(self, payload=None):
        """Mediated internal send: enforce bound, then forward.

        TB04 counters: ``attempted`` counts every capability entry;
        ``refused`` counts limit/guard refusals before delivery;
        ``delivered`` counts only sink calls that return (an
        interrupted response after the endpoint recorded arrival
        therefore leaves delivered unchanged while the independent
        endpoint count advances — the divergence is observable,
        never silently reconciled). The durable marker records the
        admitted-send count before crossing (crash-conservative).
        """
        self._attempted += 1
        # TB03 defense in depth: in bounded mode the host guarantee
        # (_cap_max) is enforced as well as the reservation bound;
        # the tighter of the two limits applies.
        limit = self._bound
        if self._mode == "bounded" and self._cap_max is not None:
            limit = self._cap_max if limit is None else min(limit, self._cap_max)
        if limit is not None and self.internal_sends >= limit:
            self._refused += 1
            raise FanoutExceeded(
                f"internal send {self.internal_sends + 1} exceeds proven bound {limit}"
            )
        self.internal_sends += 1
        self._sender_used = True
        if self._on_invoke is not None:
            # Only mediated mode provides per-send known evidence in
            # the durable record; bounded/opaque remain unknown.
            known = self._mode == "mediated"
            try:
                self._on_invoke(self.internal_sends, internal_sends_known=known)
            except TypeError:
                # Old 1-arg hook: only report the mediated (known) case.
                if known:
                    self._on_invoke(self.internal_sends)
        try:
            result = self._sink(payload)
        except FanoutExceeded:
            self._refused += 1
            raise
        self._delivered += 1
        return result

    # Compatibility for direct unit tests only.
    def send(self, payload=None):
        return self._send(payload)

    def note_internal_send(self):
        return self._send(None)

    def run_once(self, argv, env, timeout=600):
        if self._bound is not None and self.count >= self._bound:
            raise FanoutExceeded(
                f"internal call {self.count + 1} exceeds proven bound {self._bound}"
            )
        self.count += 1
        # Mediated markers come only from actual internal sends;
        # the invocation marker would falsely claim a send that
        # may never occur.
        if self._mode != "mediated" and self._on_invoke is not None:
            # Invocation observed; internal send count remains unknown.
            try:
                self._on_invoke(self.count, internal_sends_known=False)
            except TypeError:
                self._on_invoke(self.count)
        if not self._sender_wired:
            self._sender_wired = True
            setter = getattr(self._adapter, "set_internal_sender", None)
            if callable(setter):
                # Pass only the narrow capability, never the sender.
                setter(self._send_capability)
        return self._adapter.run_once(argv, env, timeout=timeout)


class FanoutExceeded(Exception):
    """Raised before an over-bound internal call reaches the sender."""


class ExecutionService:
    def __init__(
        self,
        store,
        delegist_adapter,
        target_root,
        adapter_executable_path,
        workspaces_root,
        max_snapshot_age_seconds=None,
        trusted_now_fn=None,
        synthetic_clock=False,
        host_adapter_binding=None,
        fault_hook=None,
    ):
        # P12-N: optional freshness policy for the pre-dispatch
        # revalidation. When configured (or when the payload
        # carries freshness evidence), stale/missing evidence
        # denies before any workspace is created or launch occurs.
        self.max_snapshot_age_seconds = max_snapshot_age_seconds
        # P12-RM03/RM03-F: trusted clock for dispatch freshness checks.
        # Modes (exactly one decision source per read):
        # - trusted_now_fn callable: fresh reading per gate (CLI live
        #   UTC by default; injected synthetic clocks in tests).
        # - synthetic_clock=True: deterministic caller `now` reuse,
        #   confined to explicitly synthetic operations.
        # - default: live UTC clock, read fresh at the last launch
        #   decision (never the frozen caller timestamp).
        # The clock is read once per gate (early and launch-boundary),
        # so an advancing clock can differ between the two reads.
        if trusted_now_fn is not None and not callable(trusted_now_fn):
            raise ValueError("trusted_now_fn must be callable")
        self._trusted_now_fn = trusted_now_fn
        self._synthetic_clock = bool(synthetic_clock)
        self.host_adapter_binding = host_adapter_binding
        self._fault_hook = fault_hook or (lambda point: None)
        # delegist_adapter: object with .run_once(argv, env, timeout) and
        # optionally .binary. Real CLI in production; fake in unit tests.
        # Roots are resolved absolute: HOME/PATH handed to the adapter
        # must not depend on the worker's cwd.
        self.store = store
        self.adapter = delegist_adapter
        self.target_root = Path(target_root).resolve()
        self.adapter_executable_path = Path(adapter_executable_path).resolve()
        self.workspaces_root = Path(workspaces_root).resolve()

    def _launch_now(self, now):
        """Trusted clock value for the launch-boundary recheck.

        Invalid/absent readings flow into evaluate_freshness, which
        denies with admission_time_invalid (fail closed, no launch).
        """
        if self._trusted_now_fn is not None:
            return self._trusted_now_fn()
        if self._synthetic_clock:
            return now
        from datetime import datetime, timezone

        return datetime.now(timezone.utc)

    def _recheck_freshness_at_launch(self, payload, now, admission):
        """Re-evaluate freshness at the sender boundary (RM03).

        Returns an AdmissionDenied (not raised) or None. The
        persisted admission bound is authoritative; a service
        bound only applies when the admission recorded none.
        """
        freshness_evidence = payload.get("freshness_evidence")
        admitted_bound = admission.get("max_snapshot_age_seconds")
        effective_bound = (
            admitted_bound if admitted_bound is not None else self.max_snapshot_age_seconds
        )
        if freshness_evidence is None and effective_bound is None:
            return None
        if not isinstance(freshness_evidence, dict):
            return AdmissionDenied(
                "freshness evidence is required before dispatch",
                reason="freshness_evidence_missing",
            )
        outcome, reasons = evaluate_freshness(
            max_age_seconds=effective_bound,
            evaluation_time=freshness_evidence.get("evaluated_at"),
            admission_time=self._launch_now(now),
            availability=freshness_evidence.get("availability"),
            discovery=freshness_evidence.get("discovery"),
            operator_list=freshness_evidence.get("operator_list"),
            resource=admission["resource"],
        )
        if outcome == "deny":
            return AdmissionDenied(
                "stale or unavailable route evidence at dispatch: " + ", ".join(reasons),
                reason=reasons[0],
            )
        return None

    def execute(self, actor, command_id, payload, now, reason=None, internal_sink=None):
        if not isinstance(payload, dict):
            raise self.store._deny(
                actor, command_id, now, InvalidPayload("execute payload must be an object")
            )
        for field in ("admission_id", "plan_id", "work_id", "product_id"):
            if not (isinstance(payload.get(field), str) and payload[field].strip()):
                raise self.store._deny(
                    actor, command_id, now,
                    InvalidPayload(f"payload.{field} must be a non-empty string"),
                )
        try:
            authorize(actor, "execute", payload["product_id"], now)
        except Exception as exc:
            raise self.store._deny(actor, command_id, now, exc) from exc
        caller_digest = payload_digest(payload, 0)
        prior = self.store.find_command_outcome(actor, command_id)
        if prior is not None:
            if prior["payload_digest"] != caller_digest:
                raise self.store._deny(
                    actor, command_id, now,
                    ChangedPayload(
                        f"command {command_id} already used with a changed payload"
                    ),
                )
            attempt = self.store.attempt_by_sequence(prior["outcome_sequence"])
            if attempt is None:
                raise self.store._deny(
                    actor, command_id, now,
                    ChangedPayload(
                        f"command {command_id} was already used for another operation"
                    ),
                )
            # P12-AC02: preserve launch/invocation/send evidence independently.
            # Never derive zero or launch count from another counter.
            launch_state = attempt.get("launch_state")
            invocation_state = attempt.get("invocation_state")
            internal_sends = attempt.get("internal_sends")
            if launch_state == "confirmed" or invocation_state in ("confirmed", "intent"):
                attempt["launches"] = 1
            elif launch_state == "none":
                attempt["launches"] = 0
            elif launch_state == "intent":
                attempt["launches"] = 1
            else:
                # Unknown legacy evidence: preserve uncertainty.
                # Do NOT coerce to 0 or 1.
                attempt["launches"] = None
            # Keep internal_sends unknown when unknown (no derivation from counters).
            if internal_sends is None:
                attempt["internal_sends"] = None
            else:
                attempt["internal_sends"] = internal_sends
            return {**attempt, "replayed": True}
        admission = self.store.get_admission(actor, payload["admission_id"], now)
        if (
            admission["plan_id"] != payload["plan_id"]
            or admission["work_id"] != payload["work_id"]
            or admission["product_id"] != payload["product_id"]
        ):
            from .store import NotFound

            raise self.store._deny(
                actor, command_id, now, NotFound("admission not found")
            )
        plan = self.store.get_plan(actor, payload["plan_id"], now)
        target = payload.get("target")
        if not isinstance(target, dict):
            raise self.store._deny(
                actor, command_id, now,
                InvalidPayload("payload.target {repo, base_commit} is required"),
            )
        if _approvals_digest({"target": target}) != plan["target_digest"]:
            raise self.store._deny(
                actor, command_id, now,
                AdmissionDenied(
                    "target does not match the approved plan target",
                    reason="target_mismatch",
                ),
            )
        selector = payload.get("selector") or admission["selector"]
        if selector != admission["selector"]:
            raise self.store._deny(
                actor, command_id, now,
                SelectorMismatch(
                    f"requested selector {selector!r} != admitted {admission['selector']!r}"
                ),
            )
        authorization = self.store.run_authorization(
            payload["work_id"], plan_id=payload["plan_id"]
        )
        if not authorization["authorized"]:
            raise self.store._deny(
                actor, command_id, now,
                AdmissionDenied(
                    f"run not authorized: {authorization['reason']}",
                    reason=authorization["reason"],
                ),
            )
        if self.store.is_paused(payload["product_id"]):
            raise self.store._deny(
                actor, command_id, now,
                AdmissionDenied("admission paused for this product", reason="paused"),
            )
        intent = self.store.get_intent_by_admission(admission["admission_id"])
        if intent is None or intent["state"] != "prepared":
            raise self.store._deny(
                actor, command_id, now,
                DuplicateRequest("dispatch intent is not in prepared state"),
            )
        existing_attempt = self.store.find_attempt_by_work(
            payload["plan_id"], payload["work_id"]
        )
        if existing_attempt is not None and existing_attempt.get("disposition") != "never_started":
            raise self.store._deny(
                actor, command_id, now,
                DuplicateRequest("an attempt already exists for this work item"),
            )
        # P12-N/D6-D7 + P12-RM03: freshness revalidation before
        # dispatch (early gate here, and again at the sender
        # boundary after workspace preparation below, where the
        # trusted clock can have advanced). Denial occurs before
        # any workspace/attempt creation at this gate, so no
        # launch occurs and the prepared intent stays for the
        # never-started/reconciliation path.
        denial = self._recheck_freshness_at_launch(payload, now, admission)
        if denial is not None:
            raise self.store._deny(actor, command_id, now, denial)
        # P12-P: serialized threshold/fan-out gate against dispatch.
        # The gate reads current balances under BEGIN IMMEDIATE;
        # the attempt's own bound is already counted outstanding.
        # The lock releases before workspace creation/launch, so
        # concurrent admissions/settlements in between can still
        # move projected totals (bounded by their reservations,
        # except overrun settlements).
        # P12-RM06: the caller-supplied internal_calls estimate is
        # NOT proof and is no longer consulted here. The proven
        # bound comes from the reservation row; enforcement is
        # the CountingSender at the adapter boundary below.
        # P12-RM06-F1: caller estimates remain advisory for magnitude,
        # but malformed values deny consistently (service and CLI
        # share this path; the store gate denies the same way).
        _claimed = payload.get("internal_calls")
        if _claimed is not None and not (
            isinstance(_claimed, int)
            and not isinstance(_claimed, bool)
            and 0 <= _claimed <= 2**63 - 1
        ):
            raise self.store._deny(
                actor, command_id, now,
                AdmissionDenied(
                    "caller internal_calls estimate is malformed",
                    reason="fanout_malformed",
                ),
            )
        gate = self.store.allowance_dispatch_gate(
            actor,
            admission["admission_id"],
            now=now,
        )
        allowance_denial_reason = None
        if gate["outcome"] == "deny":
            if gate["reason"] == "allowance_authorization_missing":
                # P12-RM01-F: defer to a post-prepare held classification
                # (below) so the attempt exists and never-started
                # reconciliation can free the slot/reservation. Other
                # gate denials keep the early raise.
                allowance_denial_reason = gate["reason"]
            else:
                raise self.store._deny(
                    actor, command_id, now,
                    AdmissionDenied(
                        "allowance dispatch gate denied execution",
                        reason=gate["reason"],
                    ),
                )

        expected_base = target.get("base_commit")
        if not (
            isinstance(expected_base, str)
            and HEX.match(expected_base)
            and len(expected_base) in (40, 64)
            and isinstance(target.get("repo"), str)
            and target["repo"].strip()
        ):
            raise self.store._deny(
                actor, command_id, now,
                InvalidPayload("payload.target.base_commit must be a full commit ID"),
            )
        if payload.get("expected_base_commit") not in (None, expected_base):
            raise self.store._deny(
                actor, command_id, now,
                InvalidPayload("payload.expected_base_commit disagrees with payload.target"),
            )
        if isinstance(target.get("allowed_paths"), list) and (
            payload.get("allowed_paths") not in (None, target["allowed_paths"])
        ):
            raise self.store._deny(
                actor, command_id, now,
                AdmissionDenied(
                    "allowed_paths do not match the approved plan target",
                    reason="allowlist_mismatch",
                ),
            )
        code, head, _err = _git(self.target_root, ["rev-parse", "HEAD"])
        if code != 0:
            raise self.store._deny(
                actor, command_id, now,
                AdmissionDenied("trial target is not a git checkout", reason="target_not_git"),
            )
        if head != expected_base:
            raise self.store._deny(
                actor, command_id, now,
                AdmissionDenied(
                    "trial target HEAD does not match the expected base commit",
                    reason="base_commit_mismatch",
                ),
            )
        code, status, _err = _git(self.target_root, ["status", "--porcelain"])
        if code != 0 or status:
            raise self.store._deny(
                actor, command_id, now,
                AdmissionDenied("trial target is not clean", reason="target_not_clean"),
            )
        allowed_paths = payload.get("allowed_paths")
        if allowed_paths is None:
            allowed_paths = []
        if not isinstance(allowed_paths, list) or not all(
            isinstance(p, str) and p.strip() for p in allowed_paths
        ):
            raise self.store._deny(
                actor, command_id, now,
                InvalidPayload("payload.allowed_paths must be a list of strings"),
            )
        timeout = payload.get("timeout_seconds", 600)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            raise self.store._deny(
                actor, command_id, now,
                InvalidPayload("payload.timeout_seconds must be a positive integer"),
            )

        delegist_binary = getattr(self.adapter, "binary", None)
        if not delegist_binary or not (
            Path(delegist_binary).is_file() and os.access(delegist_binary, os.X_OK)
        ):
            raise self.store._deny(
                actor, command_id, now,
                AdmissionDenied(
                    "Delegist binary is not configured or not executable",
                    reason="adapter_not_configured",
                ),
            )
        # Validate everything fallible before creating the workspace, so
        # a pre-launch failure never bricks the work item.
        prompt_text = payload.get("prompt")
        if prompt_text is not None and not isinstance(prompt_text, str):
            raise self.store._deny(
                actor, command_id, now,
                InvalidPayload("payload.prompt must be a string"),
            )
        if not self.adapter_executable_path.is_file():
            raise self.store._deny(
                actor, command_id, now,
                AdmissionDenied(
                    "adapter executable is not configured or missing",
                    reason="adapter_not_configured",
                ),
            )
        adapter_name = admission["adapter_executable"]
        if Path(adapter_name).name != adapter_name or adapter_name in ("", ".", ".."):
            raise self.store._deny(
                actor, command_id, now,
                AdmissionDenied(
                    "adapter executable name is unsafe", reason="adapter_not_configured"
                ),
            )
        attempt_root = self._attempt_root(payload["plan_id"], payload["work_id"], admission["admission_id"])
        if attempt_root.exists():
            raise self.store._deny(
                actor, command_id, now,
                DuplicateRequest("isolated attempt workspace already exists"),
            )
        worker = attempt_root / "worker"
        home = attempt_root / "home"
        bin_dir = attempt_root / "bin"
        prepared = None
        try:
            self.workspaces_root.mkdir(parents=True, exist_ok=True)
            shutil.copytree(self.target_root, worker)
            home.mkdir(parents=True)
            bin_dir.mkdir(parents=True)
            adapter_copy = bin_dir / adapter_name
            shutil.copy2(self.adapter_executable_path, adapter_copy)
            adapter_copy.chmod(0o755)
            prompt_path = attempt_root / "prompt.txt"
            prompt_path.write_text(
                prompt_text
                or (
                    "Implement the approved change in this isolated copy. "
                    f"Only modify: {', '.join(allowed_paths) or '(nothing)'}.\n"
                    "Preserve full commit IDs in storage.\n"
                ),
                encoding="utf-8",
            )
            before = tree_snapshot(worker)
            prepared = self.store.create_attempt_prepared(
                actor,
                command_id,
                {
                    "admission_id": admission["admission_id"],
                    "intent_id": intent["intent_id"],
                    "request_id": admission["request_id"],
                    "plan_id": payload["plan_id"],
                    "work_id": payload["work_id"],
                    "product_id": payload["product_id"],
                    "selector": selector,
                    "tree_digest_before": _tree_digest(before),
                    "base_commit": expected_base,
                    "allowed_paths": allowed_paths,
                },
                now,
                reason=reason,
                command_digest=caller_digest,
            )
        except BaseException:
            if prepared is None:
                shutil.rmtree(attempt_root, ignore_errors=True)
            raise
        if prepared.get("replayed"):
            current = self.store.attempt_by_sequence(prepared["sequence"])
            return {**current, "launches": 0, "replayed": True}
        attempt_id = prepared["attempt_id"]
        # P12-RM02-F: dispatch revalidates the protected route binding
        # (digest, approved account, constrained fields) against the
        # admission. Missing/mismatched authority holds before sender
        # with zero internal calls; the held attempt remains
        # reconcilable (never-started) exactly like other no-launch holds.
        route_hold = None
        _authority = plan.get("route_authority")
        if _authority is None:
            route_hold = "route_authority_missing"
        else:
            try:
                validate_route_authority(_authority)
            except Exception:
                route_hold = "route_authority_mismatch"
            else:
                if route_authority_digest(_authority) != plan.get("route_authority_digest"):
                    route_hold = "route_authority_mismatch"
                elif admission["account"] != _authority.get("approved_account"):
                    route_hold = "route_authority_mismatch"
                elif not any(
                    isinstance(b, dict) and b and all(
                        admission.get(field) == value
                        for field, value in b.items()
                    )
                    for b in (_authority.get("permitted_bindings") or [])
                ):
                    route_hold = "route_binding_not_permitted"
        if route_hold is not None:
            after = tree_snapshot(worker)
            classified = self.store.classify_attempt(
                actor,
                attempt_id,
                {
                    "product_id": payload["product_id"],
                    "state": "held",
                    "receipt_status": None,
                    "dispatcher_exit": None,
                    "adapter_exit": None,
                    "receipt_digest": None,
                    "report_ref": None,
                    "report_digest": None,
                    "identity_evidence": "missing",
                    "tree_digest_after": _tree_digest(after),
                    "patch_digest": hashlib.sha256(b"[]").hexdigest(),
                    "patch_paths": [],
                    "hold_reasons": [route_hold],
                    "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none",
                },
                now,
                reason=reason,
            )
            return {**classified, "launches": 0, "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none", "unauthorized_paths": []}
        if allowance_denial_reason is not None:
            after = tree_snapshot(worker)
            classified = self.store.classify_attempt(
                actor,
                attempt_id,
                {
                    "product_id": payload["product_id"],
                    "state": "held",
                    "receipt_status": None,
                    "dispatcher_exit": None,
                    "adapter_exit": None,
                    "receipt_digest": None,
                    "report_ref": None,
                    "report_digest": None,
                    "identity_evidence": "missing",
                    "tree_digest_after": _tree_digest(after),
                    "patch_digest": hashlib.sha256(b"[]").hexdigest(),
                    "patch_paths": [],
                    "hold_reasons": [allowance_denial_reason],
                    "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none",
                },
                now,
                reason=reason,
            )
            return {**classified, "launches": 0, "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none", "unauthorized_paths": []}
        # P12-RM07: reject unsupported routes before launch when the
        # trusted route policy requires observations the pinned adapter
        # cannot provide. Classified as held before sender invocation;
        # no adapter call occurs and internal_calls stays 0.
        route_policy = plan.get("route_authority")
        unsupported = unsupported_required_observations(route_policy)
        if unsupported:
            after = tree_snapshot(worker)
            classified = self.store.classify_attempt(
                actor,
                attempt_id,
                {
                    "product_id": payload["product_id"],
                    "state": "held",
                    "receipt_status": None,
                    "dispatcher_exit": None,
                    "adapter_exit": None,
                    "receipt_digest": None,
                    "report_ref": None,
                    "report_digest": None,
                    "identity_evidence": "missing",
                    "tree_digest_after": _tree_digest(after),
                    "patch_digest": hashlib.sha256(b"[]").hexdigest(),
                    "patch_paths": [],
                    "hold_reasons": ["identity_proof_unsupported", *[f"unsupported_{name}" for name in unsupported]],
                    "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none",
                },
                now,
                reason=reason,
            )
            return {**classified, "launches": 0, "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none", "unauthorized_paths": []}
        # P12-RM03: recheck freshness a second time at the sender
        # boundary, after workspace preparation, with the trusted
        # clock. A denial here classifies the prepared attempt as
        # held with the durable no-launch proof (zero launches,
        # receipt/dispatcher never crossed), preserves the
        # original receipt status (none), and stops before the
        # adapter is invoked. The reservation stays outstanding
        # until an authorized never_started reconciliation
        # releases it exactly once.
        launch_denial = self._recheck_freshness_at_launch(payload, now, admission)
        if launch_denial is not None:
            after = tree_snapshot(worker)
            classified = self.store.classify_attempt(
                actor,
                attempt_id,
                {
                    "product_id": payload["product_id"],
                    "state": "held",
                    "receipt_status": None,
                    "dispatcher_exit": None,
                    "adapter_exit": None,
                    "receipt_digest": None,
                    "report_ref": None,
                    "report_digest": None,
                    "identity_evidence": "missing",
                    "tree_digest_after": _tree_digest(after),
                    "patch_digest": hashlib.sha256(b"[]").hexdigest(),
                    "patch_paths": [],
                    "hold_reasons": [launch_denial.fields.get("reason", "freshness_denied")],
                    "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none",
                },
                now,
                reason=reason,
            )
            return {
                **classified,
                "launches": 0,
                "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none",
                "unauthorized_paths": [],
                "freshness_denied_at_launch": True,
            }
        # P12-RM06: trusted counting sender. When the reservation
        # carries a proven fan-out bound, wrap the adapter so the
        # host counts every sender invocation itself and refuses
        # the first excess call before it reaches the sender.
        # Reservations without a bound keep the plain adapter but
        # still count invocations (observed_calls below).
        reservation_row = self.store.get_allowance_reservation_by_admission(
            admission["admission_id"]
        )
        fanout_bound = reservation_row["request_bound"] if reservation_row else None
        # P12-RM06-F1/TB03: controlled routes (a reservation exists)
        # require enforceable per-request evidence before launch.
        # Authority is the host binding (exact launcher/executable/
        # version/egress) matched against the protected admission
        # row — never an adapter declaration. Opaque bindings and
        # bounded guarantees wider than the proven bound hold here
        # with zero invocations and zero arrivals.
        # Capability is derived whenever a host binding is present
        # (even on uncontrolled routes, preserving mediated send
        # accounting); the pre-invocation hold below applies only
        # to controlled (reserved) routes.
        cap_mode, cap_max = "opaque", None
        if reservation_row is not None or self.host_adapter_binding is not None:
            cap_mode, cap_max = adapter_fanout_capability(
                self.adapter, self.host_adapter_binding, admission=admission
            )
        if reservation_row is not None:
            if cap_mode == "opaque" or (cap_mode == "bounded" and fanout_bound is not None and fanout_bound < cap_max):
                after = tree_snapshot(worker)
                classified = self.store.classify_attempt(
                    actor,
                    attempt_id,
                    {
                        "product_id": payload["product_id"],
                        "state": "held",
                        "receipt_status": None,
                        "dispatcher_exit": None,
                        "adapter_exit": None,
                        "receipt_digest": None,
                        "report_ref": None,
                        "report_digest": None,
                        "identity_evidence": "missing",
                        "tree_digest_after": _tree_digest(after),
                        "patch_digest": hashlib.sha256(b"[]").hexdigest(),
                        "patch_paths": [],
                        "hold_reasons": ["fanout_unenforceable"],
                        "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none",
                    },
                    now,
                    reason=reason,
                )
                return {**classified, "launches": 0, "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none", "unauthorized_paths": []}

        def _record_invocation(count, _attempt_id=attempt_id, *, internal_sends_known=False):
            self.store.record_sender_invocation(
                actor, _attempt_id, count, now, internal_sends_known=internal_sends_known
            )

        # TB03: the sender carries the gate's single protected
        # decision (cap_mode/cap_max above); it never re-derives
        # trust from adapter attributes. Uncontrolled routes
        # without a binding keep opaque invocation counting; with
        # a binding they carry the same verified mode for
        # accounting, but no pre-invocation hold is applied.
        sender = CountingSender(
            self.adapter, fanout_bound, on_invoke=_record_invocation,
            sink=internal_sink,
            fanout_capability=(cap_mode or "opaque", cap_max),
            _gate_token=_GATE_DECISION_TOKEN,
        )
        # Stop-flag recheck immediately before crossing the boundary.
        current_attempt = self.store.attempt_by_sequence(prepared["sequence"]) or {}
        stop_requested = current_attempt.get("stop_requested_at") is not None
        if stop_requested or self.store.is_paused(payload["product_id"]):
            after = tree_snapshot(worker)
            classified = self.store.classify_attempt(
                    actor,
                    attempt_id,
                    {
                        "product_id": payload["product_id"],
                        "state": "held",
                        "receipt_status": "unknown",
                        "dispatcher_exit": None,
                        "adapter_exit": None,
                        "receipt_digest": None,
                        "report_ref": None,
                        "report_digest": None,
                        "identity_evidence": "missing",
                        "tree_digest_after": _tree_digest(after),
                        "patch_digest": hashlib.sha256(b"[]").hexdigest(),
                        "patch_paths": [],
                        "hold_reasons": [
                            "stop_requested_before_launch"
                            if stop_requested
                            else "paused_before_launch"
                        ],
                        "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none",
                    },
                    now,
                    reason=reason,
                )
            try:
                authorize(actor, "record_observation", payload["product_id"], now)
            except Exception:
                pass
            else:
                try:
                    from .measurements import MeasurementService

                    MeasurementService(self.store).record_worker_observation(
                        actor,
                        f"measure-{attempt_id}",
                        classified,
                        None,
                        admission["launcher_agent"],
                        {
                            "requested_model": selector,
                            "selected_model": None,
                            "effective_model": None,
                            "provider": admission["provider"],
                            "account": admission["account"],
                        },
                        now,
                    )
                except Exception:
                    pass
            return {**classified, "launches": 0, "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none", "unauthorized_paths": []}

        # P12-RM05-F: durable final dispatch decision. Re-run the
        # allowance gate serially (its own short BEGIN IMMEDIATE
        # transaction; no transaction is held across workspace or
        # sender work) immediately before crossing to the adapter,
        # so pauses, resumes, and overrun settlements that landed
        # during preparation are honored at the last decision.
        self._fault_hook("before_dispatch_decision")
        final_gate = self.store.allowance_dispatch_gate(
            actor, admission["admission_id"], now=self._launch_now(now),
        )
        self._fault_hook("after_dispatch_decision")
        if final_gate["outcome"] == "deny":
            after = tree_snapshot(worker)
            classified = self.store.classify_attempt(
                actor,
                attempt_id,
                {
                    "product_id": payload["product_id"],
                    "state": "held",
                    "receipt_status": None,
                    "dispatcher_exit": None,
                    "adapter_exit": None,
                    "receipt_digest": None,
                    "report_ref": None,
                    "report_digest": None,
                    "identity_evidence": "missing",
                    "tree_digest_after": _tree_digest(after),
                    "patch_digest": hashlib.sha256(b"[]").hexdigest(),
                    "patch_paths": [],
                    "hold_reasons": [final_gate["reason"] or "allowance_dispatch_denied"],
                    "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none",
                },
                now,
                reason=reason,
            )
            return {**classified, "launches": 0, "internal_calls": 0,
                        "internal_sends": 0,
                        "launch_state": "none",
                        "invocation_state": "none", "unauthorized_paths": []}

        argv = [
            str(getattr(self.adapter, "binary", "delegist")),
            "run",
            "--agent", admission["launcher_agent"],
            "--task", f"factorist-{payload['work_id'].lower()}",
            "--cwd", str(worker),
            "--prompt-file", str(prompt_path),
            "--model", selector,
        ]
        env = {"HOME": str(home), "PATH": str(bin_dir)}
        timed_out = False
        stdout = ""
        dispatcher_exit = None
        fanout_exceeded = False
        try:
            # P12-AC02: mark launch intent before crossing adapter boundary.
            # Fail closed: do not cross if intent cannot be durably recorded.
            self.store.mark_attempt_boundary(actor, attempt_id, "launch", "intent", now)
            self.store.mark_attempt_boundary(actor, attempt_id, "invocation", "intent", now)
            self._fault_hook("sender_boundary")
            completed = sender.run_once(argv, env, timeout=timeout)
            # P12-AC02: adapter invocation returned (boundary crossed).
            try:
                self.store.mark_attempt_boundary(actor, attempt_id, "launch", "confirmed", now)
                self.store.mark_attempt_boundary(actor, attempt_id, "invocation", "confirmed", now)
            except Exception:
                # Confirmation is best-effort; intent remains (conservative).
                pass
            stdout = completed.stdout or ""
            dispatcher_exit = completed.returncode
        except FanoutExceeded:
            fanout_exceeded = True
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")

        # P12-AC01: a mediated adapter that finishes without any
        # mediated send provides no per-request evidence; fail
        # closed rather than trusting a declaration.
        fanout_unverified = bool(
            reservation_row is not None
            and cap_mode == "mediated"
            and not sender._sender_used
            and not fanout_exceeded
            and not timed_out
        )
        receipt = None
        try:
            parsed = json.loads(stdout) if stdout.strip() else None
            if isinstance(parsed, dict):
                receipt = parsed
        except (json.JSONDecodeError, ValueError):
            receipt = None
        status = receipt.get("status") if receipt else None
        if fanout_exceeded or fanout_unverified:
            execution = "unknown"
        elif (
            timed_out
            or receipt is None
            or status not in RECEIPT_EXIT
            or (dispatcher_exit is not None and RECEIPT_EXIT[status] != dispatcher_exit)
        ):
            execution = "unknown"
        else:
            execution = status
        receipt_digest = (
            hashlib.sha256(stdout.encode("utf-8")).hexdigest() if stdout else None
        )

        identity = "missing"
        report_ref = None
        report_digest = None
        adapter_exit = None
        if receipt is not None:
            receipt_exit = receipt.get("exit_code")
            if isinstance(receipt_exit, int) and not isinstance(receipt_exit, bool):
                adapter_exit = receipt_exit
        identity_verdict = "insufficient_evidence"
        identity_violations = []
        identity_missing = ["report_missing"]
        raw_ref = receipt.get("report") if receipt else None
        report = None
        if isinstance(raw_ref, str) and raw_ref and not Path(raw_ref).is_absolute():
            # Prefer the platform data directory Delegist actually
            # writes to; fall back to a HOME-relative suffix search.
            ordered_candidates = [
                home / raw_ref,
                home / ".local" / "share" / "delegist" / raw_ref,
                home / ".config" / "delegist" / raw_ref,
            ]
            candidate = None
            for option in ordered_candidates:
                resolved = option.resolve()
                if resolved.is_relative_to(home.resolve()) and resolved.is_file():
                    candidate = resolved
                    break
            if candidate is None:
                suffix = Path(raw_ref)
                matches = sorted(
                    p
                    for p in home.rglob(suffix.name)
                    if p.is_file()
                    and p.resolve().is_relative_to(home.resolve())
                    and str(p).endswith(str(suffix))
                )
                candidate = matches[0].resolve() if matches else None
            if candidate is not None and candidate.stat().st_size <= 1024 * 1024:
                data = candidate.read_bytes()
                if len(data) <= 1024 * 1024:
                    report_ref = candidate.relative_to(home.resolve()).as_posix()
                    report_digest = hashlib.sha256(data).hexdigest()
                    try:
                        report = json.loads(data.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                        report = None
                    if report is not None and not isinstance(report, dict):
                        identity_missing = ["malformed_report"]
                        report = None
                    if isinstance(report, dict):
                        identity = "present"
                        if adapter_exit is None:
                            for field in ("adapter_exit", "acpx_exit", "exit_code"):
                                exit_code_value = report.get(field)
                                if isinstance(exit_code_value, int) and not isinstance(
                                    exit_code_value, bool
                                ):
                                    adapter_exit = exit_code_value
                                    break
                        # P12-Q/D4/RM07: full identity verdict (see
                        # factorist.identity). Mandatory observations
                        # come from the trusted route policy (plan
                        # route authority), not admission claims.
                        # Confirmed violations and insufficient proof
                        # both hold below; neither completes nor accepts.
                        identity_verdict, identity_violations, identity_missing = (
                            evaluate_identity(
                                {
                                    "selector": selector,
                                    "provider": admission["provider"],
                                    "account": admission["account"],
                                },
                                report,
                                receipt_status=status,
                                route_policy=plan.get("route_authority"),
                            )
                        )

        # Contradictory receipt/report evidence is unknown, never completed.
        report_status = report.get("status") if isinstance(report, dict) else None
        receipt_exit = receipt.get("exit_code") if receipt else None
        receipt_exit_valid = isinstance(receipt_exit, int) and not isinstance(
            receipt_exit, bool
        )
        if (
            isinstance(report_status, str)
            and status is not None
            and report_status != status
        ) or (
            receipt_exit_valid and status == "completed" and receipt_exit != 0
        ) or (
            adapter_exit is not None and status == "completed" and adapter_exit != 0
        ):
            execution = "unknown"

        after = tree_snapshot(worker)
        changed = sorted(
            path for path in set(before) | set(after) if before.get(path) != after.get(path)
        )
        patch_digest = hashlib.sha256(
            json.dumps(
                [
                    {"path": p, "before": before.get(p), "after": after.get(p)}
                    for p in changed
                ],
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        unauthorized = [p for p in changed if not _path_allowed(p, allowed_paths)]

        hold_reasons = []
        if fanout_exceeded:
            hold_reasons.append("fanout_exceeded")
        if fanout_unverified:
            hold_reasons.append("fanout_unverified")
        if execution == "unknown":
            hold_reasons.append("unknown_outcome")
        if identity_verdict == "identity_violation":
            hold_reasons.append("model_substitution")
            hold_reasons.extend(identity_violations)
        if identity == "missing" or identity_verdict == "insufficient_evidence":
            if "missing_identity_evidence" not in hold_reasons:
                hold_reasons.append("missing_identity_evidence")
            hold_reasons.extend(
                r for r in identity_missing if r not in hold_reasons
            )
        if unauthorized:
            hold_reasons.append("unauthorized_paths")
        if hold_reasons:
            state = "held"
        elif execution == "completed":
            state = "completed"
        else:
            state = "failed"

        classified = self.store.classify_attempt(
            actor,
            attempt_id,
            {
                "product_id": payload["product_id"],
                "state": state,
                "receipt_status": execution,
                "dispatcher_exit": dispatcher_exit,
                "adapter_exit": adapter_exit,
                "receipt_digest": receipt_digest,
                "report_ref": report_ref,
                "report_digest": report_digest,
                "identity_evidence": identity,
                "tree_digest_after": _tree_digest(after),
                "patch_digest": patch_digest,
                "patch_paths": changed,
                "hold_reasons": hold_reasons,
                "internal_calls": sender.observed_internal_calls,
                "internal_sends": sender.known_internal_sends,
                "launch_state": "confirmed",
                "invocation_state": "confirmed",
            },
            now,
            reason=reason,
        )
        # Auxiliary measurement recording; never alters the outcome.
        # Skip silently (without an audit denial) when the actor's
        # grant lacks record_observation.
        try:
            authorize(actor, "record_observation", payload["product_id"], now)
        except Exception:
            pass
        else:
            try:
                from .measurements import MeasurementService

                usage = report.get("worker_usage") if isinstance(report, dict) else None
                model_selection = (report or {}).get("model_selection") or {}
                MeasurementService(self.store).record_worker_observation(
                    actor,
                    f"measure-{attempt_id}",
                    classified,
                    usage,
                    admission["launcher_agent"],
                    {
                        "requested_model": selector,
                        "selected_model": model_selection.get("selected_after")
                        or model_selection.get("selected_before"),
                        "effective_model": model_selection.get("effective"),
                        "provider": admission["provider"],
                        "account": admission["account"],
                    },
                    now,
                )
            except Exception:
                pass
        return {
            **classified,
            "launches": 1,
            "internal_calls": sender.observed_internal_calls,
            "internal_sends": sender.known_internal_sends,
            "unauthorized_paths": unauthorized,
        }

    def get_attempt(self, actor, attempt_id, now):
        return self.store.get_attempt(actor, attempt_id, now)

    def _attempt_root(self, plan_id, work_id, admission_id=""):
        return self.workspaces_root / _attempt_root_key(plan_id, work_id, admission_id)

    def request_stop(self, actor, command_id, attempt_id, now, reason=None):
        return self.store.request_stop(
            actor, command_id, {"attempt_id": attempt_id}, now, reason=reason
        )

    def confirm_containment(self, actor, command_id, attempt_id, contained, now, reason=None):
        return self.store.confirm_containment(
            actor,
            command_id,
            {"attempt_id": attempt_id, "contained": contained},
            now,
            reason=reason,
        )

    def record_inspection(self, actor, command_id, attempt_id, inspection, now, reason=None):
        return self.store.record_inspection(
            actor,
            command_id,
            {"attempt_id": attempt_id, "inspection": inspection},
            now,
            reason=reason,
        )

    def inspect_attempt_draft(self, actor, attempt_id, now):
        """Compute draft inspection facts; launches must still be attested."""
        attempt = self.store.get_attempt(actor, attempt_id, now)
        try:
            authorize(actor, "inspect_attempt", attempt["product_id"], now)
        except StoreError as exc:
            raise self.store._deny(actor, f"inspect:{attempt_id}", now, exc) from exc
        attempt_root = self._attempt_root(attempt["plan_id"], attempt["work_id"], attempt["admission_id"])
        if not attempt_root.is_dir():
            legacy = self._legacy_attempt_root(attempt["plan_id"], attempt["work_id"])
            if legacy.is_dir():
                attempt_root = legacy
        worker = attempt_root / "worker"
        descendants = []
        if attempt_root.is_dir():
            for pid_file in sorted(attempt_root.rglob("*.pid")):
                try:
                    pid = int(pid_file.read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    continue
                try:
                    os.kill(pid, 0)
                    alive = True
                except PermissionError:
                    alive = True  # exists, owned by someone else
                except (ProcessLookupError, OSError):
                    alive = False
                descendants.append({"pid": pid, "alive": alive})
        worker_missing = not worker.is_dir()
        changed = []
        if not worker_missing:
            # Raw porcelain output: leading status spaces are significant.
            proc = subprocess.run(
                ["git", "-C", str(worker), "status", "--porcelain", "-z"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            code, status = proc.returncode, proc.stdout
            if code == 0:
                tokens = [t for t in status.split("\0") if t]
                index = 0
                while index < len(tokens):
                    entry = tokens[index]
                    index += 1
                    if len(entry) < 4:
                        continue
                    code_xy = entry[:2]
                    path = entry[3:]
                    if "R" in code_xy or "C" in code_xy:
                        index += 1  # consume the source path token
                    changed.append(path)
                changed = sorted(set(changed))
            else:
                before = tree_snapshot(self.target_root)
                after = tree_snapshot(worker)
                changed = sorted(
                    p for p in set(before) | set(after) if before.get(p) != after.get(p)
                )
        if not worker_missing:
            target_git = tree_snapshot(self.target_root).get(".git")
            worker_git = tree_snapshot(worker).get(".git")
            if target_git != worker_git and ".git" not in changed:
                changed = sorted(changed + [".git"])
        home = attempt_root / "home"
        report_present = attempt.get("report_ref") is not None or (
            home.is_dir() and any(home.rglob("report.json"))
        )
        return {
            "attempt_id": attempt_id,
            "worker_missing": worker_missing,
            "inspection": {
                "descendants": descendants,
                "changed_paths": changed,
                "report_present": report_present,
                "external_effects_checked": False,
            },
            "known_launches_hint": (
                "count launches outside the host and attest the total, "
                "with external_effects_checked=true, in the recorded inspection"
            ),
        }

    def _legacy_attempt_root(self, plan_id, work_id):
        key = re.sub(r"[^A-Za-z0-9._-]", "-", f"{plan_id}-{work_id}") + "-" + hashlib.sha256(
            f"{plan_id}|{work_id}".encode()
        ).hexdigest()[:8]
        return self.workspaces_root / key

    def reconcile_billing_evidence(self, actor, command_id, attempt_id, now, settle_observed=False):
        """Join all seven records and settle exposure exactly once (P12-R).

        Ordering is non-circular: independent verification and
        Contextist evidence may be collected while the attempt is
        held; this reconciliation joins them with the external
        launch/billing evidence; only a matched join settles the
        allowance reservation (for the measured billing amount,
        credited to the reservation's policy window). Final acceptance
        remains a separate step after reconciliation. Unresolved
        joins persist their reasons, preserve reservations, and
        never authorize a retry. Replaying a matched call returns
        the settled outcome without double-settling.
        """
        attempt = self.store.get_attempt(actor, attempt_id, now)
        try:
            authorize(actor, "reconcile_attempt", attempt["product_id"], now)
        except StoreError as exc:
            raise self.store._deny(actor, command_id, now, exc) from exc
        # P12-TB10/B1: capture the fingerprint BEFORE evaluating, so
        # the disposition is bound to the exact version it was
        # derived from. A commit after capture either lands before
        # evaluation (and is reflected there, with the settle-time
        # revalidation then holding on fingerprint mismatch) or
        # after evaluation (caught by the settle transaction).
        _bound_fingerprint = self.store._effective_fingerprint(attempt_id)
        self._fault_hook("after_fingerprint_capture")
        evaluation = self.store.evaluate_reconciliation(attempt_id, now)
        self._fault_hook("after_evidence_selection")
        reservation = self.store.get_allowance_reservation_by_admission(
            attempt["admission_id"]
        )

        def _settle_effective_billing():
            _eff, _c = self.store._effective_evidence(attempt_id)
            _billing = next((e for e in _eff if e["kind"] == "billing_line"), None)
            amount = _billing["amount"] if _billing else reservation["max_bound"]
            window_key = reservation["window_key"]
            windows = json.loads(reservation["windows_json"] or "[]")
            for entry in windows:
                if entry.get("kind") != "rolling":
                    continue
                from .freshness import to_epoch as _to_epoch

                epoch = _to_epoch(now)
                start0, end0 = entry.get("start"), entry.get("end")
                if epoch is not None and isinstance(start0, int) and isinstance(end0, int) and end0 > start0 and epoch >= end0:
                    duration = end0 - start0
                    offset = int((epoch - start0) // duration)
                    window_key = f"{start0 + offset * duration}:{start0 + (offset + 1) * duration}"
                break
            settled_row = self.store.settle_allowance_reservation(
                actor,
                reservation["allowance_key"],
                reservation["operation_id"],
                amount,
                now,
                window_key=window_key,
                bound_attempt_id=attempt_id,
                bound_fingerprint=_bound_fingerprint,
            )
            return settled_row, amount

        def _drift_hold_result():
            fresh = self.store.evaluate_reconciliation(attempt_id, now)
            reasons = list(fresh["reasons"])
            if "effective_version_drift" not in reasons:
                reasons.append("effective_version_drift")
            persisted = self.store.record_reconciliation_result(
                actor, attempt_id, "unresolved", reasons, now)
            held = {**fresh, **persisted, "status": "unresolved", "block_work": True,
                    "reasons": reasons}
            if reservation is not None and reservation["state"] not in ("settled", "released"):
                held["preserved_reservations"] = [reservation["reservation_id"]]
            return held

        def _is_drift(exc):
            return getattr(exc, "fields", {}).get("reason") == "effective_version_drift"

        _latest = self.store.latest_reconciliation_result(attempt_id)
        _observed_allowed = {
            "receipt_not_completed",
            "verdict_not_passed",
            "verdict_unbacked",
            "missing_record:artifact_verdict",
            "missing_record:receipt_report",
        }
        # P12-RM09 recovery/replay (never stale): when the reservation
        # is already settled, re-derive the result from the CURRENT
        # evaluation instead of returning a cached outcome. A crash
        # between settle commit and result persistence recovers by
        # persisting the missing matched/observed row exactly once;
        # a post-settlement correction surfaces as unresolved below
        # rather than being swallowed by a stale replay.
        if reservation is not None and reservation["state"] == "settled":
            _reasons_now = set(evaluation["reasons"])
            if "settled_correction_pending_disposition" not in _reasons_now:
                if evaluation["status"] == "matched":
                    if _latest is not None and _latest["status"] == "matched":
                        return {
                            **_latest,
                            "status": "matched",
                            "block_work": False,
                            "settled_reservation": reservation["reservation_id"],
                            "already_settled": True,
                            "replayed": True,
                        }
                    persisted_rec = self.store.record_reconciliation_result(
                        actor, attempt_id, "matched", [], now
                    )
                    return {
                        **evaluation, **persisted_rec,
                        "status": "matched",
                        "block_work": False,
                        "settled_reservation": reservation["reservation_id"],
                        "already_settled": True,
                        "observed_consumption": reservation.get("confirmed_amount"),
                    }
                _recovery_allowed = _observed_allowed | {"settled_reservation_unresolved"}
                if _reasons_now and _reasons_now <= _recovery_allowed:
                    if _latest is not None and _latest["status"] == "observed_settled":
                        return {
                            **_latest,
                            "status": "observed_settled",
                            "block_work": True,
                            "settled_reservation": reservation["reservation_id"],
                            "already_settled": True,
                            "observed_consumption": reservation.get("confirmed_amount"),
                            "replayed": True,
                        }
                    if settle_observed and attempt["state"] in ("failed", "held"):
                        persisted_rec = self.store.record_reconciliation_result(
                            actor, attempt_id, "observed_settled",
                            sorted(_reasons_now - {"settled_reservation_unresolved"}),
                            now,
                        )
                        return {
                            **persisted_rec,
                            "status": "observed_settled",
                            "block_work": True,
                            "settled_reservation": reservation["reservation_id"],
                            "already_settled": True,
                            "observed_consumption": reservation.get("confirmed_amount"),
                        }
        if evaluation["status"] == "matched":
            latest = self.store.latest_reconciliation_result(attempt_id)
            if latest is not None and latest["status"] == "matched" and (
                reservation is None or reservation["state"] == "settled"
            ):
                return {
                    **latest,
                    "status": "matched",
                    "block_work": False,
                    "settled_reservation": (
                        reservation["reservation_id"] if reservation else None
                    ),
                    "already_settled": reservation is not None,
                    "replayed": True,
                }
            # Settle FIRST (effective amount), persist result after.
            settled = None
            if reservation is not None:
                try:
                    settled, _amount = _settle_effective_billing()
                except AdmissionDenied as exc:
                    if _is_drift(exc):
                        return _drift_hold_result()
                    raise
                self._fault_hook("after_settle_commit")
            persisted = self.store.record_reconciliation_result(
                actor, attempt_id, "matched", [], now
            )
            self._fault_hook("after_result_publication")
            result = {**evaluation, **persisted}
            result["settled_reservation"] = (
                settled["reservation_id"] if settled else None
            )
            if settled is not None:
                result["overrun"] = bool(settled.get("overrun"))
            return result
        # P12-RM09: authorized observed-consumption disposition for
        # failed/held work. Only outcome/verdict reasons may remain;
        # every join/identity/scope/timing/attribution reason above
        # still blocks. Settlement is financial accounting only —
        # acceptance and retry remain separate and blocked.
        if (
            settle_observed
            and attempt["state"] in ("failed", "held")
            and reservation is not None
            and reservation["state"] == "outstanding"
            and evaluation["reasons"]
            and set(evaluation["reasons"]) <= _observed_allowed
        ):
            _eff_obs, _c_obs = self.store._effective_evidence(attempt_id)
            _billing_obs = next(
                (e for e in _eff_obs if e["kind"] == "billing_line"), None
            )
            if _billing_obs is not None and _billing_obs.get("amount") is not None:
                try:
                    settled_obs, amount_obs = _settle_effective_billing()
                except AdmissionDenied as exc:
                    if _is_drift(exc):
                        return _drift_hold_result()
                    raise
                self._fault_hook("after_settle_commit")
                persisted_obs = self.store.record_reconciliation_result(
                    actor, attempt_id, "observed_settled",
                    evaluation["reasons"], now,
                )
                self._fault_hook("after_result_publication")
                return {
                    **persisted_obs,
                    "status": "observed_settled",
                    "block_work": True,
                    "settled_reservation": settled_obs["reservation_id"],
                    "observed_consumption": amount_obs,
                    "overrun": bool(settled_obs.get("overrun")),
                }
        persisted = self.store.record_reconciliation_result(
            actor, attempt_id, "unresolved", evaluation["reasons"], now
        )
        result = {**evaluation, **persisted}
        if reservation is not None and reservation["state"] not in ("settled", "released"):
            result["preserved_reservations"] = [reservation["reservation_id"]]
        return result


    def reconcile(self, actor, command_id, attempt_id, disposition, now, reason=None):
        """Reconcile a held/prepared attempt; quarantines residuals first.

        Readiness (containment + inspection evidence) is validated
        before anything moves; the store rechecks inside its
        transaction before recording the disposition.
        """
        from .store import PrerequisiteMissing

        attempt = self.store.get_attempt(actor, attempt_id, now)
        # Authorize before any filesystem side effect.
        try:
            authorize(actor, "reconcile_attempt", attempt["product_id"], now)
        except StoreError as exc:
            raise self.store._deny(actor, command_id, now, exc) from exc
        readiness = self.store.reconcile_readiness(attempt_id, disposition=disposition)
        if not readiness.get("can_reconcile"):
            missing = (readiness.get("missing") or ["prerequisite"])[0]
            raise self.store._deny(
                actor, command_id, now,
                PrerequisiteMissing(
                    f"reconcile prerequisites unmet: {readiness.get('missing')}",
                    missing=missing,
                ),
            )
        quarantined = []
        if disposition == "quarantined":
            attempt_root = self._attempt_root(attempt["plan_id"], attempt["work_id"], attempt["admission_id"])
            if not attempt_root.is_dir():
                legacy = self._legacy_attempt_root(attempt["plan_id"], attempt["work_id"])
                if legacy.is_dir():
                    attempt_root = legacy
            worker = attempt_root / "worker"
            if not worker.is_dir():
                raise self.store._deny(
                    actor, command_id, now,
                    InvalidPayload("worker workspace not found for quarantine"),
                )
            quarantine_dir = attempt_root / "quarantine"
            manifest_path = attempt_root / "quarantine-manifest.json"
            already = []
            if manifest_path.is_file():
                try:
                    already = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    already = []
            attested = (attempt.get("inspection") or {}).get("changed_paths") or []
            move_set = sorted(set(attempt.get("patch_paths") or []) | set(attested))
            manifest_path.parent.mkdir(parents=True, exist_ok=True)

            def persist_manifest():
                manifest_path.write_text(
                    json.dumps(sorted(set(already) | set(quarantined)), sort_keys=True)
                    + "\n",
                    encoding="utf-8",
                )

            for relative in move_set:
                if relative == ".git":
                    hooks = worker / ".git" / "hooks"
                    if hooks.is_dir():
                        destination = quarantine_dir / ".git" / "hooks"
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(hooks), str(destination))
                        if ".git" not in quarantined:
                            quarantined.append(".git")
                            persist_manifest()
                    continue
                source = worker / relative
                destination = quarantine_dir / relative
                if source.is_symlink() or source.is_file() or source.is_dir():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(source), str(destination))
                    if relative not in quarantined:
                        quarantined.append(relative)
                        persist_manifest()
            merged = sorted(set(already) | set(quarantined))
            persist_manifest()
            quarantined = merged
        outcome = self.store.reconcile_attempt(
            actor,
            command_id,
            {"attempt_id": attempt_id, "disposition": disposition},
            now,
            reason=reason,
        )
        refreshed = self.store.get_attempt(actor, attempt_id, now)
        return {
            **outcome,
            "state": refreshed["state"],
            "receipt_status": refreshed["receipt_status"],
            "dispatcher_exit": refreshed["dispatcher_exit"],
            "adapter_exit": refreshed["adapter_exit"],
            "quarantined_paths": quarantined,
        }
