# {{PROJECT}} review policy

Apply Fleet's [shared review policy](../.omp/skills/fleet/references/review-policy.md) and the [portable manual publication procedure](../.omp/skills/fleet/references/review-and-publication.md).

## Threat model

- **Trust boundaries:** {{TRUST_BOUNDARIES}}
- **Trusted infrastructure:** {{TRUSTED_INFRASTRUCTURE}}
- **Out-of-scope compromises:** {{OUT_OF_SCOPE_COMPROMISES}}

## Merge criteria

The target is `main`. In ordinary triage, only introduced P0/P1 findings under the declared threat model block; record smaller issues as Pad follow-ups.

Independent review applies the pinned target and shared review policies, not the ordinary triage threshold. A qualifying INTRODUCED finding warrants `WITHHOLD` regardless of severity. `WITHHOLD` blocks publication until Main resolves it through the review process; neither a severity label nor a Pad follow-up clears the gate.

Changes to the product's non-negotiables in the [design brief](../docs/design-brief.md) require owner approval and a `Gate:` line in the PR recording it. Other review-policy edits are Main decisions. Existing product non-negotiables still bind until the owner approves a change to them.

Keep review and CI independent: fresh unadvised read-only Sol medium review, then verify the required CI for the exact final head. Default accepted verdict is `PASS`; this is manual publication, not authority to arm auto-merge. Main gives exact-head GO after both gates and the live target/head recheck. The builder squash-merges without bypass. No Review Bot is assumed.

## Required CI

{{CI_CHECKS}}
