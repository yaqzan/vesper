# API

The app and its API share one address: `http://127.0.0.1:8000` on the PC, and `https://vesper.<tailnet>.ts.net` on your
Tailscale network. There is no key or login.

| method | path | what it does |
|---|---|---|
| `GET` | `/health` | `status`, the number of `entries`, and whether the journal folder (`vault`) is there |
| `POST` | `/api/transcribe` | upload a recording as the form field `audio`, with an optional `local_date` (`YYYY-MM-DD`). It answers at once, with `transcript: null` |
| `GET` | `/api/queue` | how many recordings are waiting for text |
| `GET` | `/api/transcripts` | every entry, newest first, or one day with `?date=YYYY-MM-DD` |
| `PATCH` | `/api/transcripts/{id}` | replace the text: `{"transcript": "..."}` |
| `DELETE` | `/api/transcripts/{id}` | delete the entry's text and audio. There is no undo |
| `GET` | `/api/calendar` | the days with entries, and how many each has |
| `POST` | `/api/reindex` | read the folder again, after files were changed outside Vesper |

An entry looks like this. `transcript` is `null` until the text is ready:

```json
{
  "id": "b01b007db5440e7d",
  "date": "2026-01-05",
  "created_at": "2026-01-05T23:58:00+00:00",
  "transcript": "This is a test recording for my journal.",
  "word_count": 8,
  "duration_seconds": 2.9
}
```

An address that sends more than 300 requests in a minute, or 20 recordings, gets a 429. The limits are in
`backend/.env`.

## Questions and Lists

These two tabs show what another program writes into the journal folder. Mine isn't in this repo. To write one, start
with the file formats in [questions.md](../.claude/docs/questions.md) and [lists.md](../.claude/docs/lists.md).

| method | path | what it does |
|---|---|---|
| `GET` | `/api/questions` | the days with open questions |
| `GET` | `/api/questions/{date}/{qid}/context` | the passage a question is about |
| `POST`, `DELETE` | `/api/questions/{date}/{qid}/answer` | answer it, or take the answer back |
| `POST` | `/api/questions/{date}/{qid}/voice` | answer with a recording |
| `GET` | `/api/additions` | the days with suggested list items |
| `POST`, `DELETE` | `/api/additions/{date}/{id}` | add, skip or link an item, or take that back |
