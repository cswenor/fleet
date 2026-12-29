# Review Bot image cleanup

[Review Bot deploy](review-bot.md#review-bot-deployment-and-observed-status)
cleans up images only for `ghcr.io/cswenor/fleet-review-bot`. Dry-run reports
`image_cleanup.candidates` from the configured Docker context without pulling,
tagging, or removing images. The list is a preview; apply checks again after
Compose readiness (90-second wait) and a healthy `review-bot status`.

Fleet keeps the configured image, any image used by a running or stopped
container, and every tagged image, including `*rollback*` tags. It records
the image ID from the running Compose containers before applying and keeps
that outgoing image for this apply. No tags or retention state are written.
If the outgoing image is unknown (including no running containers or a mixed
deployment), apply skips cleanup. If status cannot complete the advisory hold-label
lookup, it reports `advisory_gap` with a short reason and apply skips cleanup with
that reason; `healthy` remains based on the blocking runtime checks.

Candidates must have a digest in the exact bot repository, no tag, and no
references in another repository. Images without repository evidence are
left alone. Apply reports `image_cleanup.removed` and `unconfirmed` separately.
Docker refusals are not forced or reported as deletions. Unavailable inventory
or unhealthy status skips cleanup. Serialize deploys and image retagging on
the target context.

For rollback, redeploy the verified immutable image digest from the intended
release's `release.json`. Apply pulls it anonymously even if a later deployment
has pruned the local copy. Local image retention is not a state backup or
permission to downgrade the database.
