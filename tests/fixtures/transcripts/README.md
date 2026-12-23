Synthetic transcripts shaped after CP0's observations (docs/checkpoint0-findings.md); no real content.

- `11111111-…jsonl` (clean-end shape, CP0 S3c): untimestamped head and tail lines, timestamps out of
  file order (.959Z before .956Z; the greatest, 14:28:41.686Z, is not the last), one record without `sessionId`.
- `aaaaaaaa-…jsonl` (fork shape, CP0 S6b): the first records keep the parent's earlier timestamps
  (08:41:40.292Z) under the fork's own `sessionId`; the greatest timestamp is 08:49:31.948Z.
