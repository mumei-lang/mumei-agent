The two minimized Claim Books preserve the `dual_checker_release` objects
verbatim from Core's [published #2125 measurement](https://github.com/mumei-lang/mumei/blob/fc3dfbdc290cb61d5761cd640b7530f393e113f7/docs/evidence/2026-12-26-dual-checker-release-profile/measurement.json):

- Accepted: `positive_anchors.modules[0].runs[0].dual_checker_release`.
- Rejected: `representative.modules[0].runs[0].dual_checker_release`.

The runner stored the release section, not the full Claim Book. The enclosing
`schema` is from [Core's Claim Book serializer](https://github.com/mumei-lang/mumei/blob/c9b4549983a920408721c8a9b85fa151504b4aba/mumei-core/src/claimbook.rs).
When adopting a new Core report shape, repin these fixtures from the producer,
not from the agent's expected output.
