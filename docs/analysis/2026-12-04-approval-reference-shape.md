# Approval external_reference URI-shape validation — mumei-agent#1615

## Trust boundary wording (unchanged in meaning, narrowed in shape)

`provenance.human_approval.external_reference` previously required only a
non-empty string, so `"yes"` satisfied the shape of an "externally
referenceable" approval. Now the reference must be URI-shaped:

- `http:`/`https:` require `//` plus a non-empty network location;
- custom schemes require conservative lowercase scheme characters, a colon,
  and a non-empty path (e.g. `review:gh/99`);
- blank strings, missing colons, whitespace-bearing references, empty
  network locations and malformed schemes fail closed.

This is **reference-shape validation only**: the offline validator never
proves that GitHub or any human actually produced the referenced event, and
never performs network retrieval or LLM interpretation. Approval absence
remains valid non-approval; `rejected` remains non-approval; hidden
approval-shaped keys at any depth remain fail-closed.
