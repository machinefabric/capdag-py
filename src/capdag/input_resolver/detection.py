"""What a file is: the one detection every host runs.

A file's extension names the file media types the fabric declares for it
(its candidates: every definition in the pinned manifest that carries the
``ext=`` file-type tag and lists the extension, in the structural order of
their URNs, :meth:`FabricRegistry.file_media_for_extension`). Each candidate
is the kind a file may be, read complete: a key it does not name the file does
not have. Its content decides between them, by the proved model
(``capdag/formal/CapDAG/Detect.lean``, generated into ``capdag._formal``):

- a candidate whose definition declares validation rules the content fails
  never stands;
- a candidate under a cartridge's content-inspection adapter stands only if a
  consulted cartridge claims the file as it, or as a kind inside it (the
  adapter speaks for its whole domain);
- any other candidate stands if the content met rules it declares, or if it
  is a base of the extension that no proven candidate is disjoint from: the
  extension presumes it, and what the bytes prove (rules met, or a cartridge's
  claim) outweighs that presumption.

A file two of whose standing candidates no file can be at once is refused,
naming both (:class:`TwoKindsError`): either nothing in its bytes proves
either, or its bytes prove both. What stands is refined by the value adapters;
each line of refinement then keeps only its most specific member. A ``list``
tag stays: it says what the content is (a CSV file is a list of records),
never how many values are in transit, which is the planner's ``is_sequence``.
What is left is what the file is; more than one is a genuine alternative a
host may offer. :func:`primary_media` picks the one a host that cannot ask
uses, of what detection settled.

Without the bytes (a source named by its extension, a host with no file in
hand) a file is one of the kinds its extension names, and so the least type
that holds them all, their join (:func:`extension_type`); an extension whose
join has a shape that is no file type names no source and is refused, naming
its kinds (:class:`NamesNoSourceError`).

What this module does itself is the I/O the model is handed: reading the
content, evaluating each definition's rules against it, and asking the
cartridges.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Protocol, Sequence, Tuple, Union

from tagged_urn import TaggedUrnError

from capdag import _formal as model
from capdag.fabric.registry import FabricRegistry, FabricRegistryError
from capdag.input_resolver.adapter import CartridgeAdapterInvoker, MAX_CONTENT_INSPECTION_BYTES
from capdag.input_resolver.types import (
    FabricUnavailableError,
    InputResolverError,
    InspectionFailedError,
    InspectionFailure,
    IoError,
    NotInspectedError,
    NamesNoSourceError,
    NoExtensionError,
    NotFoundError,
    PermissionDeniedError,
    TwoKindsError,
    UnknownExtensionError,
)
from capdag.input_resolver.value_adapter import ValueAdapterError
from capdag.input_resolver.value_adapter_registry import ValueAdapterRegistry
from capdag.media.spec import MediaValidation
from capdag.urn.media_urn import MediaUrn, MediaUrnError

_log = logging.getLogger("capdag.input_resolver")

_URN_ERRORS = (TaggedUrnError, MediaUrnError)


@dataclass(frozen=True)
class FileMediaCandidate:
    """One file media type a file's extension names, with the validation
    rules its definition declares."""

    urn: MediaUrn
    validation: Optional[MediaValidation]


@dataclass
class AdapterVerdict:
    """The cartridges whose content-inspection adapters cover some of a
    file's candidates, and what each of them claims the file is."""

    #: The adapter URNs of every cartridge consulted.
    owners: List[MediaUrn] = field(default_factory=list)
    #: Every media URN a consulted cartridge claimed the file as.
    claimed: List[MediaUrn] = field(default_factory=list)


class AdapterSource(Protocol):
    """Where a host's content-inspection adapters come from: which cartridges
    to consult for a file whose candidates these are, as
    ``(cartridge id, adapter URN)`` pairs. The host's
    :class:`~capdag.input_resolver.adapters.MediaAdapterRegistry` is one."""

    def adapters_for(self, candidates: Sequence[MediaUrn]) -> List[Tuple[str, MediaUrn]]:
        ...


class NoAdapters:
    """A host with no content-inspection adapters."""

    def adapters_for(self, candidates: Sequence[MediaUrn]) -> List[Tuple[str, MediaUrn]]:
        return []


class NoInvoker:
    """A host that asks no cartridge: it has none to ask."""

    async def invoke_adapter_selection(self, cartridge_id: str, file_path: Path) -> Optional[list[str]]:
        raise RuntimeError(
            f"a host with no adapters was asked to consult cartridge '{cartridge_id}'"
        )


class _Unsound(ValueError):
    """A definition, or a value adapter, the content cannot be judged by: an
    invalid validation pattern, or a refinement that is no media URN."""


@dataclass
class FileMedia:
    """What a file is."""

    path: Path
    size_bytes: int
    #: The file's extension, lowercased.
    extension: str
    #: Every file media type the fabric declares for the extension.
    candidates: List[str]
    #: What the file is: one entry, or several genuine alternatives, in the
    #: candidates' order.
    media: List[str]

    def primary(self) -> str:
        """The one media a host that cannot ask labels the file with: the
        primary of what detection settled (:func:`primary_media`)."""
        chosen = primary_media(self.media)
        if chosen is None:
            raise AssertionError(f"the detected media of {self.path} is empty")
        return chosen


@dataclass(frozen=True)
class Content:
    """What detection reads of a file: its first bytes, at most
    ``MAX_CONTENT_INSPECTION_BYTES``, and whether they are the whole file."""

    data: bytes
    #: Whether ``data`` is the whole file, rather than the window read of a
    #: longer one.
    whole: bool = True

    def text(self) -> Optional[str]:
        """The bytes as UTF-8 text, decoded as a stream: a character the
        window of a longer file divides at its end is the window's, not the
        encoding's, and is left out. None when the bytes are no UTF-8."""
        data = self.data if self.whole else self.data[: len(self.data) - _divided_tail(self.data)]
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None


#: The range the byte after a lead must fall in, where it is not 80-BF.
_SECOND_BYTE = {0xE0: (0xA0, 0xBF), 0xED: (0x80, 0x9F), 0xF0: (0x90, 0xBF), 0xF4: (0x80, 0x8F)}


def _divided_tail(data: bytes) -> int:
    """How many bytes at the end of ``data`` begin a character it divides: a
    lead byte (C2-DF, E0-EF or F0-F4) followed by fewer bytes than the lead
    needs, the first of them in its lead's range. 0 when the end is no such
    beginning, so bytes that begin no character stay and are no UTF-8."""
    for back in range(1, min(3, len(data)) + 1):
        lead = data[-back]
        if lead & 0xC0 == 0x80:
            continue
        needed = 2 if 0xC2 <= lead <= 0xDF else 3 if 0xE0 <= lead <= 0xEF else 4 if 0xF0 <= lead <= 0xF4 else 0
        if back >= needed:
            return 0
        low, high = _SECOND_BYTE.get(lead, (0x80, 0xBF))
        if back >= 2 and not low <= data[-back + 1] <= high:
            return 0
        return back
    return 0


def _number(text: str) -> Optional[float]:
    """The number ``text`` spells, as a decimal or float literal, or None."""
    if "_" in text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _meets(read: Content, urn: MediaUrn, rules: MediaValidation) -> bool:
    """Does the content meet the rules? An invalid pattern is a defect of
    the definition and an error naming it."""
    text = read.text()
    content = read.data
    if rules.signature is not None:
        try:
            held = rules.signature.held_by(content)
        except ValueError as e:
            raise _Unsound(f"the media definition '{urn}' declares an invalid signature: {e}") from e
        if not held:
            return False
    if rules.pattern is not None:
        try:
            compiled = re.compile(rules.pattern)
        except re.error as e:
            raise _Unsound(
                f"the media definition '{urn}' declares an invalid validation pattern "
                f"'{rules.pattern}': {e}"
            ) from e
        if text is None or compiled.search(text) is None:
            return False
    if rules.min_length is not None and len(content) < rules.min_length:
        return False
    if rules.max_length is not None and len(content) > rules.max_length:
        return False
    if rules.allowed_values is not None:
        if text is None or text.strip() not in rules.allowed_values:
            return False
    if rules.min is not None or rules.max is not None:
        value = _number(text.strip()) if text is not None else None
        if value is None:
            return False
        if rules.min is not None and value < rules.min:
            return False
        if rules.max is not None and value > rules.max:
            return False
    return True


def _rules_verdict(content: Content, candidate: FileMediaCandidate) -> model.Rules:
    """What a candidate's rules say of the content, as the model takes it. A
    kind that says its encoding is UTF-8 (``enc=utf8``) is refuted by bytes
    that are no UTF-8, whatever rules it declares: what a kind says of its
    encoding, its bytes show. That check refutes and never proves."""
    if candidate.urn.has_tag("enc", "utf8") and content.text() is None:
        return model.RulesUnmet()
    rules = candidate.validation
    if rules is None or rules.is_empty():
        return model.RulesUnruled()
    return model.RulesMet() if _meets(content, candidate.urn, rules) else model.RulesUnmet()


def _formal(urn: MediaUrn):
    return urn.inner().formal


@dataclass(frozen=True)
class TwoKinds:
    """Two standing candidates no file is both, for which detection refuses a
    file: both unproven, or both proven by its bytes."""

    first: MediaUrn
    second: MediaUrn
    #: Whether the file's bytes prove both; otherwise nothing proves either.
    proven: bool


def surviving_candidates(
    content: Content,
    candidates: Sequence[FileMediaCandidate],
    verdict: AdapterVerdict,
) -> Union[List[MediaUrn], TwoKinds]:
    """The candidates that stand (the module's rule, decided by the model's
    ``stands``), in the candidates' order, or the two standing candidates no
    file is both (the model's ``refusal``). An invalid validation pattern is a
    ValueError naming its definition."""
    modelled = [
        model.Candidate(_formal(c.urn), _rules_verdict(content, c)) for c in candidates
    ]
    owners = [_formal(u) for u in verdict.owners]
    claims = [_formal(u) for u in verdict.claimed]
    refused = model.refusal(modelled, owners, claims)
    if refused is not None:
        i, j = refused
        return TwoKinds(
            first=candidates[i].urn,
            second=candidates[j].urn,
            proven=model.proven(owners, claims, modelled[i]),
        )
    return [
        c.urn
        for c, m in zip(candidates, modelled)
        if model.stands(modelled, owners, claims, m)
    ]


def settle(
    survivors: Sequence[MediaUrn],
    value_adapters: ValueAdapterRegistry,
    content: Content,
) -> List[str]:
    """Refine what stands through the value adapters and keep only the most
    specific member of each line of refinement (the model's
    ``mostSpecific``), in order. Content that is not UTF-8 holds no text, so
    no value adapter is asked of it. A refinement the registry refuses
    (ambiguous, no media URN, or outside its base) is a ValueError naming it."""
    text = content.text()
    refined: List[MediaUrn] = []
    for urn in survivors:
        if text is None:
            refined_urn = urn
        else:
            try:
                refined_urn = value_adapters.refine_media_urn(urn, text)
            except ValueAdapterError as e:
                raise _Unsound(str(e)) from e
        if not any(seen.is_equivalent(refined_urn) for seen in refined):
            refined.append(refined_urn)
    every = [_formal(u) for u in refined]
    return [u.to_string() for u in refined if model.most_specific(every, _formal(u))]


def primary_media(media: Sequence[str]) -> Optional[str]:
    """The one media a host that cannot ask uses, of what detection settled
    (:attr:`FileMedia.media`): the most specific, the first of them on a tie
    (the model's ``primary``). It is taken only of what detection settles,
    never of the kinds an extension names (:func:`extension_media`), which it
    would choose among by their order: a file known by its name alone is
    their join (:func:`extension_type`). ``None`` only for an empty list; a
    member that is no media URN is a ValueError naming it."""
    every = []
    for m in media:
        try:
            every.append(_formal(MediaUrn.from_string(m)))
        except _URN_ERRORS as e:
            raise ValueError(f"'{m}' is no media URN: {e}") from e
    position = model.primary(every)
    if position is None:
        return None
    return media[position]


def _lowercase_extension(path: Path) -> str:
    suffix = path.suffix
    return suffix[1:].lower() if suffix.startswith(".") else ""


async def _candidates_for(
    path: Path, extension: str, registry: FabricRegistry
) -> List[FileMediaCandidate]:
    """The file media types a file with this extension can be, with their
    validation rules: the fabric's answer, loaded when first asked."""
    if not extension:
        raise NoExtensionError(path)
    try:
        defs = await registry.file_media_for_extension(extension)
    except FabricRegistryError as e:
        raise FabricUnavailableError(path, str(e)) from e
    if not defs:
        raise UnknownExtensionError(path, extension)
    candidates: List[FileMediaCandidate] = []
    for d in defs:
        try:
            urn = MediaUrn.from_string(d.urn)
        except _URN_ERRORS as e:
            raise InspectionFailedError(
                path, f"the fabric's media definition '{d.urn}' has no valid URN: {e}"
            ) from e
        if d.validation is None:
            validation = None
        elif isinstance(d.validation, dict):
            try:
                validation = MediaValidation.from_dict(d.validation)
            except (ValueError, KeyError, TypeError) as e:
                raise InspectionFailedError(
                    path, f"the fabric's media definition '{d.urn}' declares validation that cannot be read: {e}"
                ) from e
        else:
            raise InspectionFailedError(
                path,
                f"the fabric's media definition '{d.urn}' declares validation "
                f"{d.validation!r}, which is no object of rules",
            )
        candidates.append(FileMediaCandidate(urn=urn, validation=validation))
    return candidates


def _read_prefix(path: Path) -> Tuple[int, bytes]:
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            content = f.read(MAX_CONTENT_INSPECTION_BYTES)
    except FileNotFoundError as e:
        raise NotFoundError(path) from e
    except PermissionError as e:
        raise PermissionDeniedError(path) from e
    except OSError as e:
        raise IoError(path, e) from e
    return size, content


async def _consult(
    path: Path,
    candidates: Sequence[FileMediaCandidate],
    adapters: AdapterSource,
    invoker: CartridgeAdapterInvoker,
) -> AdapterVerdict:
    """Ask every cartridge whose adapter covers a candidate what the file is.
    A cartridge that has nothing to claim gives no answer, and claims
    nothing. One that fails — its answer an error, or it could not be asked
    at all — judged nothing, so the file is not inspected: once every owner
    has been asked, the failures end detection as :class:`NotInspectedError`,
    in the order the cartridges were asked, and no candidate is decided."""
    pairs = adapters.adapters_for([c.urn for c in candidates])
    verdict = AdapterVerdict()
    failures: List[InspectionFailure] = []
    asked: set[str] = set()
    for cartridge_id, adapter_urn in pairs:
        verdict.owners.append(adapter_urn)
        if cartridge_id in asked:
            continue
        asked.add(cartridge_id)
        try:
            claims = await invoker.invoke_adapter_selection(cartridge_id, path)
        except InputResolverError as e:
            reason = e.reason if isinstance(e, InspectionFailedError) else str(e)
            failures.append(InspectionFailure(cartridge=cartridge_id, reason=reason))
            continue
        if claims is None:
            continue
        for claim in claims:
            try:
                verdict.claimed.append(MediaUrn.from_string(claim))
            except _URN_ERRORS as e:
                _log.error(
                    "cartridge %s claimed a file as '%s', which is no media URN: %s",
                    cartridge_id,
                    claim,
                    e,
                )
    if failures:
        raise NotInspectedError(path, failures)
    return verdict


async def detect_file_media(
    path: Path,
    registry: FabricRegistry,
    adapters: AdapterSource,
    invoker: CartridgeAdapterInvoker,
    value_adapters: ValueAdapterRegistry,
) -> FileMedia:
    """What a file is, by its extension and its content: the one detection
    every host runs (see the module's documentation). A host with no
    cartridges passes :class:`NoAdapters` and :class:`NoInvoker`."""
    path = Path(path)
    extension = _lowercase_extension(path)
    candidates = await _candidates_for(path, extension, registry)
    size_bytes, data = _read_prefix(path)
    content = Content(data, whole=len(data) == size_bytes)
    verdict = await _consult(path, candidates, adapters, invoker)
    try:
        survivors = surviving_candidates(content, candidates, verdict)
        if isinstance(survivors, TwoKinds):
            raise TwoKindsError(
                path, survivors.first.to_string(), survivors.second.to_string(), survivors.proven
            )
        if not survivors:
            raise InspectionFailedError(
                path,
                f"its content is none of the {len(candidates)} media types the fabric "
                f"declares for .{extension}",
            )
        media = settle(survivors, value_adapters, content)
    except _Unsound as e:
        raise InspectionFailedError(path, str(e)) from e
    return FileMedia(
        path=path,
        size_bytes=size_bytes,
        extension=extension,
        candidates=[c.urn.to_string() for c in candidates],
        media=media,
    )


async def extension_media(extension: str, registry: FabricRegistry) -> List[str]:
    """What a file with this extension may be before its content is read: the
    kinds its extension names, in the candidates' order, each read complete.
    With no rules read and no cartridge asked, the model's rule keeps every
    base (``bases_stand``). A file of the extension is one of them, and their
    join is what it is by its name alone (:func:`extension_type`); none of
    them is what it is by its name."""
    return [kind.to_string() for kind in await _extension_kinds(extension, registry)]


async def extension_type(extension: str, registry: FabricRegistry) -> MediaUrn:
    """What a file is by its extension alone, for a host without its bytes:
    the join of the kinds its extension names (:func:`extension_media`), the
    least type that holds every one of them (``.txt`` is
    ``media:enc=utf8;ext=txt;text=prose|pip-requirements``). A plan begins on
    it only when every shape it may have, read complete, is a file type of
    the fabric, as the planner admits a source (:meth:`MediaUrn.ends_on` over
    :meth:`FabricRegistry.file_type_bookends`); an extension whose join has a
    shape that is no file type names no source, and is refused naming its
    kinds (:class:`NamesNoSourceError`): ``.ts``, TypeScript or a transport
    stream, joins to a type one of whose shapes is UTF-8 text with
    ``ext=ts``. A host with the file in hand detects it
    (:func:`detect_file_media`) instead."""
    extension = extension.lower()
    kinds = await _extension_kinds(extension, registry)
    join = MediaUrn.least_upper_bound(kinds)
    try:
        bookends = await registry.file_type_bookends()
    except FabricRegistryError as e:
        raise FabricUnavailableError(Path(f"*.{extension}"), str(e)) from e
    if join.ends_on(bookends) is None:
        raise NamesNoSourceError(extension, kinds, join)
    return join


async def _extension_kinds(extension: str, registry: FabricRegistry) -> List[MediaUrn]:
    """The kinds an extension names that stand before its content is read
    (:func:`extension_media`)."""
    path = Path(f"*.{extension}")
    candidates = await _candidates_for(path, extension.lower(), registry)
    modelled = [model.Candidate(_formal(c.urn), model.RulesUnruled()) for c in candidates]
    return [c.urn for c, m in zip(candidates, modelled) if model.stands(modelled, [], [], m)]
