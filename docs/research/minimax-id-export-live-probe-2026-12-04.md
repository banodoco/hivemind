# MiniMax H3 public-feed export probe — 2026-12-04

Read-only anonymous requests against the deployed `message_filters` view selected `message_id::text,created_at`, filtered each channel ID, and ordered by the numeric message ID with `limit=1`. All six requests returned HTTP 200. Only metadata was retrieved. Times are end-to-end from concurrent requests, not database timings.

| Channel | Channel ID | Oldest visible row (UTC) | Newest visible row (UTC) | First ascending / descending duration |
| --- | --- | --- | --- | --- |
| minimax_h3_chatter | 1532625331960152124 | 2026-07-31 05:46:45.783 | 2026-12-04 13:49:59.185 | 2.78 s / 0.20 s |
| minimax_h3_resources | 1533923760984555875 | 2026-08-03 21:05:52.912 | 2026-12-04 13:06:12.075 | 2.83 s / 0.15 s |
| minimax_h3_gens | 1533677158067736777 | 2026-08-03 03:27:42.646 | 2026-12-04 12:30:37.355 | 2.78 s / 0.15 s |

These are observed bounds of visible rows, not Discord channel creation dates, a completeness guarantee, or proof that all threads are represented. Ascending first-page performance is near the documented anonymous query budget; inspect current plans and indexes before claiming the cause or promising large exports. Run again for current results. Follow-up reconciliation must handle late backfills, edits, deletions and opt-outs. A public read does not itself establish consent to copy or upload messages.

## Opt-out handling finding

A local mocked-upsert experiment using the bot's real storage method reproduced an `is_deleted=true` row being sent with `is_deleted=false` when an archive-shaped payload omitted the flag. Archive code re-submits existing messages; the live logger also sends false. This establishes a code-path defect under the fake database's ordinary merge semantics, not an observed production incident or proof of deployed trigger behavior. The bot's removal command soft-deletes existing rows; the separate `members.allow_content_sharing` preference has different semantics. A safe durable repair requires inspection of the deployed schema and policies, atomic preservation or separate tombstones, an explicit author/guild scope and restoration contract, and tests for concurrent ingestion, removals and reads. Do not equate public visibility with a verified sharing preference or run backfills on the assumption the removal flag is durable.

## Exporter review and verification

Astra independently reviewed the exporter and returned **ACCEPT** for the local public-read client. Review found and the implementation corrected unsafe checkpoint recovery, a hidden-hardlink crash window, and thread permalink construction. Ascending first pages timed out for chatter and gens; descending pages were tested instead. Representative descending pages succeeded on all three channels. At the resources tail, the actual exporter returned an empty page, and an injected sorted-query failure followed by a live unordered existence probe correctly distinguished no remaining rows from one remaining row. These samples do not prove full history, sharing eligibility, or downstream deletion. Thirteen focused tests pass. A full unittest discovery was interrupted after unrelated pre-existing failures and an unrelated long-running HNSW rehearsal; it is not a passing full-suite result.
