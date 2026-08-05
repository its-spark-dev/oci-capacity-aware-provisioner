"""Boot image resolution and verification.

Two paths lead here:

* the user pinned ``image_id``, in which case the image is *verified* — it must
  exist in this region, be a Linux image, and be launchable on the target shape;
* the user left it empty, in which case the newest matching Arm platform image
  is discovered through the Compute API.

Discovery is the recommended mode. Image OCIDs are region-scoped, so a pinned ID
silently makes a config file non-portable, and platform images are re-published
regularly.
"""

from __future__ import annotations

import re
from typing import Final

from oci_capacity_provisioner.errors import (
    ConfigError,
    ErrorCategory,
    PrecheckError,
    classify_exception,
    describe_category,
)
from oci_capacity_provisioner.models import ImageSection, ResolvedImage
from oci_capacity_provisioner.oci_gateway import OciGateway
from oci_capacity_provisioner.redaction import mask_ocid

# Oracle's Arm platform images carry the architecture in the display name, for
# example "Canonical-Ubuntu-24.04-aarch64-2025.01.20-0". There is no dedicated
# architecture field on oci.core.models.Image, so the name is the only in-band
# signal; shape compatibility (checked separately) is the authoritative one.
_AARCH64_NAME_RE: Final = re.compile(r"aarch64|arm64", re.IGNORECASE)

# Image families that must never be selected for this tool's use case.
_DISALLOWED_OS_RE: Final = re.compile(r"windows", re.IGNORECASE)

# "Minimal" images ship without the full cloud-init/agent surface most users
# expect from a general-purpose instance; prefer the standard image when both
# match, but do not exclude minimal outright.
_MINIMAL_NAME_RE: Final = re.compile(r"minimal", re.IGNORECASE)


def looks_aarch64(image: ResolvedImage) -> bool:
    """True when the image display name advertises an Arm build."""
    return bool(_AARCH64_NAME_RE.search(image.display_name))


def is_windows(image: ResolvedImage) -> bool:
    """True when the image is a Windows image."""
    return bool(
        _DISALLOWED_OS_RE.search(image.operating_system)
        or _DISALLOWED_OS_RE.search(image.display_name)
    )


def _sort_key(image: ResolvedImage) -> tuple[int, float, str]:
    """Rank candidates: standard before minimal, newest first, name as tiebreak."""
    minimal_penalty = 1 if _MINIMAL_NAME_RE.search(image.display_name) else 0
    created = -image.time_created.timestamp() if image.time_created else 0.0
    return (minimal_penalty, created, image.display_name)


def select_latest(images: list[ResolvedImage]) -> ResolvedImage | None:
    """Pick the best candidate from a compatibility-filtered image list."""
    usable = [image for image in images if not is_windows(image) and looks_aarch64(image)]
    if not usable:
        # The Compute API already filtered by shape, so an empty result here
        # means the naming heuristic disagreed. Trust the API filter and fall
        # back to it rather than failing a launch over a name.
        usable = [image for image in images if not is_windows(image)]
    if not usable:
        return None
    return sorted(usable, key=_sort_key)[0]


def verify_pinned_image(gateway: OciGateway, image_id: str, *, shape: str) -> ResolvedImage:
    """Confirm a user-pinned image OCID is usable for the target shape.

    Raises :class:`PrecheckError` rather than letting the launch fail later with
    an opaque ``InvalidParameter``, because the two most common mistakes — an
    image OCID copied from another region, and an x86 image — produce error text
    that does not explain itself.
    """
    try:
        image = gateway.get_image(image_id)
    except Exception as exc:
        classified = classify_exception(exc)
        if classified.category in {ErrorCategory.NOT_FOUND, ErrorCategory.PERMISSION}:
            # The overwhelmingly common cause, and worth naming directly.
            remedy = (
                "Image OCIDs are region-specific. Confirm the image exists in "
                f"{gateway.region} and that your policy grants read access to it, or "
                "leave image_id empty to resolve one automatically."
            )
        else:
            # Do NOT blame the region for a throttle or a network blip: a wrong
            # remedy sends people to debug the wrong thing.
            remedy = (
                f"{describe_category(classified.category)} This is not an image "
                "problem — retry once the underlying issue clears."
            )
        raise PrecheckError(
            f"Image {mask_ocid(image_id)} could not be read in {gateway.region} "
            f"({classified.category}"
            f"{f' / {classified.code}' if classified.code else ''}).",
            remedy=remedy,
        ) from exc

    if is_windows(image):
        raise PrecheckError(
            f"Image {image.display_name!r} is a Windows image.",
            remedy="Choose a Linux Arm image; this tool provisions Ubuntu by default.",
        )

    try:
        compatible = gateway.image_supports_shape(image_id, shape)
    except Exception as exc:
        # Never let this escape unclassified. Shape compatibility is the check
        # that keeps an x86 image off an Arm shape, so not being able to run it
        # must stop the launch with an explanation, not a raw SDK exception.
        classified = classify_exception(exc)
        raise PrecheckError(
            f"Could not confirm that image {mask_ocid(image_id)} supports {shape} "
            f"({classified.category}"
            f"{f' / {classified.code}' if classified.code else ''}).",
            remedy=(
                f"{describe_category(classified.category)} Refusing to launch without "
                "that confirmation, because an incompatible image cannot boot."
            ),
        ) from exc

    if not compatible:
        raise PrecheckError(
            f"Image {image.display_name!r} is not compatible with {shape}.",
            remedy=(
                f"{shape} is an Arm (aarch64) shape. Pick an aarch64 image, or leave "
                "image_id empty so a compatible one is resolved automatically."
            ),
        )
    return image


def resolve_image(
    gateway: OciGateway,
    image_config: ImageSection,
    *,
    compartment_id: str,
    shape: str,
) -> ResolvedImage:
    """Return the image to boot, verifying whichever path produced it."""
    if image_config.image_id:
        return verify_pinned_image(gateway, image_config.image_id, shape=shape)

    candidates = gateway.list_images(
        compartment_id,
        operating_system=image_config.operating_system,
        operating_system_version=image_config.operating_system_version,
        shape=shape,
    )
    if not candidates:
        raise PrecheckError(
            f"No {image_config.operating_system} {image_config.operating_system_version} "
            f"image compatible with {shape} was found in region {gateway.region}.",
            remedy=(
                "Check the operating_system and operating_system_version values in "
                "[image]. They must match Oracle's platform image names exactly, for "
                "example 'Canonical Ubuntu' and '24.04'."
            ),
        )

    selected = select_latest(candidates)
    if selected is None:  # pragma: no cover - guarded by the emptiness check above
        raise PrecheckError(
            f"No usable image remained after filtering {len(candidates)} candidate(s)."
        )
    return selected


def validate_image_section(image_config: ImageSection) -> None:
    """Static checks that need no network access."""
    if image_config.image_id and image_config.prefer_latest:
        # Not contradictory enough to reject, but worth being explicit that the
        # pin wins so nobody thinks prefer_latest silently upgrades them.
        return
    if not image_config.operating_system:
        raise ConfigError("[image] operating_system must not be empty when image_id is unset.")
    if not image_config.operating_system_version:
        raise ConfigError(
            "[image] operating_system_version must not be empty when image_id is unset."
        )
