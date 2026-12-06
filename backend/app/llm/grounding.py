"""Deterministic evidence-reference, numeric, trust and content validation.

Every claim — whether returned by Ollama or emitted by the template provider —
is checked against the same catalog built strictly from ``DraftRequest``:

1. Evidence keys must resolve to supplied ``ProvenanceRef`` entries (opaque
   ``EV-xx`` handles, so a model never has to reproduce a UUID).
2. Every numeric token in a claim must appear in the cited evidence values,
   deltas, window width, or cited measurement/report date components.
3. Self-reported observations must be explicitly labelled ``(self-reported)``
   (or ``(includes self-reported values)`` when mixed with doctor-verified rows)
   and may never be called doctor-verified.
4. Reviewed prohibited-wording and patient-addressing patterns reject clinical
   interpretation, directional judgement, or instructions.

ACADEMIC / SYNTHETIC DATA ONLY — NOT FOR CLINICAL USE.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from app.agents.state import (
    ClaimCitation,
    ProvenanceKind,
    ProvenanceRef,
    TrustLevel,
    ViolationCode,
)
from app.llm.contracts import DraftRequest

_VOCABULARY_PATH = Path(__file__).with_name("prohibited_terms.json")
_NUMBER_TOKEN = re.compile(r"(?<![A-Za-z0-9_])[+-]?\d+(?:\.\d+)?(?![A-Za-z0-9_])")


def _load_patterns() -> tuple[tuple[re.Pattern[str], ...], tuple[re.Pattern[str], ...]]:
    raw = json.loads(_VOCABULARY_PATH.read_text(encoding="utf-8"))
    patient = tuple(re.compile(p, re.IGNORECASE) for p in raw["patient_addressing"])
    prohibited = tuple(re.compile(p, re.IGNORECASE) for p in raw["prohibited_content"])
    return patient, prohibited


_PATIENT_PATTERNS, _PROHIBITED_PATTERNS = _load_patterns()


def normalize_number(token: str) -> str | None:
    """Context-free canonical decimal string (mirrors ``state._decimal_text``).

    Never uses ``Decimal.normalize()`` or ``format(value, 'f')``: both consult
    the ambient ``decimal`` context and could round or raise under a hostile
    caller-modified context.
    """
    try:
        value = Decimal(token)
    except (InvalidOperation, ValueError):
        return None
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        return None
    raw = "".join(str(digit) for digit in digits)
    if exponent >= 0:
        int_part, frac_part = raw + "0" * exponent, ""
    else:
        cut = len(raw) + exponent
        if cut > 0:
            int_part, frac_part = raw[:cut], raw[cut:]
        else:
            int_part, frac_part = "0", "0" * (-cut) + raw
    int_part = int_part.lstrip("0") or "0"
    frac_part = frac_part.rstrip("0")
    rendered = int_part if not frac_part else f"{int_part}.{frac_part}"
    return f"-{rendered}" if sign and rendered != "0" else rendered


def _date_numbers(iso: str) -> set[str]:
    date_part = iso[:10]
    pieces = date_part.split("-")
    if len(pieces) != 3 or not all(piece.isdigit() for piece in pieces):
        return set()
    return {normalized for piece in pieces if (normalized := normalize_number(piece)) is not None}


def _text_numbers(text: str | None) -> set[str]:
    if not text:
        return set()
    found: set[str] = set()
    for match in _NUMBER_TOKEN.finditer(text):
        normalized = normalize_number(match.group(0))
        if normalized is not None:
            found.add(normalized)
    return found


@dataclass(frozen=True, slots=True)
class EvidenceEntry:
    """One opaque prompt handle bound to a real typed provenance reference."""

    key: str
    ref: ProvenanceRef
    description: str
    numbers: frozenset[str]
    trust_levels: frozenset[TrustLevel]
    self_reported: bool


@dataclass(slots=True)
class EvidenceCatalog:
    """Closed mapping of ``EV-xx`` handles to supplied evidence only."""

    entries: dict[str, EvidenceEntry] = field(default_factory=dict)
    fact_keys: dict[str, list[str]] = field(default_factory=dict)
    observation_keys: dict[str, str] = field(default_factory=dict)
    comparison_keys: dict[str, str] = field(default_factory=dict)

    @classmethod
    def build(cls, request: DraftRequest) -> EvidenceCatalog:
        catalog = cls()
        observations = {row.observation_id: row for row in request.observations}

        def add(
            *,
            ref: ProvenanceRef,
            description: str,
            numbers: set[str],
            trust_levels: set[TrustLevel],
        ) -> EvidenceEntry:
            key = f"EV-{len(catalog.entries) + 1:02d}"
            entry = EvidenceEntry(
                key=key,
                ref=ref,
                description=description,
                numbers=frozenset(numbers),
                trust_levels=frozenset(trust_levels),
                self_reported=TrustLevel.SELF_REPORTED_VALIDATED in trust_levels,
            )
            catalog.entries[key] = entry
            return entry

        for fact in request.verified_facts:
            refs = fact.evidence or [
                ProvenanceRef(kind=ProvenanceKind.DOCUMENT_SPAN, document_id=fact.document_id)
            ]
            numbers = _text_numbers(fact.normalized_value) | _text_numbers(fact.unit)
            if fact.field_name == "report_date" and fact.normalized_value:
                numbers |= _date_numbers(fact.normalized_value)
            for ref in refs[:2]:
                entry = add(
                    ref=ref,
                    description=(
                        f"verified document fact fact_id={fact.fact_id} field={fact.field_name} "
                        f"value={fact.normalized_value!r} unit={fact.unit!r} "
                        f"document={fact.document_id}"
                    ),
                    numbers=set(numbers),
                    trust_levels={TrustLevel.DOCTOR_VERIFIED},
                )
                catalog.fact_keys.setdefault(fact.fact_id, []).append(entry.key)

        for row in request.observations:
            trusts = {row.trust_level}
            ref = ProvenanceRef(kind=ProvenanceKind.OBSERVATION, observation_id=row.observation_id)
            entry = add(
                ref=ref,
                description=(
                    f"observation role={row.role.value} measure={row.measure_type.value} "
                    f"value={row.value} unit={row.unit.value} measured_at={row.measured_at} "
                    f"trust={row.trust_level.value} source={row.source.value}"
                ),
                numbers={normalize_number(str(row.value)) or str(row.value)}
                | _date_numbers(row.measured_at),
                trust_levels=trusts,
            )
            catalog.observation_keys[row.observation_id] = entry.key

        for comp in request.comparisons:
            current = observations[comp.current_observation_id]
            baseline = (
                observations[comp.baseline_observation_id]
                if comp.baseline_observation_id is not None
                else None
            )
            trusts = {current.trust_level}
            if baseline is not None:
                trusts.add(baseline.trust_level)
            numbers = _date_numbers(current.measured_at) | {
                normalize_number(str(current.value)) or str(current.value),
                "365",
            }
            if baseline is not None:
                numbers |= _date_numbers(baseline.measured_at)
                numbers.add(normalize_number(str(baseline.value)) or str(baseline.value))
            if comp.delta is not None:
                # Sign-preserving only: a negative delta may never be restated
                # without its '-' sign, and '+12' normalizes to '12'.
                delta_signed = normalize_number(str(comp.delta))
                if delta_signed is not None:
                    numbers.add(delta_signed)
            refs: list[ProvenanceRef] = [
                ProvenanceRef(
                    kind=ProvenanceKind.OBSERVATION,
                    observation_id=comp.current_observation_id,
                )
            ]
            if comp.baseline_observation_id is not None:
                refs.append(
                    ProvenanceRef(
                        kind=ProvenanceKind.OBSERVATION,
                        observation_id=comp.baseline_observation_id,
                    )
                )
            entry = add(
                ref=refs[0],
                description=(
                    f"comparison current_observation_id={comp.current_observation_id} "
                    f"measure={comp.measure_type.value} unit={comp.unit.value} "
                    f"current={current.value} at {current.measured_at} "
                    f"baseline={(str(baseline.value) + ' at ' + baseline.measured_at) if baseline else 'none'} "
                    f"comparable={comp.comparable} delta={comp.delta} "
                    f"incomparable_reason={comp.incomparable_reason} "
                    f"trust_basis={comp.trust_basis.value} window_days=365 "
                    f"evidence_observation_ids={[r.observation_id for r in refs]}"
                ),
                numbers=numbers,
                trust_levels=trusts,
            )
            catalog.comparison_keys[comp.current_observation_id] = entry.key
        return catalog

    def refs_for_keys(self, keys: list[str], request: DraftRequest) -> list[ProvenanceRef]:
        """Resolve cited keys, expanding comparison handles to their bound rows."""
        refs: list[ProvenanceRef] = []
        comparisons_by_current = {comp.current_observation_id: comp for comp in request.comparisons}
        seen: set[str] = set()
        for key in keys:
            entry = self.entries.get(key)
            if entry is None:
                continue
            candidates = [entry.ref]
            if (
                key in self.comparison_keys.values()
                and entry.ref.kind is ProvenanceKind.OBSERVATION
                and entry.ref.observation_id
            ):
                comp = comparisons_by_current.get(entry.ref.observation_id)
                if comp is not None and comp.baseline_observation_id is not None:
                    candidates.append(
                        ProvenanceRef(
                            kind=ProvenanceKind.OBSERVATION,
                            observation_id=comp.baseline_observation_id,
                        )
                    )
            for ref in candidates:
                serialized = ref.model_dump_json()
                if serialized not in seen:
                    seen.add(serialized)
                    refs.append(ref)
        return refs[:6]


@dataclass(frozen=True, slots=True)
class ClaimValidationResult:
    accepted: list[ClaimCitation]
    dropped_count: int
    violation_codes: tuple[ViolationCode, ...]


def content_violations(text: str) -> set[ViolationCode]:
    """Return content/addressing violations for a single prose string."""
    codes: set[ViolationCode] = set()
    if any(pattern.search(text) for pattern in _PATIENT_PATTERNS):
        codes.add(ViolationCode.PATIENT_ADDRESSING)
    if any(pattern.search(text) for pattern in _PROHIBITED_PATTERNS):
        codes.add(ViolationCode.PROHIBITED_CONTENT)
    return codes


def validate_model_claims(
    raw_claims: object,
    *,
    request: DraftRequest,
    catalog: EvidenceCatalog,
) -> ClaimValidationResult:
    """Validate raw ``[{text, evidence_keys}]`` items against the closed catalog."""
    violations: set[ViolationCode] = set()
    accepted: list[ClaimCitation] = []
    dropped = 0
    if not isinstance(raw_claims, list):
        return ClaimValidationResult([], 0, (ViolationCode.SCHEMA_INVALID,))

    for item in raw_claims[: request.max_claims + 10]:
        if len(accepted) >= request.max_claims:
            break
        if not isinstance(item, dict):
            dropped += 1
            violations.add(ViolationCode.SCHEMA_INVALID)
            continue
        text = item.get("text")
        keys = item.get("evidence_keys")
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text) > 400
            or not isinstance(keys, list)
            or not 1 <= len(keys) <= 6
            or any(not isinstance(key, str) for key in keys)
        ):
            dropped += 1
            violations.add(ViolationCode.SCHEMA_INVALID)
            continue
        cleaned = " ".join(text.split())
        unknown = [key for key in keys if key not in catalog.entries]
        if unknown or len(set(keys)) != len(keys):
            dropped += 1
            violations.add(ViolationCode.UNSUPPORTED_EVIDENCE)
            continue
        cited = [catalog.entries[key] for key in keys]
        allowed_numbers: set[str] = set()
        trusts: set[TrustLevel] = set()
        for entry in cited:
            allowed_numbers |= set(entry.numbers)
            trusts |= set(entry.trust_levels)

        claim_numbers = _text_numbers(cleaned)
        if not claim_numbers <= allowed_numbers:
            dropped += 1
            violations.add(ViolationCode.UNGROUNDED_NUMBER)
            continue

        content_codes = content_violations(cleaned)
        if content_codes:
            dropped += 1
            violations |= content_codes
            continue

        lowered = cleaned.lower()
        if TrustLevel.SELF_REPORTED_VALIDATED in trusts:
            has_label = (
                "(self-reported)" in lowered
                if trusts == {TrustLevel.SELF_REPORTED_VALIDATED}
                else ("includes self-reported" in lowered or "(self-reported)" in lowered)
            )
            if not has_label or "doctor-verified" in lowered or "doctor verified" in lowered:
                dropped += 1
                violations.add(ViolationCode.PROHIBITED_CONTENT)
                continue
        elif "self-reported" in lowered:
            dropped += 1
            violations.add(ViolationCode.PROHIBITED_CONTENT)
            continue

        refs = catalog.refs_for_keys(keys, request)
        if not refs:
            dropped += 1
            violations.add(ViolationCode.UNSUPPORTED_EVIDENCE)
            continue
        accepted.append(ClaimCitation(text=cleaned, evidence=refs))

    return ClaimValidationResult(
        accepted=accepted,
        dropped_count=dropped,
        violation_codes=tuple(sorted(violations, key=lambda code: code.value)),
    )


__all__ = [
    "ClaimValidationResult",
    "EvidenceCatalog",
    "EvidenceEntry",
    "content_violations",
    "normalize_number",
    "validate_model_claims",
]
