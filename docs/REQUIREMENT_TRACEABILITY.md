# Requirement traceability artifact

`mumei-agent.requirement-traceability/v1` is the evidence artifact for
Verified Specification Engineering's Discovery → Validation → Refinement
loop: for every atomic requirement it records where that requirement
stands — which contract clause it landed in, or that it is still
unformalized, or that a human or policy rejected it.

This is evidence, not a coverage dashboard: consumers distinguish the
status per requirement and can audit the linked clauses, evidence paths
and approval state behind each one.

## Statuses

| status | meaning |
|---|---|
| `formalized` | the requirement corresponds to at least one linked requires/ensures/effect/invariant clause |
| `unformalized` | the requirement is recognized but not formalized — the default for anything without links |
| `rejected` | a human or policy decided not to adopt it; a rationale is mandatory |
| `assumed` | treated as a premise but not verified |
| `needs_review` | an LLM/agent interpretation needs human confirmation |

## Fail-closed rules

- every input requirement appears exactly once; nothing is silently dropped
- a requirement without linked clauses is `unformalized`, never omitted
- `formalized` requires every linked clause to exist in the supplied
  spec — a dangling link is an input error, because the artifact must
  never encode a claim the evidence does not support
- `rejected` requires a rationale; `approved`/`rejected` approval states
  require an actor
- consumers re-validate with `validate_artifact` instead of trusting
  producer self-report

## Artifact shape

```json
{
  "schema": "mumei-agent.requirement-traceability/v1",
  "revision": {"number": 1, "created_at": "...", "generator": "..."},
  "spec_evidence_path": "forge_tasks/payment.json",
  "requirements": [
    {
      "requirement_id": "REQ-001",
      "source": "requirements/payment.md#transfer-rules",
      "extracted_text": "The transfer amount must be positive.",
      "status": "formalized",
      "linked_clauses": [
        {"atom": "transfer", "clause_type": "requires", "clause_text": "amount > 0 && amount <= balance"}
      ],
      "evidence_paths": ["evidence/payment-verify.json"],
      "approval": {"state": "approved", "actor": "alice@example.com"}
    }
  ],
  "coverage": {"total": 1, "by_status": {"formalized": 1, "unformalized": 0, "rejected": 0, "assumed": 0, "needs_review": 0}, "formalized_ratio": 1.0}
}
```

Revision metadata (`number`, optional `parent_revision`, mandatory
`change_reason` past the first revision) represents specification change
history; the full refinement workflow is a follow-up.

## Scope of this slice

The emitter consumes atomic requirements and a forge task spec as given
inputs and validates/links them deterministically. Requirement mining,
LLM-assisted clause linking, the approval workflow and CLI/audit/migration
wiring are deliberately follow-ups.

## Extraction wiring

`extract-spec` emits the artifact as an additive opt-in output:

```bash
python -m agent extract-spec --text "..." --output spec.json \
  --requirements-file requirements.json --traceability-output traceability.json
```

`--requirements-file` is a JSON list of atomic requirement inputs
(`requirement_id`, `source`, `extracted_text`, optional `status`,
`linked_clauses`, `evidence_paths`, `approval_state`, `approval_actor`,
`rationale`). The two options must be given together, and the combination
with `--check-contradiction-only` is rejected. A dangling clause link —
one that does not exist verbatim in the extracted spec — fails the run
with exit 1 rather than emitting an unsupported claim. The canonical spec
output payload, exit codes and all other keys are unchanged when the
options are absent.

## Curation provenance block (#1548)

An optional artifact-level `provenance` block records how the requirement
rows were curated. The vocabulary is pinned:

- `agent_authored_fixture` — rows authored or assembled by automation; honest
  fixture/producer-declared data, no human review implied
- `human_reviewed` — rows reviewed by a human reviewer; **requires** a
  non-empty `review_reference` naming the concrete recorded review event
  (for example a pull-request review URL)
- `reviewer-curated` — legacy human-implying kind; same `review_reference`
  requirement

Human-implying kinds without a recorded review reference are structural
validation failures: the absence of a review event is never human review.
An unknown kind is never upgraded or ignored — validation fails closed.
The block is optional for backward compatibility; artifacts without it are
neither trusted nor distrusted, simply unlabeled.

Everything in the provenance block — like the per-requirement approval
actor — is producer-declared metadata only, never independent approval,
adequacy, or correctness evidence. Approval actors are self-reported unless
externally bound evidence of the review event exists.
