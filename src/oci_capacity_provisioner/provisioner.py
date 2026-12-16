"""The provisioning engine.

This is the state machine described in ``docs/architecture.md``. It is the only
module that decides to send a ``LaunchInstance`` call, and it does so under four
standing rules:

1. **One request at a time.** There is no concurrency anywhere in this file.
2. **Check before every request.** Duplicate detection runs before *each*
   launch, not once at the start, because a run can last two days.
3. **Fail closed.** Anything the classifier does not recognise stops the run.
4. **Stop on success, immediately.** The first ``RUNNING`` instance ends
   everything.

The engine never sleeps with ``time.sleep``; it waits on an
:class:`threading.Event` so a signal can wake it instantly for a clean shutdown.
"""

from __future__ import annotations

import platform
import signal
import threading
import types
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from oci_capacity_provisioner.capacity import CapacitySurvey, order_domains, survey_capacity
from oci_capacity_provisioner.constants import MAX_TOKEN_ROTATIONS_PER_DOMAIN, ExitCode
from oci_capacity_provisioner.errors import (
    ClassifiedError,
    ErrorCategory,
    GuardrailViolation,
    PrecheckError,
    ProvisionerError,
    classify_exception,
    describe_category,
)
from oci_capacity_provisioner.image_resolver import resolve_image
from oci_capacity_provisioner.logging_setup import get_logger
from oci_capacity_provisioner.models import (
    CapacityObservation,
    InstanceInfo,
    LaunchOutcome,
    LaunchRequest,
    ProvisionerConfig,
    ResolvedImage,
    VnicInfo,
)
from oci_capacity_provisioner.notifications import (
    WebhookNotifier,
    fatal_notification,
    success_notification,
    timeout_notification,
)
from oci_capacity_provisioner.oci_gateway import OciGateway
from oci_capacity_provisioner.policies import DEFAULT_POLICY, GuardrailDecision, evaluate_guardrails
from oci_capacity_provisioner.redaction import mask_ocid
from oci_capacity_provisioner.retry_policy import (
    AvailabilityDomainRotation,
    RetryPlan,
    RunDeadline,
    should_retry_transient,
    transient_backoff,
)
from oci_capacity_provisioner.state import (
    RunState,
    StateStore,
    initialise_state,
    launch_request_from,
)
from oci_capacity_provisioner.ui import NullReporter, Reporter, format_duration
from oci_capacity_provisioner.usage import lookup_duplicates, measure_usage
from oci_capacity_provisioner.validators import read_ssh_public_key, require_home_region


class ShutdownRequested(ProvisionerError):
    """SIGINT or SIGTERM arrived; unwind cleanly."""

    exit_code = ExitCode.INTERRUPTED


@dataclass(slots=True)
class ShutdownSignal:
    """A signal-safe flag the engine polls and waits on.

    Handlers must do almost nothing, so they set an event; every blocking wait
    in the engine is on that event rather than on the clock.
    """

    event: threading.Event = field(default_factory=threading.Event)
    reason: str = ""

    def request(self, reason: str) -> None:
        if not self.reason:
            self.reason = reason
        self.event.set()

    @property
    def requested(self) -> bool:
        return self.event.is_set()

    def wait(self, seconds: float) -> bool:
        """Sleep up to ``seconds``. Returns True if woken by a shutdown."""
        return self.event.wait(timeout=max(0.0, seconds))

    def check(self) -> None:
        if self.requested:
            raise ShutdownRequested(f"Shutting down: {self.reason or 'signal received'}")


class SignalInstaller:
    """Installs SIGINT/SIGTERM handlers for the lifetime of a ``with`` block."""

    def __init__(self, shutdown: ShutdownSignal) -> None:
        self._shutdown = shutdown
        self._previous: dict[int, object] = {}

    def __enter__(self) -> ShutdownSignal:
        for signum, label in ((signal.SIGINT, "SIGINT"), (signal.SIGTERM, "SIGTERM")):
            try:
                self._previous[signum] = signal.getsignal(signum)
                signal.signal(signum, self._make_handler(label))
            except (ValueError, OSError):  # pragma: no cover - non-main thread
                continue
        return self._shutdown

    def _make_handler(self, label: str):  # type: ignore[no-untyped-def]
        def handler(_signum: int, _frame: types.FrameType | None) -> None:
            self._shutdown.request(f"received {label}")

        return handler

    def __exit__(self, *_exc: object) -> None:
        for signum, previous in self._previous.items():
            try:
                signal.signal(signum, previous)  # type: ignore[arg-type]
            except (ValueError, OSError, TypeError):  # pragma: no cover
                continue


@dataclass(slots=True)
class PreflightResult:
    """Everything resolved before the first launch request is built."""

    image: ResolvedImage
    availability_domains: list[str]
    ssh_public_key: str
    guardrail: GuardrailDecision
    existing: list[InstanceInfo]
    state: RunState


class Provisioner:
    """Orchestrates a capacity-aware provisioning run."""

    def __init__(
        self,
        *,
        config: ProvisionerConfig,
        gateway: OciGateway,
        reporter: Reporter | None = None,
        state_store: StateStore | None = None,
        notifier: WebhookNotifier | None = None,
        shutdown: ShutdownSignal | None = None,
        use_capacity_report: bool = True,
    ) -> None:
        self.config = config
        self.gateway = gateway
        self.reporter: Reporter = reporter or NullReporter()
        self.store = state_store or StateStore()
        self.notifier = notifier or WebhookNotifier(
            config.webhook_url,
            enabled=config.notification.enabled,
            timeout_seconds=config.notification.timeout_seconds,
        )
        self.shutdown = shutdown or ShutdownSignal()
        self.use_capacity_report = use_capacity_report
        self.log = get_logger()

    # ------------------------------------------------------------------
    # Pre-flight
    # ------------------------------------------------------------------

    def preflight(self) -> PreflightResult:
        """Resolve inputs and run every gate that must pass before launching.

        Raises :class:`PrecheckError` (or its
        :class:`~oci_capacity_provisioner.errors.GuardrailViolation` subclass)
        rather than returning a verdict, because there is no useful partial
        result: if any gate fails, no request may be sent.
        """
        self.shutdown.check()
        ssh_key = read_ssh_public_key(self.config.instance.ssh_public_key_file)
        require_home_region(self.gateway)

        image = self._guard(
            "resolve the boot image",
            lambda: resolve_image(
                self.gateway,
                self.config.image,
                compartment_id=self.config.oci.compartment_id,
                shape=self.config.instance.shape,
            ),
        )
        self.reporter.detail(f"image: {image.display_name} ({mask_ocid(image.id)})")

        region_domains, domains = self._guard(
            "resolve the availability domains", self._resolve_domains
        )
        self.reporter.detail(f"availability domains: {', '.join(domains)}")

        # Measure over EVERY availability domain in the region, not the subset
        # the user wants to launch into. Boot volumes are listed per domain, so
        # restricting `availability_domains` in config.toml would otherwise hide
        # storage in the domains it excludes and undercount the 200 GB ceiling.
        snapshot = measure_usage(
            self.gateway,
            compartment_id=self.config.oci.compartment_id,
            availability_domains=region_domains,
        )
        if snapshot.measured and not snapshot.complete:
            self.reporter.warn(
                f"allowance.scope: Usage may be higher than measured. {snapshot.incomplete_reason}."
            )
        guardrail = evaluate_guardrails(
            requested_shape=self.config.instance.shape,
            requested_ocpus=self.config.instance.ocpus,
            requested_memory_gb=self.config.instance.memory_gb,
            requested_boot_volume_gb=self.config.instance.boot_volume_gb,
            usage=snapshot.usage,
            policy=DEFAULT_POLICY,
        )

        # Ask OCI directly with a server-side display_name filter rather than
        # reusing the usage snapshot: the snapshot exists to total resources,
        # and duplicate detection deserves its own authoritative query.
        try:
            existing = lookup_duplicates(
                self.gateway,
                compartment_id=self.config.oci.compartment_id,
                display_name=self.config.instance.display_name,
            )
        except Exception as exc:
            classified = classify_exception(exc)
            raise PrecheckError(
                "Could not determine whether an instance named "
                f"{self.config.instance.display_name!r} already exists "
                f"({classified.category}"
                f"{f' / {classified.code}' if classified.code else ''}).",
                remedy=(
                    "Refusing to launch without that answer, because proceeding blind is "
                    "how duplicate instances get created. Grant this user permission to "
                    "read instances in the compartment and try again."
                ),
            ) from exc

        # An existing instance short-circuits the guardrail: we are not going to
        # create anything, so there is nothing to check against the allowance.
        if not existing and not guardrail.allowed:
            self.log.error(
                "guardrail.blocked",
                violations=guardrail.violations,
                projected_ocpus=guardrail.projected_ocpus,
                projected_memory_gb=guardrail.projected_memory_gb,
                projected_storage_gb=guardrail.projected_storage_gb,
            )
            raise GuardrailViolation(
                "Refusing to launch: the request would exceed the Always Free allowance.\n"
                + "\n".join(f"  - {violation}" for violation in guardrail.violations),
                remedy=(
                    "Terminate unused A1 instances or volumes, or reduce ocpus / memory_gb / "
                    "boot_volume_gb in config.toml. These ceilings are not configurable."
                ),
            )

        state = initialise_state(self.store, self.config, image.id, hostname=platform.node())
        self.store.save(state)
        return PreflightResult(
            image=image,
            availability_domains=domains,
            ssh_public_key=ssh_key,
            guardrail=guardrail,
            existing=existing,
            state=state,
        )

    def _guard[T](self, what: str, step: Callable[[], T]) -> T:
        """Run a pre-flight step, converting any stray failure into a PrecheckError.

        Every step here already raises a well-explained ``PrecheckError`` for the
        cases it anticipates. This is the backstop for the ones it does not: a
        throttle, a dropped connection, an SDK exception nobody predicted. Those
        must still stop the run with an accurate category and a remedy, rather
        than reaching the CLI as an unclassified "Unexpected error" — pre-flight
        is exactly where a user is trying to work out what is wrong.
        """
        try:
            return step()
        except (ProvisionerError, ShutdownRequested):
            raise  # already explained; do not re-wrap
        except Exception as exc:
            classified = classify_exception(exc)
            self.log.error("preflight.failed", step=what, **classified.as_log_fields())
            raise PrecheckError(
                f"Could not {what} "
                f"({classified.category}"
                f"{f' / {classified.code}' if classified.code else ''}).",
                remedy=describe_category(classified.category),
            ) from exc

    def _resolve_domains(self) -> tuple[list[str], list[str]]:
        """Return ``(every domain in the region, the domains to launch into)``.

        The two differ when the user restricts ``availability_domains``, and
        conflating them undercounts storage: boot volumes are listed per
        availability domain, so usage must be measured across the whole region
        even when launches deliberately target a subset of it.
        """
        configured = self.config.retry.availability_domains
        discovered = [
            ad.name for ad in self.gateway.list_availability_domains(self.config.oci.compartment_id)
        ]
        if not discovered:
            raise PrecheckError(
                f"No availability domains were returned for region {self.gateway.region}.",
                remedy="Confirm [oci].region names a region this tenancy is subscribed to.",
            )

        if not configured:
            return discovered, discovered

        unknown = [name for name in configured if name not in discovered]
        if unknown:
            raise PrecheckError(
                f"Configured availability domain(s) not present in {self.gateway.region}: "
                f"{', '.join(unknown)}",
                remedy=f"Domains available here: {', '.join(discovered)}",
            )
        return discovered, list(configured)

    # ------------------------------------------------------------------
    # Launch loop
    # ------------------------------------------------------------------

    def run(self, *, single_round: bool = False) -> LaunchOutcome:
        """Execute the provisioning run and return its outcome."""
        preflight = self.preflight()
        state = preflight.state

        if preflight.existing:
            return self._already_exists(preflight.existing[0], state)

        plan = RetryPlan.build(
            interval_seconds=self.config.retry.interval_seconds,
            jitter_seconds=self.config.retry.jitter_seconds,
            max_runtime_hours=self.config.retry.max_runtime_hours,
            single_round=single_round,
        )
        deadline = RunDeadline(max_runtime_seconds=plan.max_runtime_seconds)
        rotation = AvailabilityDomainRotation(preflight.availability_domains)
        observations: list[CapacityObservation] = []

        self.log.info(
            "run.started",
            display_name=self.config.instance.display_name,
            region=self.gateway.region,
            availability_domains=preflight.availability_domains,
            interval_seconds=plan.interval_seconds,
            max_runtime_hours=self.config.retry.max_runtime_hours,
            single_round=single_round,
            image_id=preflight.image.id,
        )

        try:
            return self._loop(preflight, plan, deadline, rotation, observations)
        except ShutdownRequested:
            state.record_terminal("interrupted")
            self.store.save(state)
            self.log.warning("run.interrupted", reason=self.shutdown.reason)
            raise
        finally:
            self.store.save(state)

    def _loop(
        self,
        preflight: PreflightResult,
        plan: RetryPlan,
        deadline: RunDeadline,
        rotation: AvailabilityDomainRotation,
        observations: list[CapacityObservation],
    ) -> LaunchOutcome:
        state = preflight.state
        round_number = 0

        while True:
            self.shutdown.check()
            round_number += 1
            state.rounds = round_number
            self.reporter.heading(
                f"Round {round_number} — {format_duration(deadline.remaining())} of budget left"
            )

            survey = self._survey(rotation.domains)
            if survey is not None:
                observations.extend(survey.observations)
                if survey.warning:
                    self.reporter.warn(survey.warning)

            order = rotation.round_order(order_domains(rotation.domains, survey))
            for domain in order:
                self.shutdown.check()
                if deadline.expired():
                    break
                outcome = self._attempt_domain(preflight, domain, round_number)
                if outcome is not None:
                    outcome.observations.extend(observations)
                    return outcome

            if plan.single_round:
                self.log.info(
                    "run.single_round_complete",
                    rounds=round_number,
                    attempts=state.attempts,
                )
                return self._exhausted(
                    preflight,
                    rounds=round_number,
                    reason="Every availability domain reported no capacity (--once).",
                    observations=observations,
                    notify=False,
                )

            rotation.advance()
            delay = plan.next_delay()
            if not deadline.allows_wait(delay):
                return self._exhausted(
                    preflight,
                    rounds=round_number,
                    reason=(
                        f"Ran out of the {self.config.retry.max_runtime_hours:g}h budget "
                        "without finding capacity."
                    ),
                    observations=observations,
                    notify=True,
                )

            next_attempt = datetime.now(UTC) + timedelta(seconds=delay)
            self.reporter.info(
                f"  No capacity this round. Next attempt at "
                f"{next_attempt.strftime('%H:%M:%S')} UTC (in {format_duration(delay)})."
            )
            self.log.info(
                "round.sleeping",
                round=round_number,
                delay_seconds=round(delay, 1),
                next_attempt_at=next_attempt.isoformat(timespec="seconds"),
            )
            self.store.save(state)
            if self.shutdown.wait(delay):
                self.shutdown.check()

    def _survey(self, domains: list[str]) -> CapacitySurvey | None:
        if not self.use_capacity_report:
            return None
        survey = survey_capacity(
            self.gateway,
            compartment_id=self.config.oci.compartment_id,
            availability_domains=domains,
            shape=self.config.instance.shape,
            ocpus=float(self.config.instance.ocpus),
            memory_gb=float(self.config.instance.memory_gb),
        )
        for observation in survey.observations:
            self.log.info(
                "capacity.report",
                availability_domain=observation.availability_domain,
                status=str(observation.status),
                available_count=observation.available_count,
            )
        if survey.supported and survey.available_domains:
            self.reporter.detail(
                f"capacity report: available in {', '.join(survey.available_domains)}"
            )
        return survey

    # ------------------------------------------------------------------
    # A single availability domain
    # ------------------------------------------------------------------

    def _attempt_domain(
        self, preflight: PreflightResult, domain: str, round_number: int
    ) -> LaunchOutcome | None:
        """Try one availability domain. Returns an outcome only if the run ends."""
        state = preflight.state
        transient_attempt = 0
        token_rotations = 0

        while True:
            self.shutdown.check()

            # Re-check for a duplicate before every single request. A run can
            # last two days; someone may have created the instance by hand, or a
            # previous timed-out request may have landed.
            #
            # If the check itself fails we must not launch: proceeding blind is
            # exactly how two same-named instances get created. Classify the
            # failure and treat it like any other — retry it, or stop — but
            # never skip past it.
            try:
                duplicates = lookup_duplicates(
                    self.gateway,
                    compartment_id=self.config.oci.compartment_id,
                    display_name=self.config.instance.display_name,
                )
            except Exception as exc:  # noqa: BLE001 - classified immediately below
                classified = classify_exception(exc)
                self.log.warning("duplicate_check.failed", **classified.as_log_fields())
                self.reporter.warn(
                    f"    Could not confirm whether {self.config.instance.display_name!r} "
                    "already exists; not sending a launch request."
                )
                can_backoff = (
                    classified.is_transient or classified.category is ErrorCategory.TIMEOUT
                )
                if can_backoff and should_retry_transient(transient_attempt + 1):
                    if self.shutdown.wait(transient_backoff(transient_attempt + 1)):
                        self.shutdown.check()
                    transient_attempt += 1
                    continue
                if classified.retryable or classified.category is ErrorCategory.TIMEOUT:
                    return None  # move on to the next availability domain
                return self._fatal(preflight, classified)

            if duplicates:
                return self._already_exists(duplicates[0], state)

            state.ensure_token_epoch()
            request = launch_request_from(
                self.config,
                availability_domain=domain,
                image_id=preflight.image.id,
                ssh_authorized_keys=preflight.ssh_public_key,
                state=state,
            )

            self.reporter.info(f"  → {domain}: requesting {self.config.instance.shape}…")
            self.log.info(
                "launch.attempt",
                round=round_number,
                attempt=state.attempts + 1,
                **request.redacted_summary(),
            )

            try:
                instance = self.gateway.launch_instance(request)
            except Exception as exc:  # noqa: BLE001 - classified immediately below
                classified = classify_exception(exc)
                state.record_attempt(
                    domain,
                    error_category=str(classified.category),
                    request_id=classified.request_id,
                )
                self.store.save(state)
                self.log.warning(
                    "launch.failed",
                    round=round_number,
                    attempt=state.attempts,
                    availability_domain=domain,
                    **classified.as_log_fields(),
                )
                decision = self._handle_failure(
                    preflight, classified, domain, transient_attempt, token_rotations
                )
                if decision.outcome is not None:
                    return decision.outcome
                if decision.retry_same_domain:
                    if decision.rotated_token:
                        token_rotations += 1
                    else:
                        transient_attempt += 1
                    continue
                return None

            state.record_attempt(domain)
            state.record_success(instance.id)
            self.store.save(state)
            self.reporter.success(f"{domain}: launch accepted ({mask_ocid(instance.id)})")
            self.log.info(
                "launch.accepted",
                round=round_number,
                availability_domain=domain,
                instance_id=instance.id,
            )
            return self._finalise(preflight, instance, round_number)

    @dataclass(slots=True)
    class _FailureDecision:
        """What to do after one failed launch: end, retry here, or move on."""

        outcome: LaunchOutcome | None = None
        retry_same_domain: bool = False
        rotated_token: bool = False

    def _handle_failure(
        self,
        preflight: PreflightResult,
        classified: ClassifiedError,
        domain: str,
        transient_attempt: int,
        rotations: int = 0,
    ) -> _FailureDecision:
        state = preflight.state

        if classified.category is ErrorCategory.CAPACITY:
            self.reporter.info(f"    {domain}: no capacity right now.")
            return self._FailureDecision()

        if classified.needs_reconciliation:
            # The request may have reached the service. Ask OCI before deciding.
            reconciled = self._reconcile(preflight)
            if reconciled is not None:
                return self._FailureDecision(outcome=reconciled)
            if classified.needs_token_rotation:
                # Bounded on purpose. Without a cap, a service that keeps
                # rejecting tokens would spin this domain forever, sending an
                # unbounded stream of LaunchInstance calls — the exact
                # behaviour this project exists to avoid.
                if rotations >= MAX_TOKEN_ROTATIONS_PER_DOMAIN:
                    self.reporter.warn(
                        f"    {domain}: the idempotency token was rejected "
                        f"{rotations + 1} times; moving on."
                    )
                    self.log.warning(
                        "idempotency.rotation_budget_exhausted",
                        availability_domain=domain,
                        rotations=rotations,
                    )
                    return self._FailureDecision()
                state.rotate_token()
                self.store.save(state)
                self.reporter.warn(
                    "    Idempotency token was rejected; minting a new one and retrying."
                )
                self.log.info("idempotency.token_rotated", token_epoch=state.token_epoch)
                return self._FailureDecision(retry_same_domain=True, rotated_token=True)

        # TIMEOUT already passed through _reconcile above (or will re-pass the
        # per-attempt duplicate check before any new LaunchInstance), so if OCI
        # has not created the instance it can safely back off and retry with
        # the same idempotency token rather than aborting the run as fatal.
        if classified.is_transient or classified.category is ErrorCategory.TIMEOUT:
            if should_retry_transient(transient_attempt + 1):
                delay = transient_backoff(transient_attempt + 1)
                self.reporter.warn(
                    f"    {classified.category}: backing off {format_duration(delay)} "
                    "before retrying."
                )
                self.log.info(
                    "launch.transient_backoff",
                    availability_domain=domain,
                    delay_seconds=round(delay, 2),
                    transient_attempt=transient_attempt + 1,
                )
                if self.shutdown.wait(delay):
                    self.shutdown.check()
                return self._FailureDecision(retry_same_domain=True)
            self.reporter.warn(
                f"    {classified.category}: transient retries exhausted for {domain}."
            )
            return self._FailureDecision()

        # Anything else is fatal by design: unknown errors included.
        return self._FailureDecision(outcome=self._fatal(preflight, classified))

    def _reconcile(self, preflight: PreflightResult) -> LaunchOutcome | None:
        """After an ambiguous failure, ask OCI whether the instance exists.

        Local state is never trusted for this. A launch that timed out on the
        client may have succeeded on the server, and the only authority on that
        is the Compute API.
        """
        self.reporter.detail("checking whether the instance was created anyway…")
        try:
            duplicates = lookup_duplicates(
                self.gateway,
                compartment_id=self.config.oci.compartment_id,
                display_name=self.config.instance.display_name,
            )
        except Exception as exc:  # noqa: BLE001 - reconciliation is best-effort
            self.log.warning("reconcile.failed", reason=type(exc).__name__)
            return None
        if not duplicates:
            self.log.info("reconcile.clean", display_name=self.config.instance.display_name)
            return None
        self.log.info("reconcile.found_instance", instance_id=duplicates[0].id)
        return self._already_exists(duplicates[0], preflight.state)

    # ------------------------------------------------------------------
    # Terminal outcomes
    # ------------------------------------------------------------------

    def _finalise(
        self, preflight: PreflightResult, instance: InstanceInfo, round_number: int
    ) -> LaunchOutcome:
        """Wait for RUNNING, fetch addresses, notify, and return success."""
        state = preflight.state
        self.reporter.info("  waiting for the instance to reach RUNNING…")
        try:
            running = self.gateway.wait_for_running(instance.id)
        except Exception as exc:  # noqa: BLE001 - the instance exists either way
            classified = classify_exception(exc)
            self.log.warning(
                "launch.wait_failed", instance_id=instance.id, **classified.as_log_fields()
            )
            self.reporter.warn(
                "The instance was created but did not reach RUNNING within the timeout. "
                "Check `oci-capacity-provisioner status`."
            )
            running = instance

        vnic = self._fetch_vnic(running)
        state.record_success(running.id)
        self.store.save(state)

        self.log.info(
            "run.succeeded",
            instance_id=running.id,
            availability_domain=running.availability_domain,
            lifecycle_state=running.lifecycle_state,
            public_ip=vnic.public_ip if vnic else None,
            private_ip=vnic.private_ip if vnic else None,
            attempts=state.attempts,
            rounds=round_number,
        )
        if self.config.notification.notify_on_success:
            self.notifier.send(
                success_notification(
                    display_name=running.display_name,
                    instance_id=running.id,
                    availability_domain=running.availability_domain,
                    public_ip=vnic.public_ip if vnic else None,
                    private_ip=vnic.private_ip if vnic else None,
                    region=self.gateway.region,
                    attempts=state.attempts,
                )
            )
        return LaunchOutcome(
            succeeded=True,
            instance=running,
            vnic=vnic,
            attempts=state.attempts,
            rounds=round_number,
        )

    def _fetch_vnic(self, instance: InstanceInfo) -> VnicInfo | None:
        try:
            return self.gateway.get_primary_vnic(self.config.oci.compartment_id, instance.id)
        except Exception as exc:  # noqa: BLE001 - addresses are a convenience
            self.log.warning("vnic.lookup_failed", reason=type(exc).__name__)
            return None

    def _already_exists(self, instance: InstanceInfo, state: RunState) -> LaunchOutcome:
        """Treat an existing same-named instance as a successful no-op."""
        state.record_success(instance.id)
        state.record_terminal("already_exists")
        self.store.save(state)
        self.reporter.success(
            f"An instance named {instance.display_name!r} already exists "
            f"({instance.lifecycle_state} in {instance.availability_domain}). "
            "No launch request was sent."
        )
        self.log.info(
            "run.already_exists",
            instance_id=instance.id,
            lifecycle_state=instance.lifecycle_state,
            availability_domain=instance.availability_domain,
        )
        return LaunchOutcome(
            succeeded=True,
            instance=instance,
            vnic=self._fetch_vnic(instance),
            reason="An instance with this display name already exists.",
            attempts=state.attempts,
            already_existed=True,
        )

    def _fatal(self, preflight: PreflightResult, classified: ClassifiedError) -> LaunchOutcome:
        state = preflight.state
        state.record_terminal(f"fatal:{classified.category}")
        self.store.save(state)
        explanation = describe_category(classified.category)
        self.reporter.error(f"{classified.category}: {explanation}")
        if classified.code:
            self.reporter.detail(f"OCI error code: {classified.code}")
        self.log.error("run.fatal", **classified.as_log_fields())
        if self.config.notification.notify_on_fatal:
            self.notifier.send(
                fatal_notification(
                    display_name=self.config.instance.display_name,
                    reason=explanation,
                    category=str(classified.category),
                    attempts=state.attempts,
                )
            )
        return LaunchOutcome(
            succeeded=False,
            reason=explanation,
            attempts=state.attempts,
            fatal=True,
            error_category=str(classified.category),
        )

    def _exhausted(
        self,
        preflight: PreflightResult,
        *,
        rounds: int,
        reason: str,
        observations: list[CapacityObservation],
        notify: bool,
    ) -> LaunchOutcome:
        state = preflight.state
        state.record_terminal("capacity_exhausted")
        self.store.save(state)
        self.reporter.warn(reason)
        self.log.info(
            "run.capacity_exhausted", rounds=rounds, attempts=state.attempts, reason=reason
        )
        if notify and self.config.notification.notify_on_timeout:
            self.notifier.send(
                timeout_notification(
                    display_name=self.config.instance.display_name,
                    attempts=state.attempts,
                    rounds=rounds,
                    runtime_hours=self.config.retry.max_runtime_hours,
                )
            )
        return LaunchOutcome(
            succeeded=False,
            reason=reason,
            attempts=state.attempts,
            rounds=rounds,
            observations=list(observations),
        )


def build_dry_run_request(
    config: ProvisionerConfig, preflight: PreflightResult, domain: str
) -> LaunchRequest:
    """Build the exact request ``launch`` would send, for ``--dry-run`` display."""
    return launch_request_from(
        config,
        availability_domain=domain,
        image_id=preflight.image.id,
        ssh_authorized_keys=preflight.ssh_public_key,
        state=preflight.state,
    )
