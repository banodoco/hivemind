# Export a Discord channel with lossless IDs

This reads rows already available to the public Hivemind API. A channel filter is not an access-control boundary, and public readability does not establish permission to redistribute messages or upload them to a third party. Confirm applicable sharing, opt-out, retention and deletion requirements before doing so. The exporter cannot enforce permissions or sharing preferences beyond what the public API currently enforces. Use fake data while those decisions are unresolved.

## Run the exporter

From the repository root, with Python 3.10+ and no extra packages:

```bash
python3 scripts/export_discord_channel.py \
  --channel-id 1532625331960152124 \
  --output ./minimax-h3-chatter.jsonl \
  --checkpoint ./minimax-h3-chatter.checkpoint.json \
  --page-size 20 --max-pages 1
```

The example bounds the first run to one page; repeat the same command to continue one page at a time, or omit `--max-pages` to read to the recorded high-water mark. Output is newest first. The output must not already exist for a new run. Keep the output and checkpoint together, unmodified, and restrict local access to both. The command prints status, including `done`, to stderr and writes one JSON object per line. A new complete pull requires a new output and checkpoint. The lock file adjacent to the checkpoint prevents concurrent use of the same checkpoint.

Every selected Discord ID is a decimal string or null. `reference_id` is the referenced message, `thread_id` is the thread if supplied by the source, and `url` is constructed when guild ID is known. The exporter retrieves display names in a separate `message_feed` request and joins on exact IDs. It stops if any requested row disappears between reads; retry the page. A changed name, deletion, or visibility change after hydration cannot be excluded. Blank names and optional thread or reply IDs are valid. Attachments and embeds are not exported.

Example with **fake** data:

```json
{"message_id":"111111111111111111","channel_id":"222222222222222222","guild_id":"333333333333333333","author_id":"444444444444444444","thread_id":null,"reference_id":null,"created_at":"2026-01-02T12:00:00Z","content":"Example message text.","author_name":"Example Member","url":"https://discord.com/channels/333333333333333333/222222222222222222/111111111111111111"}
```

## Exact string IDs directly from the API

PostgREST casts selected columns to text in the response while filters and sorting continue to use numeric columns. The API key below is public and grants the existing public read role, not channel-restricted access. See [PostgREST column casts](https://docs.postgrest.org/en/stable/references/api/tables_views.html#casting-columns).

```bash
curl --get 'https://ujlwuvkrxlvoswwkerdf.supabase.co/rest/v1/message_filters' \
  --header 'apikey: sb_publishable_O38oPBafrBoFrpi_rlWJvA_UJrulFsx' \
  --data-urlencode 'select=message_id::text,channel_id::text,guild_id::text,author_id::text,thread_id::text,reference_id::text,created_at,content' \
  --data-urlencode 'channel_id=eq.1532625331960152124' \
  --data-urlencode 'order=message_id.desc' \
  --data-urlencode 'limit=2'
```

A minimal JavaScript read of the same projection is:

```js
const params = new URLSearchParams({
  select: 'message_id::text,channel_id::text,guild_id::text,author_id::text,thread_id::text,reference_id::text,created_at,content',
  channel_id: 'eq.1532625331960152124',
  order: 'message_id.desc',
  limit: '2',
});
const response = await fetch(`https://ujlwuvkrxlvoswwkerdf.supabase.co/rest/v1/message_filters?${params}`, {
  headers: { apikey: 'sb_publishable_O38oPBafrBoFrpi_rlWJvA_UJrulFsx' },
});
if (!response.ok) throw new Error(`Hivemind returned HTTP ${response.status}`);
const rows = await response.json();
for (const row of rows) {
  if (typeof row.message_id !== 'string') throw new Error('Expected a string ID');
  console.log(row.message_id, row.created_at);
}
```

If JavaScript reads a response whose IDs were cast to text, ordinary `JSON.parse` preserves them. For the uncast legacy endpoints, a lossless JSON parser must read the raw response: `String(JSON.parse(raw).message_id)` is too late to prevent rounding. Leave IDs as strings when building links, joining rows, saving cursors, or handing them to Control Room.

## Coverage and updating

The exporter captures a channel's current highest visible message ID, then pages newest first using numeric comparisons with `message_id <= through` and, after each page, `message_id < after`. It saves the channel, high-water mark, last committed ID, and output byte offset. It flushes and fsyncs a page before atomically updating the checkpoint. On restart, uncheckpointed bytes are discarded so a partial page is retried rather than duplicated. Transient HTTP 429/5xx and network errors are retried up to three times. If the API continues to time out, retry later; a smaller `--page-size` may help page or author lookups, but cannot fix every query timeout. If a sorted page repeatedly fails, the exporter makes an unordered existence query over the same channel and ID bounds; only a successful empty result marks completion. If any row remains or the probe fails, the run stops with its checkpoint intact. An empty final page also marks completion. IDs and checkpoint files must not be modified manually.

This is a **bounded moving read**, not a database snapshot. It can miss older rows ingested after their position was passed and messages newer than the recorded high-water mark; changes to messages already exported, removals and opt-outs do not propagate to the JSONL or any NotebookLM copy. Run an appropriate reconciliation process and replace or remove downstream copies as required; this tool does not implement that process. The archive's oldest record, complete history, thread coverage and current opt-out policy have not been independently established by this export. API timeouts or permission changes require investigation, not treating an interrupted scan as complete.
