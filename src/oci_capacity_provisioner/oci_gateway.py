"""The boundary between this tool and the Oracle Cloud Infrastructure SDK.

Everything above this module talks to :class:`OciGateway`, a narrow protocol
expressed in terms of the project's own dataclasses. Two consequences matter:

* The provisioning logic, the guardrails, and the retry state machine are all
  testable without a tenancy, a network, or a credential.
* SDK model churn is contained to one file.

The protocol is intentionally *not* a thin passthrough of the SDK. It exposes
the handful of questions this tool actually asks, already normalised.
"""

from __future__ import annotations

import configparser
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from oci_capacity_provisioner.constants import (
    RUNNING_WAIT_POLL_SECONDS,
    RUNNING_WAIT_TIMEOUT_SECONDS,
    SSH_AUTHORIZED_KEYS_METADATA_KEY,
)
from oci_capacity_provisioner.errors import ConfigError, OciCallError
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

if TYPE_CHECKING:  # pragma: no cover - import cost avoided at runtime
    from pathlib import Path


@runtime_checkable
class OciGateway(Protocol):
    """The set of OCI operations this tool needs.

    Implementations must translate SDK exceptions unchanged so that
    :func:`oci_capacity_provisioner.errors.classify_exception` sees the real
    ``ServiceError`` and can make an accurate retry decision.
    """

    @property
    def region(self) -> str:
        """The region the client is bound to."""
        ...

    @property
    def tenancy_id(self) -> str:
        """The tenancy OCID from the active profile."""
        ...

    def get_tenancy_name(self) -> str: ...

    def get_home_region(self) -> str | None: ...

    def list_availability_domains(self, compartment_id: str) -> list[AvailabilityDomain]: ...

    def list_compartments(
        self, tenancy_id: str, *, include_inaccessible: bool = False
    ) -> list[CompartmentInfo]: ...

    def get_subnet(self, subnet_id: str) -> SubnetInfo: ...

    def list_subnets(self, compartment_id: str, vcn_id: str | None = None) -> list[SubnetInfo]: ...

    def get_vcn(self, vcn_id: str) -> VcnInfo: ...

    def check_internet_route(self, subnet: SubnetInfo, compartment_id: str) -> InternetRouteStatus:
        """Best-effort check that the subnet has a route to an internet gateway."""
        ...

    def list_images(
        self,
        compartment_id: str,
        *,
        operating_system: str,
        operating_system_version: str,
        shape: str,
    ) -> list[ResolvedImage]: ...

    def get_image(self, image_id: str) -> ResolvedImage: ...

    def image_supports_shape(self, image_id: str, shape: str) -> bool: ...

    def list_shapes(
        self,
        compartment_id: str,
        *,
        availability_domain: str | None = None,
        image_id: str | None = None,
    ) -> list[ShapeInfo]: ...

    def list_instances(
        self, compartment_id: str, *, display_name: str | None = None
    ) -> list[InstanceInfo]: ...

    def get_instance(self, instance_id: str) -> InstanceInfo: ...

    def list_volumes(
        self, compartment_id: str, availability_domains: list[str]
    ) -> list[VolumeUsage]: ...

    def get_capacity_report(
        self,
        *,
        compartment_id: str,
        availability_domain: str,
        shape: str,
        ocpus: float,
        memory_gb: float,
    ) -> CapacityObservation: ...

    def launch_instance(self, request: LaunchRequest) -> InstanceInfo: ...

    def wait_for_running(
        self, instance_id: str, *, timeout_seconds: int = RUNNING_WAIT_TIMEOUT_SECONDS
    ) -> InstanceInfo: ...

    def get_primary_vnic(self, compartment_id: str, instance_id: str) -> VnicInfo | None: ...


# ---------------------------------------------------------------------------
# Real implementation
# ---------------------------------------------------------------------------


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class OciSdkGateway:
    """:class:`OciGateway` backed by the official ``oci`` Python SDK.

    The SDK is imported lazily so that ``--help``, ``version``, and the unit
    suite do not pay its (substantial) import cost.
    """

    def __init__(
        self,
        *,
        profile: str = "DEFAULT",
        region: str | None = None,
        config_file: Path | str | None = None,
        retry_strategy: Any | None = None,
    ) -> None:
        import oci  # noqa: PLC0415 - deliberate lazy import

        self._oci = oci
        location = str(config_file) if config_file else oci.config.DEFAULT_LOCATION
        try:
            self._config: dict[str, Any] = oci.config.from_file(
                file_location=location, profile_name=profile
            )
        except oci.exceptions.ConfigFileNotFound as exc:
            raise ConfigError(
                f"OCI config file not found at {location}.",
                remedy=(
                    "Create ~/.oci/config with an API-key profile. See the "
                    "'OCI API authentication' section of the README."
                ),
            ) from exc
        except oci.exceptions.ProfileNotFound as exc:
            raise ConfigError(
                f"Profile {profile!r} was not found in {location}.",
                remedy="Check the [PROFILE] headings in your OCI config file.",
            ) from exc
        except oci.exceptions.InvalidKeyFilePath as exc:
            raise ConfigError(
                f"OCI API key_file in profile {profile!r} does not exist.",
                remedy=(
                    f"Check the key_file path in {location} and confirm the private key "
                    "file exists with chmod 600."
                ),
            ) from exc
        except (configparser.Error, OSError, ValueError) as exc:
            raise ConfigError(
                f"Could not read OCI config file {location} ({exc}).",
                remedy="Confirm ~/.oci/config is readable and formatted as valid INI sections.",
            ) from exc

        if region:
            self._config["region"] = region

        try:
            oci.config.validate_config(self._config)
        except oci.exceptions.InvalidConfig as exc:
            first_arg = exc.args[0] if exc.args else None
            details = (
                ", ".join(f"{key}: {value}" for key, value in first_arg.items())
                if isinstance(first_arg, dict)
                else str(exc)
            )
            raise ConfigError(
                f"OCI profile {profile!r} is incomplete or malformed ({details}).",
                remedy="Each profile needs user, fingerprint, key_file, tenancy, and region.",
            ) from exc

        # The SDK's own retry strategy covers short-lived transport failures
        # inside a single read call. The long capacity loop lives one layer up
        # and is deliberately kept separate — see ADR 0002.
        self._retry_strategy = (
            retry_strategy if retry_strategy is not None else oci.retry.DEFAULT_RETRY_STRATEGY
        )
        # LaunchInstance is the one call that must NOT inherit that strategy.
        # A temporary host-capacity shortage surfaces as HTTP 500 with the
        # service code `InternalError`, which the default checker treats as a
        # retryable 5xx: leaving it on would fire up to eight LaunchInstance
        # calls over ~10 minutes inside what this tool reports as one attempt.
        # That is precisely the hammering behaviour the project exists to avoid,
        # and it would defeat the availability-domain rotation as well.
        self._launch_retry_strategy = oci.retry.NoneRetryStrategy()
        common = {"retry_strategy": self._retry_strategy}
        try:
            self._identity = oci.identity.IdentityClient(self._config, **common)
            self._compute = oci.core.ComputeClient(self._config, **common)
            self._network = oci.core.VirtualNetworkClient(self._config, **common)
            self._blockstorage = oci.core.BlockstorageClient(self._config, **common)
        except oci.exceptions.MissingPrivateKeyPassphrase as exc:
            raise ConfigError(
                f"The OCI API private key for profile {profile!r} requires a passphrase.",
                remedy=f"Add pass_phrase to [{profile}] in {location}, or use an unencrypted key.",
            ) from exc
        except oci.exceptions.InvalidPrivateKey as exc:
            raise ConfigError(
                f"The OCI API private key for profile {profile!r} could not be loaded.",
                remedy=(
                    f"Check key_file (and pass_phrase, if encrypted) in {location}. "
                    "It must point to a valid PEM private key."
                ),
            ) from exc
        except (oci.exceptions.InvalidKeyFilePath, FileNotFoundError) as exc:
            raise ConfigError(
                f"The OCI API private key file for profile {profile!r} was not found.",
                remedy=f"Check key_file in {location} and confirm the private key file exists.",
            ) from exc
        except (oci.exceptions.InvalidConfig, OSError, ValueError) as exc:
            raise ConfigError(
                f"Could not initialise OCI SDK clients for profile {profile!r}: {exc}",
                remedy=(
                    f"Verify region, key_file, and credentials in {location} "
                    "and check that the key file is readable."
                ),
            ) from exc

    # -- basic properties -------------------------------------------------

    @property
    def region(self) -> str:
        return str(self._config.get("region", ""))

    @property
    def tenancy_id(self) -> str:
        return str(self._config.get("tenancy", ""))

    def get_tenancy_name(self) -> str:
        tenancy = self._identity.get_tenancy(self.tenancy_id).data
        return str(tenancy.name)

    def get_home_region(self) -> str | None:
        subscriptions = self._identity.list_region_subscriptions(self.tenancy_id).data
        for subscription in subscriptions:
            if subscription.is_home_region:
                return str(subscription.region_name)
        return None

    # -- identity ---------------------------------------------------------

    def list_availability_domains(self, compartment_id: str) -> list[AvailabilityDomain]:
        response = self._identity.list_availability_domains(compartment_id)
        return [
            AvailabilityDomain(name=ad.name, id=ad.id, compartment_id=ad.compartment_id)
            for ad in response.data
        ]

    def list_compartments(
        self, tenancy_id: str, *, include_inaccessible: bool = False
    ) -> list[CompartmentInfo]:
        pagination = self._oci.pagination
        compartments = pagination.list_call_get_all_results(
            self._identity.list_compartments,
            tenancy_id,
            compartment_id_in_subtree=True,
            access_level="ANY" if include_inaccessible else "ACCESSIBLE",
            lifecycle_state="ACTIVE",
        ).data
        results = [
            CompartmentInfo(
                id=item.id,
                name=item.name,
                lifecycle_state=item.lifecycle_state,
                description=item.description or "",
            )
            for item in compartments
        ]
        # The tenancy itself is the root compartment and is a legitimate target,
        # but list_compartments never returns it.
        tenancy = self._identity.get_tenancy(tenancy_id).data
        results.insert(
            0,
            CompartmentInfo(
                id=tenancy.id,
                name=f"{tenancy.name} (root)",
                lifecycle_state="ACTIVE",
                description=tenancy.description or "",
            ),
        )
        return results

    # -- networking -------------------------------------------------------

    @staticmethod
    def _subnet_from_sdk(subnet: Any) -> SubnetInfo:
        return SubnetInfo(
            id=subnet.id,
            display_name=subnet.display_name or "",
            vcn_id=subnet.vcn_id,
            compartment_id=subnet.compartment_id or "",
            cidr_block=subnet.cidr_block or "",
            lifecycle_state=subnet.lifecycle_state,
            prohibit_public_ip_on_vnic=bool(subnet.prohibit_public_ip_on_vnic),
            prohibit_internet_ingress=bool(getattr(subnet, "prohibit_internet_ingress", False)),
            availability_domain=subnet.availability_domain,
            route_table_id=subnet.route_table_id,
        )

    def get_subnet(self, subnet_id: str) -> SubnetInfo:
        return self._subnet_from_sdk(self._network.get_subnet(subnet_id).data)

    def list_subnets(self, compartment_id: str, vcn_id: str | None = None) -> list[SubnetInfo]:
        kwargs: dict[str, Any] = {"lifecycle_state": "AVAILABLE"}
        if vcn_id:
            kwargs["vcn_id"] = vcn_id
        subnets = self._oci.pagination.list_call_get_all_results(
            self._network.list_subnets, compartment_id, **kwargs
        ).data
        return [self._subnet_from_sdk(subnet) for subnet in subnets]

    def get_vcn(self, vcn_id: str) -> VcnInfo:
        vcn = self._network.get_vcn(vcn_id).data
        return VcnInfo(
            id=vcn.id, display_name=vcn.display_name or "", lifecycle_state=vcn.lifecycle_state
        )

    def check_internet_route(self, subnet: SubnetInfo, compartment_id: str) -> InternetRouteStatus:
        """Look for a 0.0.0.0/0 rule pointing at an enabled internet gateway.

        Returns ``reachable=None`` when the answer cannot be determined — for
        example when the caller may launch instances but may not read route
        tables. That is reported as a warning, never as a hard failure.
        """
        # ListInternetGateways is compartment-scoped, and a gateway lives in the
        # VCN's compartment — commonly a shared network compartment, not the one
        # instances are launched into. Search the subnet's compartment first and
        # fall back to the caller's, so a perfectly routed subnet is not reported
        # as unreachable just because the network lives elsewhere.
        candidates = [c for c in (subnet.compartment_id, compartment_id) if c]
        gateways = []
        for candidate in dict.fromkeys(candidates):
            try:
                found = self._oci.pagination.list_call_get_all_results(
                    self._network.list_internet_gateways,
                    candidate,
                    vcn_id=subnet.vcn_id,
                ).data
            except Exception as exc:  # noqa: BLE001 - degraded check, never fatal
                return InternetRouteStatus(None, f"Could not list internet gateways: {exc}")
            gateways.extend(found)

        enabled_gateway_ids = {
            gw.id for gw in gateways if gw.is_enabled and gw.lifecycle_state == "AVAILABLE"
        }
        if not enabled_gateway_ids:
            # Not a definitive "no": the gateway may sit in a compartment this
            # user cannot enumerate. Saying "cannot confirm" is honest; saying
            # "no internet gateway" about a working VCN is a false alarm.
            return InternetRouteStatus(
                None,
                "No enabled internet gateway was visible for this VCN in the "
                "compartments checked; it may live in one you cannot list.",
            )

        route_table_id = subnet.route_table_id
        if not route_table_id:
            return InternetRouteStatus(None, "Subnet has no route table association to inspect.")
        try:
            route_table = self._network.get_route_table(route_table_id).data
        except Exception as exc:  # noqa: BLE001 - degraded check, never fatal
            return InternetRouteStatus(None, f"Could not read the subnet route table: {exc}")

        for rule in route_table.route_rules or []:
            destination = rule.destination or ""
            if destination in {"0.0.0.0/0"} and rule.network_entity_id in enabled_gateway_ids:
                return InternetRouteStatus(
                    True, "Subnet routes 0.0.0.0/0 to an enabled internet gateway."
                )
        return InternetRouteStatus(
            False,
            "The subnet route table has no 0.0.0.0/0 rule pointing at an internet gateway.",
        )

    # -- images and shapes ------------------------------------------------

    @staticmethod
    def _image_from_sdk(image: Any) -> ResolvedImage:
        return ResolvedImage(
            id=image.id,
            display_name=image.display_name or "",
            operating_system=image.operating_system or "",
            operating_system_version=image.operating_system_version or "",
            time_created=getattr(image, "time_created", None),
        )

    def list_images(
        self,
        compartment_id: str,
        *,
        operating_system: str,
        operating_system_version: str,
        shape: str,
    ) -> list[ResolvedImage]:
        """List AVAILABLE images for an OS/version that the shape can boot.

        Passing ``shape`` makes the Compute service do the compatibility
        filtering, which is what keeps an x86 image from ever being considered
        for an Arm shape.
        """
        images = self._oci.pagination.list_call_get_all_results(
            self._compute.list_images,
            compartment_id,
            operating_system=operating_system,
            operating_system_version=operating_system_version,
            shape=shape,
            lifecycle_state="AVAILABLE",
            sort_by="TIMECREATED",
            sort_order="DESC",
        ).data
        return [self._image_from_sdk(image) for image in images]

    def get_image(self, image_id: str) -> ResolvedImage:
        return self._image_from_sdk(self._compute.get_image(image_id).data)

    def image_supports_shape(self, image_id: str, shape: str) -> bool:
        entries = self._oci.pagination.list_call_get_all_results(
            self._compute.list_image_shape_compatibility_entries, image_id
        ).data
        return any(entry.shape == shape for entry in entries)

    def list_shapes(
        self,
        compartment_id: str,
        *,
        availability_domain: str | None = None,
        image_id: str | None = None,
    ) -> list[ShapeInfo]:
        kwargs: dict[str, Any] = {}
        if availability_domain:
            kwargs["availability_domain"] = availability_domain
        if image_id:
            kwargs["image_id"] = image_id
        shapes = self._oci.pagination.list_call_get_all_results(
            self._compute.list_shapes, compartment_id, **kwargs
        ).data
        return [
            ShapeInfo(
                shape=shape.shape,
                ocpus=shape.ocpus,
                memory_in_gbs=shape.memory_in_gbs,
                billing_type=getattr(shape, "billing_type", None),
                is_flexible=getattr(shape, "is_flexible", None),
            )
            for shape in shapes
        ]

    # -- instances --------------------------------------------------------

    @staticmethod
    def _instance_from_sdk(instance: Any) -> InstanceInfo:
        shape_config = getattr(instance, "shape_config", None)
        return InstanceInfo(
            id=instance.id,
            display_name=instance.display_name or "",
            lifecycle_state=instance.lifecycle_state,
            availability_domain=instance.availability_domain or "",
            shape=instance.shape or "",
            ocpus=_as_float(getattr(shape_config, "ocpus", None)),
            memory_in_gbs=_as_float(getattr(shape_config, "memory_in_gbs", None)),
            time_created=getattr(instance, "time_created", None),
            fault_domain=getattr(instance, "fault_domain", None),
        )

    def list_instances(
        self, compartment_id: str, *, display_name: str | None = None
    ) -> list[InstanceInfo]:
        kwargs: dict[str, Any] = {}
        if display_name:
            kwargs["display_name"] = display_name
        instances = self._oci.pagination.list_call_get_all_results(
            self._compute.list_instances, compartment_id, **kwargs
        ).data
        return [self._instance_from_sdk(instance) for instance in instances]

    def get_instance(self, instance_id: str) -> InstanceInfo:
        return self._instance_from_sdk(self._compute.get_instance(instance_id).data)

    # -- storage ----------------------------------------------------------

    def list_volumes(
        self, compartment_id: str, availability_domains: list[str]
    ) -> list[VolumeUsage]:
        """Total boot and block volumes across the given availability domains.

        ``list_boot_volumes`` is scoped per availability domain, so the caller
        must supply the full AD list for the region or the total will be wrong —
        which is exactly why an empty AD list makes the guardrail fail closed.
        """
        usage: list[VolumeUsage] = []
        for ad in availability_domains:
            boot_volumes = self._oci.pagination.list_call_get_all_results(
                self._blockstorage.list_boot_volumes,
                availability_domain=ad,
                compartment_id=compartment_id,
            ).data
            usage.extend(
                VolumeUsage(
                    id=vol.id,
                    display_name=vol.display_name or "",
                    size_in_gbs=_as_float(vol.size_in_gbs),
                    lifecycle_state=vol.lifecycle_state,
                    kind="boot",
                )
                for vol in boot_volumes
            )
        block_volumes = self._oci.pagination.list_call_get_all_results(
            self._blockstorage.list_volumes, compartment_id=compartment_id
        ).data
        usage.extend(
            VolumeUsage(
                id=vol.id,
                display_name=vol.display_name or "",
                size_in_gbs=_as_float(vol.size_in_gbs),
                lifecycle_state=vol.lifecycle_state,
                kind="block",
            )
            for vol in block_volumes
        )
        return usage

    # -- capacity ---------------------------------------------------------

    def get_capacity_report(
        self,
        *,
        compartment_id: str,
        availability_domain: str,
        shape: str,
        ocpus: float,
        memory_gb: float,
    ) -> CapacityObservation:
        """Ask the Compute Capacity Report API about one AD.

        The report is advisory. It does not reserve anything and it can be stale
        by the time the launch is sent, so a positive report never replaces the
        launch itself and a negative one only reorders work.
        """
        models = self._oci.core.models
        details = models.CreateComputeCapacityReportDetails(
            compartment_id=compartment_id,
            availability_domain=availability_domain,
            shape_availabilities=[
                models.CreateCapacityReportShapeAvailabilityDetails(
                    instance_shape=shape,
                    instance_shape_config=models.CapacityReportInstanceShapeConfig(
                        ocpus=ocpus, memory_in_gbs=memory_gb
                    ),
                )
            ],
        )
        report = self._compute.create_compute_capacity_report(details).data
        availabilities = list(report.shape_availabilities or [])
        if not availabilities:
            return CapacityObservation(
                availability_domain=availability_domain,
                status=CapacityStatus.UNKNOWN,
                detail="Capacity report returned no shape availability entries.",
            )
        entry = availabilities[0]
        try:
            status = CapacityStatus(entry.availability_status)
        except ValueError:
            status = CapacityStatus.UNKNOWN
        return CapacityObservation(
            availability_domain=availability_domain,
            status=status,
            available_count=getattr(entry, "available_count", None),
            detail=str(entry.availability_status),
        )

    # -- launch -----------------------------------------------------------

    def launch_instance(self, request: LaunchRequest) -> InstanceInfo:
        """Send exactly one ``LaunchInstance`` call.

        The ``opc-retry-token`` is what makes a timed-out call safe to repeat:
        OCI returns the original instance instead of creating a second one. The
        token is stable for a logical request and only rotates when the request
        itself changes. See ADR 0004.
        """
        models = self._oci.core.models
        details = models.LaunchInstanceDetails(
            display_name=request.display_name,
            availability_domain=request.availability_domain,
            compartment_id=request.compartment_id,
            shape=request.shape,
            shape_config=models.LaunchInstanceShapeConfigDetails(
                ocpus=float(request.ocpus),
                memory_in_gbs=float(request.memory_gb),
            ),
            source_details=models.InstanceSourceViaImageDetails(
                image_id=request.image_id,
                boot_volume_size_in_gbs=request.boot_volume_gb,
            ),
            create_vnic_details=models.CreateVnicDetails(
                subnet_id=request.subnet_id,
                assign_public_ip=request.assign_public_ip,
            ),
            metadata={SSH_AUTHORIZED_KEYS_METADATA_KEY: request.ssh_authorized_keys},
            # fault_domain is deliberately omitted: pinning one reduces the
            # chance of finding capacity and Oracle picks a sensible default.
        )
        response = self._compute.launch_instance(
            details,
            opc_retry_token=request.idempotency_token,
            retry_strategy=self._launch_retry_strategy,
        )
        return self._instance_from_sdk(response.data)

    def wait_for_running(
        self, instance_id: str, *, timeout_seconds: int = RUNNING_WAIT_TIMEOUT_SECONDS
    ) -> InstanceInfo:
        response = self._compute.get_instance(instance_id)
        waited = self._oci.wait_until(
            self._compute,
            response,
            "lifecycle_state",
            "RUNNING",
            max_interval_seconds=RUNNING_WAIT_POLL_SECONDS,
            max_wait_seconds=timeout_seconds,
        )
        return self._instance_from_sdk(waited.data)

    def get_primary_vnic(self, compartment_id: str, instance_id: str) -> VnicInfo | None:
        attachments = self._oci.pagination.list_call_get_all_results(
            self._compute.list_vnic_attachments, compartment_id, instance_id=instance_id
        ).data
        for attachment in attachments:
            if attachment.lifecycle_state != "ATTACHED" or not attachment.vnic_id:
                continue
            vnic = self._network.get_vnic(attachment.vnic_id).data
            if not vnic.is_primary:
                continue
            return VnicInfo(
                id=vnic.id,
                private_ip=vnic.private_ip,
                public_ip=vnic.public_ip,
                subnet_id=vnic.subnet_id,
            )
        return None


def build_gateway(
    *,
    profile: str,
    region: str | None,
    config_file: Path | str | None = None,
) -> OciGateway:
    """Construct the real gateway, translating SDK import problems into config errors."""
    try:
        return OciSdkGateway(profile=profile, region=region, config_file=config_file)
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise OciCallError(
            "The Oracle OCI Python SDK is not installed.",
            remedy="Reinstall the tool from GitHub or from a GitHub release wheel.",
        ) from exc
