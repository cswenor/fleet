# Review Bot image cleanup

[Review Bot deploy](review-bot.md#review-bot-deployment-and-observed-status)
cleans up images only for `ghcr.io/cswenor/fleet-review-bot`. Dry-run reports
`image_cleanup.candidates` from the configured Docker context without pulling,
tagging, or removing images. The list is a preview; apply checks again after
Compose readiness (90-second wait) and a healthy `review-bot status`.

Fleet keeps the configured image, every image used by a running or stopped
container, and every image with a tag containing `rollback` (case insensitive).
Before replacing a single previously deployed bot image, apply keeps it under a
project-specific `rollback-…` tag. Same-image redeploys leave that tag unchanged,
including retries after Compose replaced the containers but status did not pass.

Candidates must have a tag or digest in the exact bot repository and no
references in another repository. Images without repository evidence are left
alone. Apply reports `image_cleanup.removed` and `unconfirmed` separately.
Docker refusals are not forced or reported as deletions. Unavailable inventory,
unverified rollback retention, or unhealthy status skips cleanup. Serialize
deploys and image retagging on the target context.
