# Review Bot image cleanup

[Review Bot deploy](review-bot.md#review-bot-deployment-and-observed-status)
cleans up images only for `ghcr.io/cswenor/fleet-review-bot`. Dry-run reports
`image_cleanup.candidates` from the configured Docker context without pulling,
tagging, or removing images. The list is a preview; apply checks again after
Compose readiness (90-second wait) and a healthy `review-bot status`.

Fleet keeps the configured image, every image used by a running or stopped
container, and every image with a tag containing `rollback` (case insensitive).
Apply stages the outgoing bot image under `rollback-pending-…` before Compose
changes the containers. Only a different image reaching healthy status advances
the project's `rollback-…` tag to that predecessor. Failed applies and retries
of the outgoing image retain the confirmed rollback tag.

Candidates must have a tag or digest in the exact bot repository and no
references in another repository. Images without repository evidence are left
alone. Apply reports `image_cleanup.removed` and `unconfirmed` separately.
Docker refusals are not forced or reported as deletions. Unavailable inventory,
unverified rollback retention, or unhealthy status skips cleanup. Serialize
deploys and image retagging on the target context.
