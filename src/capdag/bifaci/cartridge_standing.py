"""What discovery and a host both ask of installed cartridges by their
identities: which are twins, and the caps of a cartridge's groups."""

from typing import Any, Callable, Dict, List, Tuple

from capdag import _formal as model
from capdag.bifaci.cartridge_address import CartridgeAddress


def cap_urns_of(cap_groups: List[Any]) -> List[str]:
    """The cap URNs of ``cap_groups``, each once, in first-seen order."""
    urns: Dict[str, None] = {}
    for group in cap_groups:
        for cap in group.get("caps", []):
            urn = cap.get("urn", "") if isinstance(cap, dict) else getattr(cap, "urn", "")
            if urn:
                urns[urn] = None
    return list(urns)


def twins_among(cartridges: List[CartridgeAddress], place: Callable[[int], str]) -> List[Tuple[int, str]]:
    """Of ``cartridges``, by their full identities, the places of those that share
    theirs with another (``CapDAG.Registry.Standing.twinsOf``), each with what it
    is refused with. ``place`` says where the one at an index is.

    A call is addressed to a cartridge by its identity, so two of one identity
    cannot be addressed apart, and neither is attached."""
    twins = model.twins_of([str(cartridge) for cartridge in cartridges])
    said = []
    for at in twins:
        places = [place(other) for other in twins if cartridges[other] == cartridges[at]]
        said.append((
            at,
            f"cartridge {cartridges[at]} is on this host {len(places)} times ({', '.join(places)}): "
            "a call is addressed to a cartridge by its identity, so none of them is attached; "
            "remove all but one",
        ))
    return said
