"""An in-memory :class:`~oci_capacity_provisioner.oci_gateway.OciGateway`.

The fake is driven by a JSON *scenario* so a test can describe a run in data:
"AD-1 and AD-2 are out of capacity, AD-3 succeeds, then the instance exists on
the next run". It raises real ``oci.exceptions.ServiceError`` instances when the
SDK is importable, so the classifier under test sees exactly what production
sees; when it is not, it falls back to a structurally identical stand-in.

It performs no I/O beyond reading the scenario file and writing back the
instances it "created", which is what lets a second CLI invocation observe the
first one's result.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from oci_capacity_provisioner.constants import A1_FLEX_SHAPE
from oci_capacity_provisioner.models import (
    AvailabilityDomain,
    CapacityObservation,
    CapacityStatus,
    CompartmentInfo,
    InstanceInfo,
    InternetRouteStatus,
    LaunchRequest,
    ResolvedImage,
    ShapeInfo,
    SubnetInfo,
    VcnInfo,
    VnicInfo,
    VolumeUsage,
)


class FakeServiceError(Exception):
    """Stand-in for ``oci.exceptions.ServiceError`` with the same attributes."""

    def __init__(
        self,
        status: int,
        code: str,
        headers: dict[str, str] | None = None,
        message: str = "",
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.headers = headers or {}
        self.message = message
        self.request_id = self.headers.get("opc-request-id")


def make_service_error(
    status: int, code: str, message: str, request_id: str = "fake-request-id-0001"
) -> Exception:
    """Build a real ``ServiceError`` when the SDK is present, else the stand-in."""
    headers = {"opc-request-id": request_id}
    try:
        from oci.exceptions import ServiceError  # noqa: PLC0415 - optional at test time

        error: Exception = ServiceError(status, code, headers, message)
        return error
    except ImportError:  # pragma: no cover - the SDK is a declared dependency
        return FakeServiceError(status, code, headers, message)


def out_of_capacity_error() -> Exception:
    """The error OCI raises when an availability domain has no free A1 hosts.

    Code and message follow Oracle's "Known Issues for Compute" entry: service
    code ``InternalError`` with a message similar to "Out of host capacity.".
    """
    return make_service_error(500, "InternalError", "Out of host capacity.")


@dataclass(slots=True)
class ScenarioAttempt:
    """One scripted response to a launch request."""

    availability_domain: str | None = None
    result: str = "capacity"  # capacity | success | error | timeout
    status: int = 500
    code: str = "InternalError"
    message: str = "Out of host capacity."


@dataclass(slots=True)
class Scenario:
    """A declarative description of a simulated tenancy and run."""

    region: str = "us-ashburn-1"
    tenancy_name: str = "example-tenancy"
    tenancy_id: str = "ocid1.tenancy.oc1..aaaaaaaaexampletenancy"
    home_region: str = "us-ashburn-1"
    compartment_id: str = "ocid1.compartment.oc1..aaaaaaaaexamplecompartment"
    subnet_id: str = "ocid1.subnet.oc1.iad.aaaaaaaaexamplesubnet"
    vcn_id: str = "ocid1.vcn.oc1.iad.aaaaaaaaexamplevcn"
    image_id: str = "ocid1.image.oc1.iad.aaaaaaaaexampleimage"
    image_display_name: str = "Canonical-Ubuntu-24.04-aarch64-2025.01.20-0"
    availability_domains: list[str] = field(
        default_factory=lambda: [
            "Uocm:US-ASHBURN-AD-1",
            "Uocm:US-ASHBURN-AD-2",
            "Uocm:US-ASHBURN-AD-3",
        ]
    )
    subnet_prohibits_public_ip: bool = False
    has_internet_route: bool = True
    capacity_report_supported: bool = True
    capacity_available_in: list[str] = field(default_factory=list)
    attempts: list[ScenarioAttempt] = field(default_factory=list)
    instances: list[dict[str, Any]] = field(default_factory=list)
    volumes: list[dict[str, Any]] = field(default_factory=list)
    persist_path: str | None = None

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Scenario:
        attempts = [ScenarioAttempt(**item) for item in payload.pop("attempts", [])]
        known = set(cls.__dataclass_fields__)
        filtered = {key: value for key, value in payload.items() if key in known}
        scenario = cls(**filtered)
        scenario.attempts = attempts
        return scenario

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            key: getattr(self, key) for key in self.__dataclass_fields__ if key != "attempts"
        }
        payload["attempts"] = [
            {k: getattr(attempt, k) for k in attempt.__dataclass_fields__}
            for attempt in self.attempts
        ]
        return payload


def load_scenario(path: Path | str) -> Scenario:
    """Read a scenario from a JSON file."""
    resolved = Path(path).expanduser()
    payload = json.loads(resolved.read_text(encoding="utf-8"))
    scenario = Scenario.from_dict(payload)
    if scenario.persist_path is None:
        scenario.persist_path = str(resolved)
    return scenario


class FakeOciGateway:
    """A scripted, in-memory stand-in for the OCI Compute/Network/Identity APIs."""

    def __init__(self, scenario: Scenario) -> None:
        self.scenario = scenario
        self._attempt_index = 0
        self._instances: list[InstanceInfo] = [
            self._instance_from_payload(item) for item in scenario.instances
        ]
        self.launch_calls: list[LaunchRequest] = []

    # -- persistence so a second CLI run sees the first run's instance ----

    def _persist(self) -> None:
        if not self.scenario.persist_path:
            return
        self.scenario.instances = [
            {
                "id": inst.id,
                "display_name": inst.display_name,
                "lifecycle_state": inst.lifecycle_state,
                "availability_domain": inst.availability_domain,
                "shape": inst.shape,
                "ocpus": inst.ocpus,
                "memory_in_gbs": inst.memory_in_gbs,
            }
            for inst in self._instances
        ]
        Path(self.scenario.persist_path).write_text(
            json.dumps(self.scenario.to_dict(), indent=2), encoding="utf-8"
        )

    @staticmethod
    def _instance_from_payload(payload: dict[str, Any]) -> InstanceInfo:
        return InstanceInfo(
            id=payload["id"],
            display_name=payload["display_name"],
            lifecycle_state=payload.get("lifecycle_state", "RUNNING"),
            availability_domain=payload.get("availability_domain", ""),
            shape=payload.get("shape", A1_FLEX_SHAPE),
            ocpus=float(payload.get("ocpus", 0)),
            memory_in_gbs=float(payload.get("memory_in_gbs", 0)),
            time_created=datetime.now(UTC),
        )

    # -- OciGateway protocol ---------------------------------------------

    @property
    def region(self) -> str:
        return self.scenario.region

    @property
    def tenancy_id(self) -> str:
        return self.scenario.tenancy_id

    def get_tenancy_name(self) -> str:
        return self.scenario.tenancy_name

    def get_home_region(self) -> str | None:
        return self.scenario.home_region

    def list_availability_domains(self, compartment_id: str) -> list[AvailabilityDomain]:
        return [
            AvailabilityDomain(
                name=name,
                id=f"ocid1.availabilitydomain.oc1..fake{index}",
                compartment_id=compartment_id,
            )
            for index, name in enumerate(self.scenario.availability_domains)
        ]

    def list_compartments(
        self, tenancy_id: str, *, include_inaccessible: bool = False
    ) -> list[CompartmentInfo]:
        return [
            CompartmentInfo(id=tenancy_id, name="example-tenancy (root)", lifecycle_state="ACTIVE"),
            CompartmentInfo(
                id=self.scenario.compartment_id, name="example", lifecycle_state="ACTIVE"
            ),
        ]

    def get_subnet(self, subnet_id: str) -> SubnetInfo:
        return SubnetInfo(
            id=subnet_id,
            display_name="example-public-subnet",
            vcn_id=self.scenario.vcn_id,
            compartment_id=self.scenario.compartment_id,
            cidr_block="10.0.0.0/24",
            lifecycle_state="AVAILABLE",
            prohibit_public_ip_on_vnic=self.scenario.subnet_prohibits_public_ip,
            prohibit_internet_ingress=self.scenario.subnet_prohibits_public_ip,
            availability_domain=None,
            route_table_id="ocid1.routetable.oc1.iad.aaaaaaaaexample",
        )

    def list_subnets(self, compartment_id: str, vcn_id: str | None = None) -> list[SubnetInfo]:
        return [self.get_subnet(self.scenario.subnet_id)]

    def get_vcn(self, vcn_id: str) -> VcnInfo:
        return VcnInfo(id=vcn_id, display_name="example-vcn", lifecycle_state="AVAILABLE")

    def check_internet_route(self, subnet: SubnetInfo, compartment_id: str) -> InternetRouteStatus:
        if self.scenario.has_internet_route:
            return InternetRouteStatus(True, "Subnet routes 0.0.0.0/0 to an internet gateway.")
        return InternetRouteStatus(False, "No 0.0.0.0/0 route to an internet gateway.")

    def list_images(
        self,
        compartment_id: str,
        *,
        operating_system: str,
        operating_system_version: str,
        shape: str,
    ) -> list[ResolvedImage]:
        return [
            ResolvedImage(
                id=self.scenario.image_id,
                display_name=self.scenario.image_display_name,
                operating_system=operating_system,
                operating_system_version=operating_system_version,
                time_created=datetime.now(UTC),
            )
        ]

    def get_image(self, image_id: str) -> ResolvedImage:
        return ResolvedImage(
            id=image_id,
            display_name=self.scenario.image_display_name,
            operating_system="Canonical Ubuntu",
            operating_system_version="24.04",
            time_created=datetime.now(UTC),
        )

    def image_supports_shape(self, image_id: str, shape: str) -> bool:
        return shape == A1_FLEX_SHAPE

    def list_shapes(
        self,
        compartment_id: str,
        *,
        availability_domain: str | None = None,
        image_id: str | None = None,
    ) -> list[ShapeInfo]:
        return [
            ShapeInfo(
                shape=A1_FLEX_SHAPE,
                ocpus=1.0,
                memory_in_gbs=6.0,
                billing_type="ALWAYS_FREE",
                is_flexible=True,
            )
        ]

    def _owns(self, compartment_id: str) -> bool:
        """True when this compartment holds the scenario's resources.

        The tenancy root sees them too, which is what lets a test exercise the
        tenancy-wide sweep and its deduplication.
        """
        return compartment_id in {self.scenario.compartment_id, self.scenario.tenancy_id}

    def list_instances(
        self, compartment_id: str, *, display_name: str | None = None
    ) -> list[InstanceInfo]:
        if not self._owns(compartment_id):
            return []
        if display_name is None:
            return list(self._instances)
        return [inst for inst in self._instances if inst.display_name == display_name]

    def get_instance(self, instance_id: str) -> InstanceInfo:
        for instance in self._instances:
            if instance.id == instance_id:
                return instance
        raise make_service_error(404, "NotFound", "Instance not found.")

    def list_volumes(
        self, compartment_id: str, availability_domains: list[str]
    ) -> list[VolumeUsage]:
        if not self._owns(compartment_id):
            return []
        return [
            VolumeUsage(
                id=item["id"],
                display_name=item.get("display_name", ""),
                size_in_gbs=float(item["size_in_gbs"]),
                lifecycle_state=item.get("lifecycle_state", "AVAILABLE"),
                kind=item.get("kind", "boot"),
            )
            for item in self.scenario.volumes
        ]

    def get_capacity_report(
        self,
        *,
        compartment_id: str,
        availability_domain: str,
        shape: str,
        ocpus: float,
        memory_gb: float,
    ) -> CapacityObservation:
        if not self.scenario.capacity_report_supported:
            raise make_service_error(
                404,
                "NotAuthorizedOrNotFound",
                "Authorization failed or requested resource not found.",
            )
        available = availability_domain in self.scenario.capacity_available_in
        return CapacityObservation(
            availability_domain=availability_domain,
            status=CapacityStatus.AVAILABLE if available else CapacityStatus.OUT_OF_HOST_CAPACITY,
            available_count=1 if available else 0,
        )

    def launch_instance(self, request: LaunchRequest) -> InstanceInfo:
        """Return the scripted response for this attempt.

        Attempts are consumed in order. A scripted attempt may pin an
        availability domain, in which case it only matches a request for that
        domain; unpinned attempts match anything. Running off the end of the
        script means "no capacity", so a scenario need only script the
        interesting prefix.
        """
        self.launch_calls.append(request)
        attempt = self._next_attempt(request.availability_domain)

        if attempt.result == "success":
            instance = InstanceInfo(
                id=f"ocid1.instance.oc1.iad.aaaaaaaafake{len(self._instances):04d}",
                display_name=request.display_name,
                lifecycle_state="PROVISIONING",
                availability_domain=request.availability_domain,
                shape=request.shape,
                ocpus=float(request.ocpus),
                memory_in_gbs=float(request.memory_gb),
                time_created=datetime.now(UTC),
            )
            self._instances.append(instance)
            self._persist()
            return instance

        if attempt.result == "timeout":
            raise TimeoutError("The request timed out.")

        if attempt.result == "error":
            raise make_service_error(attempt.status, attempt.code, attempt.message)

        raise out_of_capacity_error()

    def _next_attempt(self, availability_domain: str) -> ScenarioAttempt:
        while self._attempt_index < len(self.scenario.attempts):
            attempt = self.scenario.attempts[self._attempt_index]
            self._attempt_index += 1
            if attempt.availability_domain in (None, availability_domain):
                return attempt
        return ScenarioAttempt(result="capacity")

    def wait_for_running(self, instance_id: str, *, timeout_seconds: int = 900) -> InstanceInfo:
        for index, instance in enumerate(self._instances):
            if instance.id == instance_id:
                running = InstanceInfo(
                    id=instance.id,
                    display_name=instance.display_name,
                    lifecycle_state="RUNNING",
                    availability_domain=instance.availability_domain,
                    shape=instance.shape,
                    ocpus=instance.ocpus,
                    memory_in_gbs=instance.memory_in_gbs,
                    time_created=instance.time_created,
                )
                self._instances[index] = running
                self._persist()
                return running
        raise make_service_error(404, "NotFound", "Instance not found.")

    def get_primary_vnic(self, compartment_id: str, instance_id: str) -> VnicInfo | None:
        return VnicInfo(
            id="ocid1.vnic.oc1.iad.aaaaaaaafakevnic",
            private_ip="10.0.0.42",
            public_ip="203.0.113.42" if not self.scenario.subnet_prohibits_public_ip else None,
            subnet_id=self.scenario.subnet_id,
        )
