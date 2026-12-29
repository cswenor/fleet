# Update a running bot

The idle checks reduce the chance of interrupting an approval, but cannot rule it out. The bot can start an approval for an older review after the checks, and shutdown does not wait for it. Always check for interruptions after restart.

1. After rollout approval, pull the pinned image, verify its OCI revision and run `review-bot deploy --dry-run` to catch blockers before downtime.
2. Before stopping, wait for `/health` counts `queued`, `running` and `publishing` all to reach zero and at least 120 seconds to pass since the last review finished, if any. Those counts miss approvals: check SQLite `approvals` for rows with `github_review_id` unset and an `outcome` other than `approved`, `merged_direct` or anything starting with `failed:`. Wait until none remain. Abort the update if any check errors.
3. Stop the containers for a consistent copy of `bot.sqlite*` to a private backup folder on the host. If copying fails, restart the old containers instead.
4. Deploy. Wait for `/health` to show `ok`, the expected revision and effective mode, and a `lastReconcileAt` after startup. Repeat the unsettled approval check from step 2. Once clear, find `failed:approval_interrupted` rows and ask the project to post `/rereview` on those PRs; the bot won't repeat a begun approval.
5. Finish those checks and notify the project before moving to the next one. After reboot, `unless-stopped` containers return only if not manually stopped. A review that lost its runner twice needs `/rereview`.
