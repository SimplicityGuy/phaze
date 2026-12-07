"""Configuration, and the contract that instrumentation cannot fail or stall the work.

phaze-m1drf.1 acceptance 5 and 7, and phaze-m1drf.2 acceptance 2 and 3, are all really
about ONE property: an operator's collector is a machine phaze does not own, and its
absence, slowness or misconfiguration must cost nothing but telemetry.

The endpoint used for the never-breaks tests is a BLACK HOLE -- a port on a
guaranteed-unroutable address (RFC 5737 TEST-NET-1, ``192.0.2.0/24``, which is reserved
for documentation and is not routed on any real network). A closed local port would be
the wrong instrument: it produces an immediate ECONNREFUSED, which is the EASY failure.
An unroutable address makes the exporter sit on a connect that will never complete, which
is the failure that could actually stall an analysis.
"""

from __future__ import annotations

import logging
import time

from opentelemetry import trace
import pytest

from phaze.telemetry import _env, bootstrap, slots, tracing
from tests.shared.telemetry.conftest import reset_otel_globals


#: RFC 5737 TEST-NET-1. Reserved for documentation, not routed -- a connect here hangs
#: rather than being refused, which is the failure mode worth testing against.
BLACK_HOLE = "http://192.0.2.1:4318"


@pytest.fixture(autouse=True)
def _clean_bootstrap(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        _env.ENDPOINT_ENV,
        _env.TRACES_ENDPOINT_ENV,
        _env.METRICS_ENDPOINT_ENV,
        _env.FLUSH_TIMEOUT_ENV,
        slots.SLOT_ENV,
        slots.SLOT_MAX_ENV,
        slots.LANE_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    bootstrap._reset_for_tests()
    # The API's `set_tracer_provider` is one-way within a process, so a provider installed by
    # an EARLIER test -- or by an earlier test in THIS file -- is still globally current here.
    # Clearing the globals is the only way to give each test the no-provider state it is
    # about; without it these pass or fail on collection order, which is the worst kind of red.
    reset_otel_globals()
    tracing._reset_for_tests()


def test_telemetry_is_off_when_no_endpoint_is_configured() -> None:
    """The default, and the state 100% of production is in today (acceptance 5)."""
    assert bootstrap.configure_telemetry("api") is False
    # And the observable consequence: a span opened now is not recording, which is what
    # makes every unguarded instrumentation call site in the codebase free.
    with tracing.span("probe") as current:
        assert current.is_recording() is False
    assert trace.get_current_span().get_span_context().is_valid is False


def test_a_signal_specific_endpoint_alone_turns_telemetry_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """An operator exporting only traces sets OTEL_EXPORTER_OTLP_TRACES_ENDPOINT and never
    the generic name. Reading only the generic one would leave them silently off."""
    monkeypatch.setenv(_env.TRACES_ENDPOINT_ENV, f"{BLACK_HOLE}/v1/traces")
    try:
        assert bootstrap.configure_telemetry("api") is True
    finally:
        bootstrap.shutdown_telemetry(50)


def test_configure_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Three of the four roles can reach configuration by more than one path."""
    monkeypatch.setenv(_env.ENDPOINT_ENV, BLACK_HOLE)
    try:
        first = bootstrap.configure_telemetry("api")
        second = bootstrap.configure_telemetry("controller")
        assert first is True
        assert second is True
    finally:
        bootstrap.shutdown_telemetry(50)


def test_a_malformed_endpoint_leaves_the_process_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bad endpoint is an operator typo, not a reason for the api to refuse to boot."""
    monkeypatch.setenv(_env.ENDPOINT_ENV, "not://a real:::endpoint")
    # Whatever the SDK makes of it, the ONLY acceptable outcomes are True or False --
    # never an exception out of configure_telemetry.
    assert bootstrap.configure_telemetry("api") in {True, False}
    bootstrap.shutdown_telemetry(50)


def test_export_defaults_are_installed_only_where_the_operator_left_a_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TIMEOUT", "12345")
    monkeypatch.delenv("OTEL_BSP_EXPORT_TIMEOUT", raising=False)
    _env.apply_export_defaults()
    import os

    assert os.environ["OTEL_EXPORTER_OTLP_TIMEOUT"] == "12345", "a tuned value must survive"
    assert os.environ["OTEL_BSP_EXPORT_TIMEOUT"] == "5000", "an unset knob gets phaze's bounded default"


def test_shutdown_against_a_black_hole_returns_inside_its_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """THE acceptance-7 mechanism, measured rather than asserted.

    This is what stops a k8s analyze Job from refusing to die for 30 s (the SDK's own
    shutdown budget) every time homelab is rebooting. The bound tested is generous
    relative to the 200 ms budget requested, because a loaded CI box adds real scheduling
    latency -- what is being refuted is 'it blocks for the SDK's 30 s default', not a
    millisecond-level claim.
    """
    # phaze-epatb: the analysis role's shipped deadline is 300 s, which here would bound only how long the
    # ABANDONED exporter thread keeps connecting to the black hole -- past `no_exporter_thread_survives`'s
    # 60 s on a Linux SYN-retry schedule. What this test asserts does not depend on that deadline, so it is
    # pinned to the base 5 s; the shipped 300 s against a black hole is exercised in a real child, where
    # the thread dies with the process: test_child_export_survives_gil_holds.py.
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TIMEOUT", "5")
    monkeypatch.setenv(_env.ENDPOINT_ENV, BLACK_HOLE)
    assert bootstrap.configure_telemetry("analysis") is True

    started = time.perf_counter()
    bootstrap.shutdown_telemetry(200)
    elapsed = time.perf_counter() - started
    assert elapsed < 10.0, f"shutdown took {elapsed:.2f}s against an unroutable endpoint"


def test_shutdown_with_no_provider_is_a_no_op() -> None:
    """Called from a ``finally`` in the analysis child on every path, including the one
    where configuration declined. It must not raise there."""
    assert bootstrap.shutdown_telemetry(50) is True


def test_the_flush_budget_is_configurable_and_falls_back_on_nonsense(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_env.FLUSH_TIMEOUT_ENV, "750")
    assert _env.flush_timeout_ms() == 750
    monkeypatch.setenv(_env.FLUSH_TIMEOUT_ENV, "not-a-number")
    assert _env.flush_timeout_ms() == _env.DEFAULT_FLUSH_TIMEOUT_MS
    monkeypatch.setenv(_env.FLUSH_TIMEOUT_ENV, "-1")
    assert _env.flush_timeout_ms() == _env.DEFAULT_FLUSH_TIMEOUT_MS


def test_the_metrics_resource_does_not_carry_a_per_pod_instance_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cardinality trap that lives OUTSIDE the label set.

    ``service.instance.id`` becomes the Prometheus ``instance`` label and multiplies EVERY
    series the service emits. The analysis role runs as a k8s Job whose pod name is unique
    per analyzed file, so defaulting this to the hostname would mint a fresh block of 2,290
    analysis series per file -- 11,428 x 2,290 = 26,170,120 series. The pod identity goes on
    SPANS instead.

    **What this test does NOT say, and used to be read as saying.** It pinned the resolved
    id to the bare ``"phaze-analysis"``, which made the equality read as "one identity per
    role, always" -- and that is the shared-identity defect phaze-21nnf found, not a
    property worth pinning. What is actually required is that the id carry no PER-POD
    dimension, so that is what is asserted: the hostname must not leak in, whatever suffix
    the worker slot adds. ``test_concurrent_producers_get_distinct_bounded_identities``
    below covers the other half.
    """
    monkeypatch.setenv("HOSTNAME", "phaze-analyze-abc123-xyz")
    monkeypatch.delenv(bootstrap.INSTANCE_ENV, raising=False)
    monkeypatch.delenv(slots.SLOT_ENV, raising=False)

    metric_attributes = bootstrap._resource_attributes("analysis", "phaze-analysis")
    trace_attributes = bootstrap._trace_resource_attributes("analysis", "phaze-analysis")

    assert "phaze-analyze-abc123-xyz" not in metric_attributes.values()
    assert metric_attributes["service.instance.id"].startswith("phaze-analysis")
    assert trace_attributes["host.name"] == "phaze-analyze-abc123-xyz"


def test_an_operator_can_pin_the_instance_to_a_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Several hosts is the case the override exists for -- and a HOST ROLE is bounded."""
    monkeypatch.setenv(bootstrap.INSTANCE_ENV, "host-compute")
    monkeypatch.delenv(slots.SLOT_ENV, raising=False)
    assert bootstrap._resource_attributes("analysis", "phaze-analysis")["service.instance.id"] == "host-compute"


def test_concurrent_producers_get_distinct_bounded_identities(monkeypatch: pytest.MonkeyPatch) -> None:
    """phaze-21nnf, and THE TEST THAT REPLACES THE OLD ``== "phaze-analysis"`` PIN.

    Up to ``worker_process_pool_size`` analysis children export their own cumulative
    counters at once. A collector's Prometheus exporter keeps one series per identity and
    takes the last write, so under one shared id those totals overwrite each other:
    measured against ``otel/opentelemetry-collector-contrib`` 0.140.0, the exposed series
    went ``10 -> 100 -> 20 -> 200 -> 30 -> 300`` -- two counter DECREASES, each of which
    Prometheus reads as a reset, giving an ``increase()`` of 590 where 320 was delivered
    (+84.4%, and +221.5% over twice as many exports). Record:
    ``docs/telemetry/concurrent-identity.md``.

    **This assertion fails on the old default**, which resolved every slot to the bare
    service name -- verified by reverting ``_instance_id`` and re-running. That is the point
    of it: the pin it replaces was satisfied BY the defect.
    """
    monkeypatch.delenv(bootstrap.INSTANCE_ENV, raising=False)
    identities = set()
    for slot in range(slots.DEFAULT_SLOT_MAX):
        monkeypatch.setenv(slots.SLOT_ENV, str(slot))
        identities.add(bootstrap._resource_attributes("analysis", "phaze-analysis")["service.instance.id"])

    assert identities == {"phaze-analysis-0", "phaze-analysis-1", "phaze-analysis-2", "phaze-analysis-3"}
    assert len(identities) == slots.DEFAULT_SLOT_MAX


def test_a_slot_stacks_on_the_operators_host_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """The two dimensions compose rather than competing.

    A host override is the operator's statement about WHERE phaze runs; a slot is phaze's
    statement about WHICH concurrent producer is exporting. An implementation that let one
    replace the other would either lose the host (breaking a multi-host deployment's
    ability to tell its producers apart) or lose the slot (reinstating the merge).
    """
    monkeypatch.setenv(bootstrap.INSTANCE_ENV, "host-compute")
    monkeypatch.setenv(slots.SLOT_ENV, "2")
    assert bootstrap._resource_attributes("analysis", "phaze-analysis")["service.instance.id"] == "host-compute-2"


def test_a_burst_pod_carries_its_lane_between_the_base_and_the_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """phaze-7nl67: a burst pod reports ``<base>-burst-<slot>``, never the host lane's ``<base>-<slot>``.

    Both lanes issue slots from 0 and neither sees the other's, so on the shared base a host child
    and a burst pod holding slot 1 were both ``phaze-analysis-1`` and merged at the collector. The
    lane composes with the operator's host override rather than replacing it.
    """
    monkeypatch.delenv(bootstrap.INSTANCE_ENV, raising=False)
    monkeypatch.setenv(slots.SLOT_ENV, "1")
    host = bootstrap._resource_attributes("analysis", "phaze-analysis")["service.instance.id"]
    monkeypatch.setenv(slots.LANE_ENV, slots.BURST_LANE)
    burst = bootstrap._resource_attributes("analysis", "phaze-analysis")["service.instance.id"]
    assert (host, burst) == ("phaze-analysis-1", "phaze-analysis-burst-1")

    monkeypatch.setenv(bootstrap.INSTANCE_ENV, "host-compute")
    assert bootstrap._resource_attributes("analysis", "phaze-analysis")["service.instance.id"] == "host-compute-burst-1"
    monkeypatch.delenv(slots.SLOT_ENV)
    assert bootstrap._resource_attributes("analysis", "phaze-analysis")["service.instance.id"] == "host-compute-burst"


def test_an_analysis_base_claiming_the_burst_lane_is_escaped_not_discarded(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """A ``burst`` segment in an analysis-role base is escaped, so the host stays host-distinct.

    ``PHAZE_TELEMETRY_INSTANCE=host-burst`` on the agent host would resolve its slot-1 child to
    ``host-burst-1``, which is the slot-1 identity of a burst pod whose ConfigMap pins the base
    ``host``. Falling back to the service name would dodge that and create a different merge: two
    agent hosts that both fell back would both report ``phaze-analysis-1``. So the segment is
    escaped: ``host-burst_-1`` is still this host's own name, and it no longer reads as a lane.
    """
    monkeypatch.setenv(bootstrap.INSTANCE_ENV, "host-burst")
    monkeypatch.setenv(slots.SLOT_ENV, "1")
    with caplog.at_level(logging.WARNING, logger="phaze.telemetry.bootstrap"):
        assert bootstrap._resource_attributes("analysis", "phaze-analysis")["service.instance.id"] == "host-burst_-1"
    assert any("telemetry_instance_claims_a_reserved_lane" in record.getMessage() for record in caplog.records)

    # Two hosts with different burst-ish names stay two identities after the escape, not one fallback.
    monkeypatch.setenv(bootstrap.INSTANCE_ENV, "rack-burst")
    assert bootstrap._resource_attributes("analysis", "phaze-analysis")["service.instance.id"] == "rack-burst_-1"


@pytest.mark.parametrize("role", ["api", "controller", "agent", "watcher"])
def test_a_non_analysis_role_keeps_a_burst_segment_base_verbatim(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the analysis role reserves the lane name. Every other role keeps the operator's base as written.

    A lane only separates concurrent ANALYSIS producers, and an identity only merges within one
    ``service.name`` (the Prometheus ``job``). ``phaze-agent`` with instance ``host-burst`` can never
    meet a burst pod's ``phaze-analysis`` identity, so rewriting it would change an operator's label
    for nothing. An earlier version did worse: it fell back to the service name for every role, which
    merged every host that used such a name onto one ``phaze-<role>`` identity.
    """
    monkeypatch.setenv(bootstrap.INSTANCE_ENV, "host-burst")
    assert bootstrap._resource_attributes(role, f"phaze-{role}")["service.instance.id"] == "host-burst"


@pytest.mark.parametrize("instance", ["", "host-compute", "host-prod", "phaze-analysis-burst", "burst", "a-burst-1"])
def test_no_host_identity_equals_any_burst_identity(instance: str) -> None:
    """The two lanes' identity spaces are DISJOINT, whatever the operator sets, over every slot in the bound.

    Enumerated rather than argued: every host identity (no lane, each slot, and no slot) against every
    burst identity (each slot, and no slot), for operator bases on either side that include the
    adversarial ones. The pod's base comes from its own ConfigMap, so it is varied independently.
    """
    bound = 4
    slot_values = [None, *range(bound)]

    def _identities(base: str, lane: str | None) -> set[str]:
        out = set()
        for slot in slot_values:
            env = {slots.SLOT_MAX_ENV: str(bound)}
            if base:
                env[bootstrap.INSTANCE_ENV] = base
            if lane:
                env[slots.LANE_ENV] = lane
            if slot is not None:
                env[slots.SLOT_ENV] = str(slot)
            out.add(bootstrap._instance_id("phaze-analysis", env))
        return out

    host = _identities(instance, None)
    for pod_base in ("", "host-compute", instance):
        burst = _identities(pod_base, slots.BURST_LANE)
        assert host.isdisjoint(burst), f"host {sorted(host)} and burst {sorted(burst)} share an identity"
