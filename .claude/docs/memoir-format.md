# Memoir format: what a processed day looks like

The contract for the memoir parser. The parser prompt, the roster, the mishearings table and the
slang glossary live in gitignored `prompts/` (personal names); the pipeline that runs it lives in
gitignored `.horizon/` (`memoir-v2` runs it, `memoir-pilot` holds the prompts and the experiments
that chose them). This doc holds the shape and the reasons only.

## Pipeline (chosen 2026-10-11 after four judged pilot rounds)

Three model passes write the day and a fourth step checks it, all through `claude -p` on the owner's subscription (no API key):

1. **Names pass (Haiku):** finds misheard names, places, products and slang against the roster,
   mishearings table and glossary. Code applies the fixes to the transcript; the model never
   rewrites it.
2. **Writer (Sonnet):** the parser prompt + layout C + the accuracy and voice rules.
3. **Check (Sonnet):** re-reads the draft against the transcripts and fixes wrong people, flipped
   meaning, added details, dropped hedges, sanitised wording and slang.

4. **Second hearing (Opus, 2026-12-22):** the first three passes can only be as right as the one
   transcript they read. The audio is transcribed twice more on the GPU (a plain pass, and a pass on
   ~24 s pieces, which fails differently), three readers compare the hearings with the draft (one plain, one
   that must rule on a code-made list of every disagreement, one with all hearings), and a checker
   tries to disprove their fixes. Code applies only fixes whose text matches the draft exactly once. A fix may
   delete a line it settles, but never only delete.
   Any failure (no GPU, usage limit) installs the draft as it was. Doubts become low-severity questions.
   What the owner already typed about that day in the app (`questions.json`) goes to every reader as final:
   without it, 4 fixes in the 2026-12 backlog undid an answer of his. An answer that says who or what something
   *is* must also become a mishearings row or a People description, or the next day gets it wrong again.

Measured for step 4: on 8 random recent days the entries held about 5.5 errors a day, 1 of them major,
that no check against the single transcript could see. On 19 days with an answer key the recipe caught
90-96% of major errors at about 0.3 wrong fixes a day; one Sonnet read of the single transcript caught
40%. Don't swap the readers or checker for Sonnet or Haiku, or drop the piece-wise hearing, without
rerunning that benchmark (`.horizon/memoir-relisten`).

The writing passes, measured on 12 days, blind-judged against the raw transcripts: about 0.75 wrong facts a day, down from
6.75 for the earlier single-pass entries.

**Rules stay general; one-off fixes go in data.** A misheard name is a mishearings row, a person
is a roster line, a slang term is a glossary row. Never a name or a specific day in the prompts.
The roster is regenerated from that data before every run (a row added to the TSV does nothing
until then).

**A point of reference beats a date.** A weekly routine, holiday, game or release the author
places a moment against ("it resets tonight") outranks a spoken date, a misheard clock time and
the day folder. A clock time that contradicts it is corrected; a whole recording that belongs to
another day raises a blocking question. The parser never moves the recording. The checker must
date the words *before* looking at the folder's date: the other order explained the clue away in
testing (2026-12-22).

## One day = one note

`Life Wiki/Memoirs/<YYYY-MM-DD> - <Title>.md`, built from every transcript in
`Recordings/<date>/`. Recordings retell the same events; the parser merges them (later tellings
win), never concatenates. Re-parsing an existing day keeps its filename and `Title`, because
People, Leos, play and food notes link to it by filename.

### Frontmatter (key order fixed)

| Key | Rule |
|---|---|
| `Title` | 3-9 plain words naming what happened. No purple prose. |
| `Date` | Equals the filename date. |
| `Tags` | Closed set of 15 emoji. Anything else fails verify. |
| `Feeling` | Exactly one of 6 emoji. The calendar view only renders these. |
| `people` | Links to People/Leos notes **that exist**. Public figures never. |
| `media` | Only what the author watched/played/read/listened to, linked to the exact existing title. Shelf board games link to their Board Games note. |
| `restaurants` | Only places eaten at that have a Food note. Chains never. |
| `source`, `recordings` | `journal`, and the recordings folder path. |

### Body (layout C, empty sections omitted)

1. A one-line `>` gist: what kind of day it was.
2. `## The Day in Brief`: 3-6 bullets, `**Headline.** one sentence`, most important first, about
   the day's events (routine sleep times aren't news).
3. `## Breakdown`: the day as a story, grouped `### Morning` / `### Afternoon` / `### Evening` /
   `### Night` (only the parts the day had); each scene is a paragraph that opens with a bold
   title. First person, past tense, written as the author that same night, in the author's own
   register (slang and blunt opinions kept, not sanitised). A last `### Odds and ends` for details
   with no place in the day.
4. `## Feelings & Reflections`, `## World Events & News`, `## Threads` (still open / closed
   today), `## Keepers`.
5. A collapsed `> [!note]- Transcript notes` callout: every correction, guess and dropped garble.

## The sidecar (one JSON per day)

Where uncertainty goes instead of into the journal: `questions` (severity high/low),
`media` / `restaurants` / `people` proposals, `plays`, `meals` (tied to Spice recipes),
`leo_visits`, `dropped`, `unlinked`. **High-severity questions hold the day** and go to the app
([questions.md](questions.md)); answers come back as ground truth on the next run. `plays` become
play-log notes (create-only); `media` / `restaurants` go to the app's Lists tab ([lists.md](lists.md))
for approval; nothing else reaches the vault without the owner.

## Deterministic steps around the models

Code, so a model can't break them: catalog in (existing Reading List / Food / board-game titles),
link guard out (a link to a missing note is unlinked and logged), verify (keys, closed
vocabularies, title shape, required sections; a failing draft never touches the vault), install (which also adds the day to the `mentions:` list of every page its `people:` / `media:` link: `links.write_mentions`, only adds)
(backup of the replaced note, owner-edited frontmatter carried over, play notes).
