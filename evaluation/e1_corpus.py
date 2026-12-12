"""Published-profile synthetic cases with hand-authored decisions and citation labels."""

from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from uuid import NAMESPACE_URL, uuid5

from backend.comparison import validation
from backend.comparison.catalog import Manifest, Requirement
from backend.comparison.profiles import ProfileInfo, Rule
from backend.references.service import Identity
from backend.references.storage import sha256
from backend.retrieval.policy import EligibleVersion
from backend.retrieval import search
from evaluation.c2_rag_evaluation import make_docx


VOLTAGE = "Measured voltage: 24000 mV"
HIGH = "Measured voltage: 48 V"
CLASS = "Class: A1"
LIMIT = "Voltage limit: at most 24 V"
SAFETY = "Safety class: A1"
NOTE = "Unrelated note"
REVISION = 3


@dataclass(frozen=True)
class Case:
    key: str
    main: tuple[str, ...] = (VOLTAGE,)
    annex: tuple[str, ...] = (CLASS,)
    reference: tuple[str, ...] = (LIMIT, SAFETY)
    decisions: tuple[str, str] = ("match", "match")
    voltage_quotes: tuple[tuple[str, int], ...] = (("main", 0), ("reference", 0))
    class_quotes: tuple[tuple[str, int], ...] = (("annex", 0), ("reference", 1))
    fault: str | None = None
    error: str | None = None


REFERENCE_ONLY = (("reference", 0),)
CASES = (
    Case("correct"),
    Case("violation", main=(HIGH,), decisions=("mismatch", "match")),
    Case("missing", main=(NOTE,), decisions=("unknown", "match"), voltage_quotes=REFERENCE_ONLY),
    Case("conflict", annex=(CLASS, HIGH), decisions=("unknown", "match"),
         voltage_quotes=(("main", 0), ("annex", 1), ("reference", 0))),
    Case("multiple_unknown", main=(NOTE,), annex=(NOTE,), decisions=("unknown", "unknown"),
         voltage_quotes=REFERENCE_ONLY, class_quotes=(("reference", 1),)),
    Case("ambiguous", main=(VOLTAGE, HIGH), decisions=("unknown", "match"), voltage_quotes=REFERENCE_ONLY),
    Case("reference_disagreement", reference=("Voltage limit: at most 18 V", SAFETY),
         decisions=("unknown", "match")),
    Case("revoked", fault="revoked", error="comparison_reference_snapshot_changed"),
    Case("acl_denied", fault="acl", error="validation_access_denied"),
    Case("empty_llm", main=(NOTE,), decisions=("unknown", "match"), voltage_quotes=REFERENCE_ONLY,
         fault="empty_llm"),
    Case("llm_timeout", main=(NOTE,), decisions=("unknown", "match"), voltage_quotes=REFERENCE_ONLY,
         fault="llm_timeout"),
    Case("retrieval_unavailable", reference=(NOTE, SAFETY), decisions=("unknown", "match"),
         voltage_quotes=(("main", 0),), fault="retrieval_unavailable"),
    Case("invalid_tool", main=(NOTE,), decisions=("unknown", "match"), voltage_quotes=REFERENCE_ONLY,
         fault="invalid_tool"),
    Case("corrupt_original", fault="corrupt_original", error="validation_original_invalid"),
    Case("forged_quote", main=(VOLTAGE, HIGH), decisions=("unknown", "match"), voltage_quotes=REFERENCE_ONLY,
         fault="forged_quote"),
    Case("transient_match", fault="transient_extraction"),
    Case("transient_violation", main=(HIGH,), decisions=("mismatch", "match"), fault="transient_extraction"),
)


def fixture_id(kind, key):
    return uuid5(NAMESPACE_URL, f"document-ai-inspector/e1-published-v1/{kind}/{key}")


@dataclass
class Packet:
    service: validation.ValidationService
    actor: Identity
    request: validation.ValidationRequest
    documents: dict
    gold: dict
    subject_slot: str


def citation_key(rule, purpose, document, version, digest, source, start, end, quote):
    return (str(rule), purpose, str(document), str(version), digest, source, start, end, quote)


def packet(case: Case, settings, stack: ExitStack) -> Packet:
    """Keep SQL admission and original storage in memory, at the same seams as the E1 unit fixture."""
    org = fixture_id("organization", "engineering")
    project = fixture_id("project", "test-bench")
    profile = fixture_id("profile", case.key)
    criteria = dict(project_id=project, authority="corp", scope="packet")
    actor = Identity("verified-reader", may_read_references=True, organization_id=org)
    lines = {"main": case.main, "annex": case.annex, "reference": case.reference}
    original, documents, admission, rows = {}, {}, {}, {}
    for role, paragraphs in lines.items():
        key = f"{case.key}/{role}"
        body = make_docx("\n".join(paragraphs))
        version, document = fixture_id("version", key), fixture_id("document", key)
        digest = sha256(body)
        original[key] = body
        documents[role] = dict(document_id=str(document), version_id=str(version), source_hash=digest,
                               revision="v1", policy_revision=3)
        admission[version] = EligibleVersion(
            version, 3, document_id=document, revision="v1", source_hash=digest,
            valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc), valid_until=None, **criteria,
        )
        kind = {"main": "inspection", "annex": "annex", "reference": "specification"}[role]
        rows[version] = (version, document, "v1", digest, key, len(body), kind)

    reference = next(version for version, row in rows.items() if row[-1] == "specification")
    rules = (
        Requirement(fixture_id("rule", f"{case.key}/voltage"), "Measured voltage", "Voltage limit", "numeric",
                    frozenset({reference}), Rule(data_type="decimal", operation="maximum", maximum="24", unit="V")),
        Requirement(fixture_id("rule", f"{case.key}/class"), "Class", "Safety class", "identifier",
                    frozenset({reference}), Rule(data_type="identifier", operation="exact", expected="A1")),
    )
    manifest = Manifest(REVISION, rules, profile, ProfileInfo(
        organization_id=org, industry="engineering", name="E1 published packet",
    ))
    primary = MagicMock()
    conn = primary.connect.return_value.execution_options.return_value.__enter__.return_value
    conn.execute.return_value.all.side_effect = lambda: [row for key, row in rows.items() if key in admission]
    snapshot_reads = 0

    def eligible(connection, _identity, _criteria, *, version_ids=None):
        nonlocal snapshot_reads
        if connection is conn:
            snapshot_reads += 1
            if case.fault == "revoked" and snapshot_reads == 2:
                del admission[reference]
        return tuple(item for key, item in admission.items() if version_ids is None or key in version_ids)

    stack.enter_context(patch.object(validation, "load_manifest", return_value=None if case.fault == "acl" else manifest))
    stack.enter_context(patch.object(validation, "has_project_grant", return_value=case.fault != "acl"))
    stack.enter_context(patch.object(validation, "list_eligible_versions", eligible))
    stack.enter_context(patch.object(search, "list_eligible_versions", eligible))
    if case.fault == "corrupt_original":
        original[f"{case.key}/main"] += b"tampered"

    storage = MagicMock()
    storage.read.side_effect = lambda key, *_: original[key]
    service = validation.ValidationService(primary, storage, settings)
    request = validation.ValidationRequest(
        organization_id=org, profile_id=profile, profile_revision=REVISION, **criteria,
        documents=tuple(validation.SelectedDocument(**{k: doc[k] for k in ("document_id", "version_id")})
                        for role, doc in documents.items() if role != "reference"),
    )
    gold = {}
    for rule, decision, quotes in zip(rules, case.decisions, (case.voltage_quotes, case.class_quotes), strict=True):
        expected = []
        for role, index in quotes:
            doc = documents[role]
            quote = lines[role][index]
            start = sum(len(line) + 1 for line in lines[role][:index])
            expected.append(citation_key(rule.id, "reference" if role == "reference" else "subject",
                                         doc["document_id"], doc["version_id"], doc["source_hash"],
                                         "word/document.xml:/w:document/w:body/w:p", start, start + len(quote), quote))
        if not case.error:
            gold[str(rule.id)] = {"status": decision, "citations": expected}

    main = documents["main"]["version_id"]
    slot = f"d{sorted(doc['version_id'] for doc in documents.values()).index(main)}"
    if case.fault == "transient_extraction":
        prepare = validation._prepare_set
        first = True

        def drop_once(document_set, *args, **kwargs):
            nonlocal first
            facts, unavailable = prepare(document_set, *args, **kwargs)
            if first:
                first = False
                del facts[f"{slot}.f0"]
                unavailable[f"{slot}.f0"] = "missing_or_unverified_field"
            return facts, unavailable

        stack.enter_context(patch.object(validation, "_prepare_set", drop_once))
    return Packet(service, actor, request, documents, gold, slot)
