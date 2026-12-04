# Architecture Overview

The crate turns "This Week in Rust" Markdown into Telegram posts.

## Layout
- `src/main.rs` – CLI entrypoint.
- `src/cli.rs` – parses arguments and triggers post generation.
 - `src/shared/` – parser, generator and validator used by the library.
 - `src/generator.rs`, `src/parser.rs`, `src/validator.rs` – thin re-exports of shared modules.
 - `src/bin/verify_posts.rs` – checks posts by sending them to Telegram.
 - `last_sent.txt` – workflow artifact with the last processed issue.

## Processing
1. Markdown files start with `Title:`, `Number:` and `Date:` lines.
2. `pulldown-cmark` splits the rest into sections using `##` headings and list items.
3. Each item becomes Telegram Markdown with special characters escaped.
4. A final link to the web version is derived from the date and number.

## Posts
- Sections are bundled into messages with a conservative 4000-byte budget.
- Long bundles are split, and later messages are prefixed with `*Part X/Y*`.
- Tables stay in one message, including their caption, header, and rows. If a
  table does not fit in the remaining space, it moves to the next message.
  The size budget includes the part prefix and final newline. A table too large
  for a single message fails generation before delivery instead of being split.
- After splitting, fragments of up to 500 bytes are joined to the preceding
  message when they fit, or to the following message when that fits. Joining
  preserves content order and whole tables, includes a blank-line separator in
  the budget, and happens before final part numbering.
- The `--plain` flag strips formatting for plain text destinations.

## Telegram Delivery Flow
1. The CLI always sends posts to the developer chat first. Every part is delivered sequentially, the response payload is parsed to confirm `ok == true`, and the next post is sent only after the acknowledgement arrives.
2. The sender sleeps for `TELEGRAM_DELAY_MS` (currently one second) between posts to avoid spamming Telegram.
3. Developer deliveries are not pinned; once the final acknowledgement is observed the CLI records the exact acknowledgement count and only proceeds when it matches the number of posts prepared for delivery.
4. Production credentials are fetched only after the developer delivery succeeds with a full set of acknowledgements. The exact same posts are then sent to the production chat with the same acknowledgement-and-delay semantics. If any send fails or the acknowledgements do not cover every post, the pipeline aborts before touching the production chat.
5. When a delivery job fails, a dedicated `failure-alert` job in `common-delivery.yml` sends a one-shot plain-text message to the developer chat naming the failed workflow, the delivery scope, and a link to the failed run. The alert uses only the developer bot credentials, so it still fires when production delivery never started.

## Release Binary Contract

Delivery jobs never compile the bot locally. The `setup-release-binary` action
installs the binary published by the `Release Binary` workflow and executes it
only when all three checks pass:

- manifest `protocol` is numeric `2`;
- manifest `source_sha` equals the checked-out commit SHA byte for byte;
- SHA-256 of the downloaded binary equals manifest `sha256`.

The `latest` release assets are mutable and can briefly disagree while a new
release is being published. The installer validates the manifest before it
downloads a binary, retries inconsistent assets until a deadline, and fails
closed without leaving a binary in the workspace. It never falls back to an
older release. Because the gate uses the exact checked-out SHA, the release
workflow publishes on every push to `main` (including documentation-only
commits), and manual dispatch accepts an optional `expected_sha` that must
match the dispatched commit when supplied. Merges performed by the Dependabot
Automerge workflow use `GITHUB_TOKEN`, whose events do not trigger push
workflows, so that workflow waits for its auto-merge to land and dispatches
`Release Binary` with the merge commit as `expected_sha`. A checkout whose
commit was never published on `main` cannot find a matching release and is
therefore rejected.

Immutable per-commit assets would remove the transient inconsistency, but every
consumer would have to know the exact release to fetch and storage would grow
with every commit. The strict SHA gate plus bounded retry already prevents a
wrong binary from executing, so the mutable `latest` strategy is kept.

## Delivery State Contract

Production checks run twice daily, at 10:00 and 14:00 Moscow time (07:00 and
11:00 UTC). The afternoon run is a fallback check, not a second publication:
when the same issue was already delivered, preflight skips both delivery jobs
and carries the production marker forward. Deduplication is per issue, so a
missed morning delivery can still complete during the afternoon run.

The production workflow is stateful. Its idempotency depends on the following
files and GitHub Actions artifacts being present and passed from one successful
production run to the next:

- `last_sent.txt` contains exactly one path: the TWIR source file successfully
  delivered to the production chat.
- `last-sent-prod` is the production artifact containing `last_sent.txt`.
  Every successful `TWIR Prod summary` run must publish it. A delivery run
  creates it only after the production delivery succeeds; a no-op run copies
  forward the marker it downloaded from the preceding successful run.
- `last-sent-dev-prod` is the developer-stage artifact for a production run.
  It may be used by the developer stage, but it is not the source of truth for
  production deduplication.

The next production run downloads `last-sent-prod` before choosing whether to
send. It must compare the latest TWIR path with the downloaded marker and skip
both deliveries when they match. Do not remove, rename, or make the production
marker conditional on a delivery without updating this contract and its
regression test. In particular, a no-op run without `last-sent-prod` breaks the
state chain and can cause the next run to resend an already delivered issue.
The production preflight first checks out this repository to load the shared
marker restore helper. Its GitHub API paths explicitly name `GITHUB_REPOSITORY`;
the upstream TWIR checkout remains in the separate `twir` directory.

Marker recovery reads the latest 100 production workflow runs without
server-side status or branch filters, then selects up to ten successful runs
locally, after validating their provenance. Those filters have returned stale
run indexes. A producer must be a completed successful `prod.yml` run with the
same repository and head-repository ID. Scheduled runs must use the default
branch. Same-repository `workflow_dispatch` runs may use recovery branches:
dispatching them already requires write access, and their markers must carry
forward to scheduled runs on `main`. PR, push and other event types are not
marker sources. The current run is excluded, including previous attempts.

The artifact must identify that exact run, branch, source SHA and repository.
The helper downloads its ZIP into a temporary directory outside the checkout,
checks its digest when available, and reads it without extracting any paths.
Only a single ordinary root-level `last_sent.txt` file is allowed (512 bytes
maximum, within a 64 KiB archive). Its content must be one UTF-8 TWIR source
path. Additional files, links, unexpected paths and invalid markers are
rejected; only validated marker text is atomically written to the workspace.
Legacy `last-sent` names and the existing per-scope fallback order remain
supported. The first usable marker is restored; rejected or missing artifacts
fall back to older trusted runs. If none is available, delivery proceeds with
the durable checkpoint and Telegram pin guard still enabled. Failed deliveries
do not publish a new marker.

## Telegram Pin Guard

The marker chain above is necessary but not sufficient: GitHub Actions run
listings (both `gh run list` and the REST runs endpoint filtered by status)
intermittently serve stale results, so a run may inherit an outdated or missing
marker and treat an already delivered issue as new. The pin guard is the
last line of defence for the production chat.

Before the production send the CLI calls `getChat` on the production channel
and parses the issue number from the currently pinned message. Every
production delivery pins the first post of the issue, so the pinned message
identifies the last delivered issue. When the pinned number is greater than
or equal to the number of the issue about to be delivered, the CLI aborts
with `PIN GUARD ENGAGED` before touching the production chat. Reaching that
failure means the marker chain failed; the run is intentionally left red to
signal the fallback. The guard fails closed: when the channel pins a known
issue but the input carries no readable issue number, the delivery is
treated as unproven and blocked as well. Only an unknown channel state (no
pin, or a pin with no issue number) lets an unverifiable input through.

## Key crates
- `pulldown-cmark` for Markdown parsing.
- `reqwest` for Telegram interactions.
- Shared MarkdownV2 text escaping keeps reserved characters literal in generated posts.
