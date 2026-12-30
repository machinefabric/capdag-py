"""The full identity a cartridge is addressed by, and how a REQ names it.

The relay switch chooses the cartridge every call goes to and names it in the
REQ's meta under :data:`TARGET_CARTRIDGE_META`; the host that receives the REQ
removes the name and delivers the call to that cartridge, choosing nothing.
(matches Rust ``CartridgeAddress`` and ``TARGET_CARTRIDGE_META``)
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, List, Optional, Tuple, Union

from capdag.bifaci.cartridge_repo import CartridgeChannel
from capdag.bifaci.frame import Frame

#: The REQ meta key the switch names the cartridge a call is addressed to
#: under (:meth:`CartridgeAddress.to_meta`). Only the switch writes it, and the
#: host that receives the REQ delivers it to that cartridge.
TARGET_CARTRIDGE_META = "target_cartridge"

_FIELDS = ("registry_url", "channel", "id", "version", "sha256")


@dataclass(frozen=True)
class CartridgeAddress:
    """The full identity a cartridge is addressed by: its registry (``None``
    for a dev cartridge), channel, id, version and the SHA-256 of its
    directory. An id alone does not name one cartridge: two registries,
    channels or versions may carry it."""

    registry_url: Optional[str]
    channel: CartridgeChannel
    id: str
    version: str
    sha256: str

    @classmethod
    def of(cls, record: Any) -> "CartridgeAddress":
        """The address of an installed cartridge record (anything carrying
        ``registry_url``, ``channel``, ``id``, ``version`` and ``sha256``)."""
        return cls(
            registry_url=record.registry_url,
            channel=CartridgeChannel(record.channel),
            id=record.id,
            version=record.version,
            sha256=record.sha256,
        )

    def names(self, record: Any) -> bool:
        """Whether this address names the installed cartridge record."""
        return self == CartridgeAddress.of(record)

    def __str__(self) -> str:
        registry = self.registry_url if self.registry_url is not None else "dev"
        return f"{self.id} {self.version} ({self.channel.value}, {registry}, sha256 {self.sha256})"

    def to_meta(self) -> dict:
        """The identity as the REQ meta value under
        :data:`TARGET_CARTRIDGE_META`: a map of its five fields,
        ``registry_url`` null for a dev cartridge."""
        return {
            "registry_url": self.registry_url,
            "channel": self.channel.value,
            "id": self.id,
            "version": self.version,
            "sha256": self.sha256,
        }

    def stamp(self, req: Frame) -> None:
        """Address ``req`` to this cartridge: its meta names it under
        :data:`TARGET_CARTRIDGE_META`."""
        if req.meta is None:
            req.meta = {}
        req.meta[TARGET_CARTRIDGE_META] = self.to_meta()

    @classmethod
    def from_meta(cls, value: Any) -> "CartridgeAddress":
        """The identity a REQ meta value under :data:`TARGET_CARTRIDGE_META`
        names. Anything but a map of exactly the five fields, each of its
        type, is refused with a ``ValueError`` naming what is wrong."""
        if not isinstance(value, dict):
            raise ValueError(f"'{TARGET_CARTRIDGE_META}' is not a map: {value!r}")
        for key in value:
            if not isinstance(key, str):
                raise ValueError(f"'{TARGET_CARTRIDGE_META}' has a key that is not text: {key!r}")
            if key not in _FIELDS:
                raise ValueError(f"'{TARGET_CARTRIDGE_META}' has an unknown field '{key}'")
        for name in _FIELDS:
            if name not in value:
                raise ValueError(f"'{TARGET_CARTRIDGE_META}' has no '{name}'")

        def text(name: str) -> str:
            field_value = value[name]
            if not isinstance(field_value, str):
                raise ValueError(f"'{TARGET_CARTRIDGE_META}.{name}' is not text: {field_value!r}")
            return field_value

        registry = value["registry_url"]
        if registry is not None and not isinstance(registry, str):
            raise ValueError(
                f"'{TARGET_CARTRIDGE_META}.registry_url' is neither text nor null: {registry!r}"
            )
        channel_text = text("channel")
        try:
            channel = CartridgeChannel(channel_text)
        except ValueError:
            raise ValueError(
                f"'{TARGET_CARTRIDGE_META}.channel': unknown cartridge channel '{channel_text}'"
            ) from None
        return cls(
            registry_url=registry,
            channel=channel,
            id=text("id"),
            version=text("version"),
            sha256=text("sha256"),
        )


def take_target_cartridge(req: Frame) -> Tuple[Optional[CartridgeAddress], bool]:
    """Remove the address a REQ names from its meta and return it, with
    whether it named one. A name that is not an address raises
    ``ValueError`` naming what is wrong."""
    if req.meta is None or TARGET_CARTRIDGE_META not in req.meta:
        return None, False
    value = req.meta.pop(TARGET_CARTRIDGE_META)
    if not req.meta:
        req.meta = None
    return CartridgeAddress.from_meta(value), True


class Checked(Enum):
    """What the identity check of one cartridge of a host came to."""

    #: It echoed the nonce.
    PASSED = "passed"
    #: It, or its host for it, answered otherwise.
    FAILED = "failed"
    #: Nothing answered in time.
    SILENT = "silent"


class HostReadiness(Enum):
    """What a switch knows of a host once it has no cartridge left to check."""

    READY = "ready"
    #: The host answered no check at all.
    UNANSWERED = "unanswered"


def host_readiness(cartridges: List[Any], checked: List[Checked]) -> Union[CartridgeAddress, HostReadiness]:
    """Whether a host is ready, from the cartridges it holds and what the
    checks made of it so far came to: the cartridge to check next, or the
    answer.

    One cartridge that echoes proves the host's whole path, so the host is
    ready with the first that passes. A cartridge that does not pass is no
    longer attached, and the next attached one is checked, in attach order. A
    host with none left to check is ready with nothing attached, as a host that
    never had one is: its cartridges are at fault, and each says why. Only a
    host that answered none of its checks is not ready."""
    if Checked.PASSED in checked:
        return HostReadiness.READY
    for record in cartridges:
        if record.attachment_error is None:
            return CartridgeAddress.of(record)
    if checked and all(check is Checked.SILENT for check in checked):
        return HostReadiness.UNANSWERED
    return HostReadiness.READY


def has_attached(cartridges: List[Any]) -> bool:
    """Whether a host that says it holds ``cartridges`` has one to check."""
    return isinstance(host_readiness(cartridges, []), CartridgeAddress)
