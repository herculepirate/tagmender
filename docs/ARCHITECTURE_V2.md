# Architecture v2: one identity core, accurate and fast tags

Status: proposal, 2026-12-06. Supersedes the direction parts of PLAN_SETS_AND_SPEED.md (its
measurements and findings stay valid). Covers Discogs Enrichment (the Picard plugin), TagMender
(its standalone extension: files, jobs, watcher, its own window) and CoverUp.

## 1. The goal, as measurable targets
- **Coverage:** 99.99 % of albums tagged without you (1a); none waits.
- **Accuracy, per confidence tier** (written into the tags): pressing proven / album proven / closest.
  Right album >= 99.5 %; 0 wrong moves; 0 wrong joins; the "closest" tier is tracked as debt to revisit.
- **Speed:** first tags (album-wide, from the identified release) in < 5 s; the pressing proven
  from scans afterwards; Picard's window never paused > 50 ms by the plugin.
- **Alignment:** the plugin and TagMender give the **same release and pressing** for the same
  files - checked by one shared test set, every release.

## 1a. The bar: 99.99 % without you
At most 1 album in 10,000 may need the owner. Measured, not assumed: the generated benchmark runs
at 10,000+ cases (offline, about 2 hours), every past intervention is replayed as a regression
case, and the real library sample is held out. A class of failure found in any of them is fixed
as a class (evidence or decision), never per album. The rare remaining case is still tagged (the
closest release) and listed afterwards - never a stop.

## 1b. Decision policy (2026-12-06, the owner's requirement; overrides every "held" design)
**Every record is tagged without intervention.** The core always returns a release to write:
1. **The actual pressing** when the copy proves it: barcode, catalogue number, matrix, disc ID,
   scans; written with every field of that pressing.
2. **Else the original release** of the album in the copy's format (earliest official), with
   the album's data pooled from all its releases.
3. **Either way, every credit** of the release and its recordings: producer, mixer, engineers,
   performers with instruments, composer, lyricist, arranger, conductor, orchestra, labels,
   ISRCs, work data - from MusicBrainz relationships and Discogs credits, merged.
4. **Superseded by 4a (owner, 2026-12-06, late).** *Was:* "the pressing is inferred, not only
   proven" (owner, 2026-12-06, superseding "pressing fields only when proven"): every clue is scored across all releases of the album -
   - the copy's codes (scanned or tagged barcode, catalogue number, matrix, disc ID): decisive;
   - format from the audio itself: CD rip (44.1 kHz/16 bit, sector-aligned lengths, rip log/cue),
     vinyl rip (run-in/out, drift, side gaps), cassette, SACD/DSD, hi-res download, lossy download;
   - each pressing's own track lengths (different masterings differ by seconds), track count and
     bonus tracks, disc count;
   - folder and file names (year, label, catalogue number, country, "Japan", "MFSL", "Remaster",
     "Deluxe", edition words) and existing tags (label, date, country, catalogue number);
   - companions (scans' text, rip log's drive/date, notes, cue sheet titles);
   - the owner's preferred countries and formats as a weak prior.
   The best-scoring pressing is written with all its fields, at the tier "pressing proven" when a
   code decides it, "pressing inferred" otherwise; the runner-up and the deciding clues go to the
   album's notes tag. Only when nothing separates the pressings at all does the original release
   in the copy's format stand in (album-wide tags and credits pooled, original date).
4a. **Which release is written, three tiers (owner, 2026-12-06, late; supersedes item 4):**
   - **Barcode** (and the codes that prove a pressing as strongly: disc ID, matrix, a shop's UPC -
     PRF-1): the exact release, written with every field of that pressing.
   - **Else catalogue number:** the release the catalogue number points to - a good indicator,
     not proof of the barcode's exact pressing - written with its fields, marked as found by
     catalogue number.
   - **Else** the album title, album artist and year find the album's **original release**; as
     much data and as many tags of it as can be gathered are written, and the TagMender notes tag
     says why: not enough evidence to point to a pressing or a catalogue number, this is the best
     that could be gathered.
   Lengths, audio format, folder words and the like help find the album and rank candidates, but
   no longer select a pressing on their own (PRS-1's written inference is withdrawn).
4b. **On a clash, the closest wins** and the tagging moves forward; the evidence and the
   runner-up are written to the album's TagMender notes tag, so a later run can revisit it.
5. **Holds exist only for filing**: an album whose set is not proven whole is tagged where it
   is (never moved apart), not held. Nothing waits for a click to be tagged.
6. A site being busy is no verdict: the album is tagged from what is known and looked up again
   by itself later.

## 1c. Every past intervention, and the design's answer
164 owner interventions (~200 albums, Nov 4 - Dec 6; ~15 % of 1,351 applied albums, a lower
bound) plus the measured outcomes: 22.4 % of applied albums not proven exact; 52 % of the plugin's
verdicts "review"/"nomatch"; **56 % of MusicBrainz requests answered busy (503/429)**. Inventory (kept outside the repository: it names the owner's albums):
~/.local/share/tagmender/benchmark/interventions.md, classified by root cause. Each class and its answer:

| Class (owner reports) | Design answer |
|---|---|
| Box / multi-disc split, disc mapping (28) | content hypotheses over the index (3.2), any order, partial/slice; one safety invariant (3.5); watcher never moves (3.6) |
| Held / Unresolved despite evidence (10) | decision policy 1b: no holds for tags; thresholds only gate *moves* |
| Pressing tie / unproven (11) | deterministic closest-pressing scorer (copy's codes > country/format preference > earliest); always writes; runner-up in notes |
| Discogs vs MB disagreement, wrong Picard release (12) | one core decides for both products; the plugin writes the core's release, not Picard's first match |
| Artist credit / album artist (12, recurring) | one shared rule in the core; parity test; each past case a fixture |
| Media type (10) | media evidence (TOC sectors, sample rate/bit depth, source tags, scans) scored in the core, shared |
| OCR / scans not read (8) | scans found by content (images in the tree), OCR once at arrival, shared cache |
| Speed / stalls (12) + MB busy (systemic) | **local-first data**: MusicBrainz in full from its dump (titles, credits, relationships - not only lengths), Discogs from its dump; the web only for pictures and what changed since the dump; two queues in the plugin |
| Missing credits (6) | shared credits map, track relationships always (credits_map) |
| Edition / version naming (6), folder parsing (4), duplicates (4), compilations (2), classical (1) | evidence and naming in the core, shared; each past case a fixture |
| Not in any database (6) | tagged from what is known (files, folder, web), marked as such; never a stop |
| File operations (8) | journaled moves + undo (exists); one-home check; watcher never moves |
| UI confusion (17), config (4) | fewer states (no holds -> no "held", "busy", "review" rows for tags); one profile setting per decision |

**Fixes did not hold across versions** (box sets reported 11 times; one album-artist bug 4 times)
and **the plugin lacked TagMender's rules**: so every past intervention becomes a replayed
regression fixture (folder skeleton + cached answers), run in both products on every release.

## 1d. Advisor review (Claude Fable 5.2, 2026-12-06) and what changed
Verdict: 99.99 % *without intervention* is reachable; 99.99 % *correct* is not by policy alone -
"always write" must not become "silently guess". Realistic ceilings: right album 98-99.5 %,
exact pressing 60-85 % (copies with no barcode, log or scans can't be proven by any design).
Adopted:
1. **Confidence tier in every album's tags** (pressing proven / album proven / closest) and
   **verification by signals not used to choose** (MusicBrainz<->Discogs link agreement, existing
   tags, AcoustID as verifier). The closest pressing is written (the owner's rule); when the
   verifiers contradict it, only the fields every competing candidate agrees on are written.
2. **Idempotence test:** re-running on its own output gives the same release - the cheapest guard
   against "fixes not holding".
3. **Intervention replay harness first** (all 164 past cases as fixtures), and a harder generated
   benchmark: length jitter / rip offsets / vinyl drift, lossy files, hidden and missing tracks,
   wrong tags, releases removed from the index (not in any database), Discogs-only releases;
   30,000 clean cases to show 1 in 10,000.
4. **No big-bang core rewrite:** a strangler - an `Evidence -> Decision` interface around today's
   code; the plugin calls the same decide and its own ~40 pick/tie-break functions in
   discogs_decide.py are retired. Margins fitted from the benchmark; every rule ID tied to a fixture.
5. **Local-first data first among the builds:** titles, credits and relationships local
   (MusicBrainz JSON dump or joined tables), read in the helper process, never on Picard's thread;
   index presence recorded in each decision and checked by the alignment test.
6. **Safe filing class now:** a dropped top-level folder may be moved as one unit (it cannot split
   a set); only per-disc regrouping waits for the benchmark.
7. **Policy tables:** album artist, edition naming and media rules in one declarative table with
   fixtures, shared by both products (the recurring taste classes).
8. **How the work is run:** today's work lands in reviewable commits on a branch (one integrator;
   agents in their own worktrees; merges only through the replay and benchmark gate; at most one
   release a day); edited existing tests are diffed by a reviewer; nothing sets
   TAGMENDER_WATCH_MAY_MOVE outside tests.
Deferred: full core extraction, CoverUp, AcoustID as a selector, per-disc watcher moves.
Pressing (owner, 2026-12-06): inferred from every clue and written with its fields at the
"pressing inferred" tier (1b item 4); the verifiers of item 1 still veto a contradicted guess.
*Superseded the same day by 1b item 4a: barcode, else catalogue number, else the original release.*

## 1e. Requirements trace (2026-12-06)
All 120 owner requirements, extracted from every session with quotes and dates, are kept privately
(~/.local/share/tagmender/benchmark/requirements.md). Each is mapped to this design. Status by group:

| Group | Covered by | Status | Gaps closed by |
|---|---|---|---|
| A. Goals (no intervention, 99.99 %, any music, class fixes, self-improving) | 1a-1d, 3.8, 3.8b, 3.9 | measured: right album 86-88 % on perturbed generated music, 0 wrong moves/joins | IDX verification, local credits/titles, vinyl, replay of past interventions |
| B. Identification and pressing (scans first, barcode is the release, proof rules, unproven -> original pooled, closest on clash, media rules, LEN-4, web last) | 1b, 3.1-3.3, 3.7c | built in today's rules; content identity added | confidence tier in tags; web evidence parsers; OCR precompute |
| C. Data and credits (every credit, genres+styles, media, dates, vinyl brackets, edition suffixes, compilations, album artist rules, classical) | 3.2 (policy tables), CRD-5 | credits built and shared; naming rules exist in TagMender | one shared policy table (album artist, edition, media) for both products |
| D. Box sets (one folder, Disc NN, whole folder view, learn from databases, partial sets completed over time, SACD layers) | 3.2, 3.5, 3.6b | built: SET-0/SET-1/IDX-1, partial boxes, 0 wrong moves | slices of bigger releases; Discogs-only boxes (Discogs dump) |
| E. Databases (Discogs preferred = Discogs first, MB fills; never standalone recordings; outage: retry and move on) | 3.3b, 3.4 | preferred modes built; outage holds still exist | busy -> tag from what is known, look again later, no hold (no-holds sweep) |
| F. Filing (profile target, holds only for moves, move all files, never split, undo, owner's naming scripts, originals untouched) | 3.5, 3.6 | built | - |
| G. Watcher (timer, recursive, completes what it can, retries) | 3.6 | moves every album it tagged; Unresolved marked in place; a drop waits until settled (WAT-2, owner 2026-12-06) | measured wrong-move rate on the benchmark |
| H. Speed and stability (responsive Picard, no hidden long work, measured concurrency) | 3.7, 3.7b | cache/OCR gate built; stage timings planned | local data, two queues, live measurement |
| I. UI/UX | 3.6, fewer states | existing app features kept | fewer row states once holds are gone |
| J. Alignment (same decisions in both, parity on every fix) | 3 (core), alignment gate | credits shared | one decide for both (strangler), alignment test on the replay set |
| K. Process (independent review, measured, versions/tags, Fable advisor, ownership) | 1d item 8 | followed | - |
| L. Privacy and safety | (constraints) | followed | - |

Open conflicts resolved: the pressing is written by barcode, else catalogue number, else the original release with a notes reason (1b item 4a, superseding item 4); the vinyl bracket in the Album
tag (the later rule) wins over "comment only"; the plugin keeps no tag-from-names option while
TagMender keeps its own; concurrency only after live measurement.

## 2. What was wrong with the old shape (and with today's first fixes)
1. Decisions come out of the **order of ~380 rules** (if/elif chains). A new failure got a new
   rule; rules interact in ways nobody can reason about (14 % of new code redone in 4 weeks).
2. **Names decide before content.** Sets were joined by folder names, capped at 8-40 discs because
   each disc cost web requests. Today's SET-1 still runs only where the folder's name looks like
   a set, and SET-0 (never split) only protects such folders.
3. **Alignment is partial.** The plugin vendors TagMender's leaf modules (match_core, readers,
   OCR) but decides with its own discogs_decide.py; set logic lives only in TagMender's engine.
   CoverUp shares nothing.
4. **Speed:** one queue does OCR before each album's look-up; nothing is shown meanwhile.
5. **The watcher moves files unattended** on the strength of a rule tier.

## 3. Target architecture

```
            +--------------------------- tm_core (pure, vendored as is) ---------------------------+
 files ---> | Evidence  ->  Hypotheses  ->  Scores  ->  Decision  ->  Trace                        |
            |  discs, lengths,   separate / one     content first:      release, pressing,       |
            |  disc IDs, tags,   release / slice /  disc IDs > finger-  disc map, confidence,     |
            |  codes, scans      several releases   prints > lengths >  margin, held reason       |
            |                                       codes > names(prior)                         |
            |        ^ Release index (MB dump + Discogs dump, local)   ^ Net (cache, pacing, busy) |
            +-------------------------------------------------------------------------------------+
               |                         |                                  |
   Discogs Enrichment (Picard)     TagMender (standalone)               CoverUp (Picard)
   tags in Picard; identity        files, plans, jobs, undo, watcher;  pictures for the
   queue + pressing queue          same core, same decisions           core's release
```

**tm_core** is a new pure package: no file system walking, no Qt, no profile, no threads. Input: an
`Evidence` object (what was read from a folder tree); output: a `Decision`. TagMender is its home;
both plugins vendor it whole (a small package, not an AST closure of a 12k-line engine). Each shell
only gathers evidence and acts on the decision.

### 3.1 Evidence (read once, cached, shared)
Per folder tree: discs in natural order (an album's own Disc N folders included), per disc the
track count, lengths, disc ID / TOC (rip log, cue), per file tags (IDs, barcode, catno), the scans'
codes (OCR, done once and cached for all three products - ideally precomputed when files arrive),
and optionally AcoustID fingerprints.

### 3.2 Hypotheses and scoring (replaces the set-rule chain)
For a folder of folders the core scores, from content: **separate albums** (each its own release),
**one release** (all discs), **a slice** of one (discs 6-10 of 11), **several releases**. Signals
in order of strength: disc IDs, AcoustID recording->release intersection (vinyl, web, cue-only),
track lengths (any folder order: an assignment, not a chain), barcode / catalogue number from
files or scans; folder names are only a weak prior. **It acts only when the best hypothesis wins
by a set margin**; otherwise it writes the closest (1b), at the "closest" tier, never a hold. The pressing is a second
step inside the chosen release group, as today's rules do (they stay, as the pressing scorer).

### 3.3 Release index
Local sqlite from the MusicBrainz dump (built) and the Discogs dump (next: releases with quantity
>= 2 or "Box Set", discs parsed from positions; needed for Discogs-only releases such as the
Prestige volumes). Refreshed when you ask. Read-only for all three products.

### 3.3b Local-first data (answer to "MusicBrainz busy" on 56 % of requests)
The index grows from "lengths and disc IDs" to **everything tagging needs from MusicBrainz**: release,
medium, track titles, artist credits, recordings, works, relationships (credits), labels, ISRCs,
release groups - all in the CC0 core dump already downloaded. Discogs' monthly dump adds its
releases, credits, identifiers and masters. Then identification *and* tagging read local data;
the web is asked only for cover art, for releases newer than the dump, and when the user wants a
live refresh. Size estimate: tens of GB on the 434 GB free; refreshed from each new dump.

### 3.4 Net
One HTTP layer: persistent cache (the plugin's new disk cache, generalised), each site's own pace,
"busy" is never a verdict (OUT-3).

### 3.5 Safety: one invariant, not a branch
After any plan, before anything is executed, one check over the whole plan, independent of names:
**an album is never moved out of a folder tree when the index (or the decision) says a release
holds it together with a sibling**, and never when its release has more discs than the folder
brings and the siblings hold music. No rule can bypass it.

### 3.6 Watcher: autonomy earned
**Owner decision (2026-12-06, late; supersedes the WAT-1 default below and §6 item 1):** files
placed in the watched folder trigger the look-up automatically; the engine decides their tags, and
**the watcher moves them into the library unless detection failed to acquire tags for that
folder** (Unresolved / no release found) - those stay in place. The plan-wide safety invariant
(3.5: a set is never split) still applies to every move. Implemented as WAT-2
(docs/MATCHING_RULES.md): Partial and below-score albums are filed by the watcher; a busy
database's closest and sets not proven whole stay in place; a top-level drop waits until all of
it has settled.

**Superseded default (WAT-1, 2026-12-06):** with a *move* profile, one-unit moves are on: a dropped
top-level folder (a direct child of the watched folder), or the watched folder's own loose tracks,
is moved into the library as one unit when its plan files every music file of it into one album
folder (one album, or one joined set) and leaves no music of it behind - and only once the whole
drop is settled (every file under it unchanged for settle_minutes, no download in progress: a disc
settled beside another still being copied is not filed alone). **Everything else is tagged in
place**: a plan that would split the drop, leave a file behind, regroup per disc or move an
Unresolved album aside; copy profiles are unchanged (originals never touched); a library inside the
watched folder is left alone. **TAGMENDER_WATCH_MAY_MOVE=1 is the full override**: the watcher runs
the profile exactly as it says (every move it plans).
Per-disc regrouping and moves beyond one unit wait until the benchmark shows 0 wrong moves on
>= 200 confirmed held-out cases; then they are allowed with two independent content signals, a cap
on moves per hour, and a stop at the first held album in a tree.

### 3.7 Speed in the plugin (no new threads in Picard)
Two queues: **identity** (index + MB link + cached fetch: milliseconds-seconds, every loaded album
at once) and **pressing** (OCR of scans, low priority, in the OCR helper process outside Picard's
interpreter). First tags appear marked unproven, the pressing replaces them when proven.

### 3.6b Partial box sets, completed over time (owner, 2026-12-06)
Discs 2 and 4 of a 5-disc box are tagged as discs 2/5 and 4/5 of that box (album = the box) and
filed as one album into the box's own folder (Disc 02, Disc 04). Each disc found later - alone or
with others, dropped anywhere - is identified as its disc of the same box and filed into that
same folder, beside the others: no second folder, no "~xxxx" copy. Proof: every present disc is
that release's by content (lengths aligned, disc ID, codes) and is not an album of its own; the
number of discs missing does not matter. Measured by a two-phase benchmark case: file a subset,
then drop the rest one by one and together, and check one folder, consistent tags, nothing held.

### 3.7b Speed, end to end (owner, 2026-12-06: tags are slow to arrive beyond the database waits)
Targets, measured on every release (benchmark timing + a live run in TagMender and in Picard):
album identified < 1 s from local data; first tags < 5 s; final tags (pressing proven) < 30 s;
no stage hidden. Every album's log line names where its time went (scan, tags, index, web,
OCR, decide, write); the slowest stage is the next speed fix. Known costs to remove: repeated
tag and header reads (read once per album, memoised), live database requests (local-first
data), OCR on the critical path (after first tags, cached, precomputed), serial waits that
could overlap within one album (index look-up while scans are read), per-album planner work
repeated for every sibling (one pass per parent folder).

### 3.7c Web evidence (the tier after local data)
For music in neither database (class "not in any database") or where the databases disagree,
the web is evidence: TagMender's existing web look-ups (search, shops, label and artist pages,
Bandcamp, Wikipedia track lists, lyrics sites) parsed into the same Evidence form - track list,
lengths, credits, catalogue number, barcode, date - by small parsers per site kind, cached, and
scored like any other candidate (never decisive alone against the copy's own codes). Used only
after the local data, so it costs nothing for albums the index already identifies.

### 3.8 Measurement
Benchmark v2: >= 200 confirmed cases across many artists (boxes, multi-disc sets, separate-album
folders, compilations, vinyl, web), a held-out part never tuned on, offline replay of every web
answer, scored per album: release, pressing, disc numbers, key tags, **wrong joins, wrong moves**,
held. Plugin timing: time to first and final tags, longest pause of Picard's window. The same case
set runs through TagMender and through the plugin's decision path: **alignment = identical results**.

### 3.8b Generalisation: measured on music nobody has seen
The code must work for any music, not for one library. So the main score comes from a **generated
benchmark**: releases sampled at random from the whole release index (every size, format and
era), each laid out as a folder tree with randomised conventions - names by title, number, year,
CamelCase, underscores, neutral parents ("New folder"), albums with their own disc folders,
shuffled order, a disc missing, a bonus or junk folder, tags absent / partial / wrong - plus
negatives (separate albums side by side; the albums a compilation also holds). Ground truth is
known by construction; planning runs offline against the index. The user's library is a second,
held-out check, never what the rules are tuned on. A fix must raise the generated score without
lowering any other; **no rule may name a folder, an artist or an album.**

### 3.9 Learning loop
Every held, unresolved or corrected album becomes a case (folder skeleton, evidence, competing
hypotheses, your answer). A correction is a label; a policy question is asked once per class.
**No new album-specific rules**: a fix is a change to evidence or scoring, shown on the benchmark.

## 4. What happens to today's work
| Work | Fate |
|---|---|
| Release index (MB) | keeps; becomes tm_core's index; add Discogs dump; matching becomes an assignment (any order, partial, slice) |
| SET-1 (content sets, name-gated) | becomes the "one release / slice" hypothesis in tm_core; name gate removed once wrong joins are measured at 0 |
| SET-0 (never split, name-gated) | replaced by the plan-wide invariant (3.5), content-based via the index |
| DSC-22/23, TRK-12 | keep (evidence and priors) |
| Plugin cache + OCR gate (reviewed twice) | keep; the cache becomes the shared Net layer |
| Benchmark / scorecard | benchmark grows to v2; the scorecard adds accuracy, coverage, speed, alignment |

## 5. Order (advisor-adjusted; each step ends with the replay + benchmark gate)
1. Land today's work in reviewable commits (branch), with an independent review of edited tests.
2. Intervention replay harness (164 cases), harder generated benchmark, idempotence test - in
   both products.
3. Local-first MusicBrainz data (titles, credits, relationships) in the helper process.
4. Never-hold policy with confidence tiers, verification and intersection tags; safe one-unit
   filing for dropped folders.
5. One decide for both products (strangler); retire discogs_decide's own chain; plugin switches
   Picard's release; alignment gate.
6. Discogs dump (pressing identifiers, Discogs-only releases); policy tables.
7. Generalise content sets (name gates removed as measured); plugin identity/pressing queues.

## 6. Decisions (made; the design is mine to own)
1. ~~The watcher tags in place and never moves files until step 6's numbers allow it.~~
   Superseded by item 5.
2. Benchmark v2: I choose and label ~200 folders from the library myself, from evidence (disc IDs,
   index matches, logs, existing correct filings); labels I cannot settle from evidence are left out,
   never guessed.
3. The Discogs dump and AcoustID look-ups (within AcoustID's 3 per second) are used.
4. Alignment: when the plugin and TagMender disagree on any benchmark case, nothing ships.
5. **Watcher moves (owner, 2026-12-06, late):** the watcher looks up what is dropped, tags it with
   the engine and moves it into the library, unless detection failed to acquire tags for that
   folder. Never splitting a set (3.5) still holds. See 3.6.
6. **Release tiers (owner, 2026-12-06, late):** barcode -> exact release; else catalogue number ->
   the release it points to; else album title + album artist + year -> the original release, as
   many of its tags as can be gathered, with a notes reason. Replaces PRS-1's written inference
   (1b item 4a). Implemented as rule REL-2 (docs/MATCHING_RULES.md): pressing_infer.py removed;
   a code several pressings carry writes the pick among them, marked "catalogue", never proof;
   TAGMENDER_PRESSING = proven / catalogue / original. Interpretation (mine, 2026-12-06, confirmed by
   the owner 2026-12-07, item 7): disc ID, matrix and shop UPC count as the barcode tier; a barcode several pressings
   carry is handled as the catalogue tier (one of them written, marked catalogue).
7. **Interpretations confirmed (owner, 2026-12-07):** the owner agreed to the four choices made
   while implementing items 5 and 6: (a) disc ID, matrix and shop UPC count as the barcode tier;
   (b) a barcode several pressings carry is handled as the catalogue tier; (c) the watcher does not
   file an album tagged from a busy database's closest guess (OUT-2), as it is looked up again
   later; (d) the watcher does not file an unproven album that may be one disc of a set (WAT-2's
   set-part guard). Items 5 and 6's "open to the owner" notes are settled by this entry.
8. **Development method: think before coding (owner request, 2026-12-07; rules mine, open to
   the owner):** every code change goes plan -> explore -> failing test -> minimum change ->
   verify -> log -> adversarial review -> gate. Sized by what it can alter, not by file count:
   anything that can change an album, release, tier, hold, tag value, path or filing outcome
   (even one threshold) runs the replay + offline benchmark gate (tools/run_gen_benchmark.py)
   against a named baseline run (run file, options, case count, commit); an unnamed or stale
   baseline is inconclusive, not a pass. A regression test fails first, asserts exact values,
   carries its rule ID in its name and fails under a one-line mutation of the fix. Changing an
   existing test's expectation needs a cited rule or owner decision and an independent review,
   whatever the size. A change to anything shared with the Picard plugin names its parity test;
   the plugin repository changes only with the owner's go-ahead. A known failing test blocks a
   push; only the owner chooses `--no-verify`. Adapted from a published plan-first method;
   the dropped parts (many-agent roster, PR-bot cycle) conflict with the two-worker limit.
9. **Steps 1-7 under way (owner, 2026-12-07):** the owner asked for §5 steps 1-7 and allowed local
   commits in the plugin repository for them (never pushed). Step 1 closed with: the plugin's
   unmerged CRD-5 / cache / OCR-gate branch fast-forwarded and its TagMender copies refreshed
   (the mapping parity test passes again); independent reviews of every existing test edited on
   this branch and of OUT-2, and their material findings fixed. Choices (mine, 2026-12-07, open
   to the owner): (a) the watcher's shipped default (WAT-2) is what the suite checks; the
   profile-as-written override is set per test, never suite-wide; (b) a release-group listing
   MusicBrainz does not answer no longer ends its search: the hits found are scored, the album
   looked up again (OUT-1); (c) a closest decided while the preferred database is down claims no
   pressing (tier "original", no notes naming the pick) and a closest split into versions stays
   where it is rather than being split into folders beside (HF-4, OUT-2); (d) an unticked guessed
   box disc marked Resolved (DSC-12a) is left to step 4's confidence tier in every album's tags.
   Baseline for every later change: tools/run_gen_benchmark.py --n 1000 --seed 11 --perturb mix at
   61ec039 - right album 86.4 %, 0 held, 0 wrong joins, 14 wrong moves (one Discogs-only 5-disc
   set split on its folder names: step 7), 3 false identifications, idempotent 99.5 %; run file
   kept outside the repository (benchmark/gen/base-61ec039).
10. **Local-first MusicBrainz, slice 1 (mine, 2026-12-07, open to the owner; rule LOC-1):** MusicBrainz
   answers come from a read-only file built from the core dump (mb_data.sqlite, beside the release
   index, built with tools/build_release_index.py --with-data) before the network, for release
   look-ups, release-group listings, exact disc-ID hits, ISRC look-ups and release-group links -
   about 55 % of the requests in the 111 recorded interventions; free-text searches and the final
   tags' credits stay online until later slices. A request is answered locally only when every part
   it asks for is there; a local miss is never "MusicBrainz has none"; local answers are never
   cached as live ones. A dump older than the refresh window (network.refresh_days) is a stale
   answer: the network is asked first and the dump used only when MusicBrainz is busy or down (1b
   item 6). On by default where the file exists; it is installed on this computer only after the
   oracle comparison with the recorded real answers shows no drift the engine reads.
11. **Step 4, confidence tier and holds (mine, 2026-12-07, open to the owner; TIR-1, HLD-1):** the 1d
   tier is read from the tags already written, no new tag: pressing proven = TAGMENDER=Resolved with
   TAGMENDER_PRESSING proven (or a catalogue number naming one release); album proven = Partial with
   original; closest = Partial with inferred or a closest's reason. A guessed pick (an unticked DSC-12a
   box disc, a country-order or "pressings alike" pick) is Partial "pressing guessed", never
   Resolved, and stays so on a later run (settles 9(d)). A filing conflict - layers of one disc
   (MED-22c), a naming that files a release's folders apart (DSC-11), versions split together or not
   at all, a version's folder there already, a Windows path too long - holds the filing only: the
   album is tagged where it is with the conflict in its notes. Still blocked: an unmounted
   destination (retried), a tagger script error, a plugin failure, a lossy hold the profile asks
   for, linked tracks. Six tests that asserted the old hold were rewritten to the HLD-1 outcome
   (independent review). Safe one-unit filing (step 4's last words) was superseded by WAT-2.
   Gate at 56c5219 (same settings as the 61ec039 baseline): right album 86.4 %, 0 held, 0 wrong joins,
   14 wrong moves, 3 false identifications, idempotent 99.5 % - unchanged.
12. **Step 2, measurement (mine, 2026-12-07; RPL-1):** the replay marks a "not idempotent" result
   whose recording lacks answers as inconclusive, never pass or fail; `tools/replay_capture.py
   --recapture-missing` asks only what a replay missed, through TagMender's own paced client, never
   with local MusicBrainz answers, and never records a busy or down answer (the case keeps its gap
   and is asked again later - the first live recapture met MusicBrainz busy). Baseline replay (111
   cases): 74 pass every variant (101 as tagged); 83 recordings stale. First alignment
   (tools/align_run.py, the plugin's decision path driven offline on the same recorded answers, 167
   albums, partly incomplete recordings): MusicBrainz release agree 124, disagree 7, plugin only 9,
   neither 27; Discogs release agree 80, disagree 18, plugin only 49 (largely TagMender not writing
   a Discogs release beside a proven MusicBrainz one - e.g. the plugin's matrix proof from scans),
   TagMender only 2. These disagreements are step 5's work list.
13. **The 99 % target (owner, 2026-12-07: "make sure the code is good, tested and hits our 99 %
   tagging requirement").** Measured gap: right album 86.6 % on the generated benchmark; clean files
   98 %; the loss is perturbed files (drift, lying tags, missing/extra tracks, vinyl, lossy), 153 of
   176 failures left unidentified. Root causes in seven classes (the largest: the names agree, a
   count/length gate says no and no original-release fallback exists - 1b's own rule), fixed as
   classes on evidence, each gated on the benchmark (false identifications not above 3, wrong
   joins 0, held 0, idempotence not below 99.5 %). The analysis puts fixes 1-7 at about 97 %; the
   rest needs content data the offline benchmark lacks (recording / fingerprint search: steps 3, 6).
14. **Accuracy wave A (mine, 2026-12-07, open to the owner; QRY-11, QRY-12, TTL-2, ARU-1, TRK-13,
   TIE-9, ORN-1, IDX-1 amended):** merged at 396ab56; gate (seed 11, n=1000, mix): right album
   86.4 % -> 91.4 %, false identifications 3, held 0, wrong joins 0, wrong moves 14, idempotent
   99.6 %; full suite 7,092 tests. An independent review then found ways to write a WRONG album that
   the benchmark cannot see, because every generated case comes from the index: chance length
   matches for albums in no database (40 % of random 5-track albums get an aligned hit), a same-named
   album of another era, a title beginning with a number read as a disc, an artist named only in the
   album folder ignored, another performer of the same work. Decided: a wrong album written is worse
   than an unresolved one, so each is fixed before wave A counts as done; content identification
   stays at 6 tracks; the benchmark gains negatives (albums in no database, same titles by other
   artists, numeric titles, other performers of one work) so the gate measures false
   identifications where they happen. An album written album-wide from its original by names
   (ORN-1) or by an aligned index hit is tagged in place, never filed (WAT-2 amended).
15. **Wave A closed, new baseline (mine, 2026-12-07):** the review's wrong-album findings fixed
   (TRK-13 whole-folder discs, ARU-1 folder artist / 1 s lengths / two-artist hold, IDX-1 back to 6
   tracks with the album-wide fallback only on a count or numbering refusal and 8 compared tracks
   or agreeing names, ORN-1 comparing lengths itself and choosing groups by them - more than half
   must agree; a deliberate tightening, as a wrong album is worse than none). Gate at ee8305a
   (generator 3): right album 90.5 %, false identifications 3, held 0, wrong joins 0, wrong moves
   14, idempotent 99.6 %; full suite 7,129 tests. The benchmark now holds negatives (generator 4:
   albums in no database, same titles by other artists, numeric titles, other performances; 57 of
   1,000 cases, the others unchanged); generator 5 makes "same title, other artist" another album
   of that title, the real release left as the trap. New baseline at 22955fe (generator 4): right
   album 90.5 %, false identifications 5 (one other performance, one same title), held 0, wrong
   joins 0, wrong moves 14, idempotent 99.6 %. Wave B's list: a Discogs-only rival for ARU-1
   (thread timing), one-digit disc boxes, numeric titles' discs, other performances within the
   length tolerance, exact content hits under 7 tracks need agreeing names, sets left split.
16. **Wave B engine side and the split sets (mine, 2026-12-07, open to the owner):** an exact content
   hit under 7 tracks needs names that agree (random real 6-track albums hit an index release
   exactly about 1.3 % of the time); an aligned content hit no names agree with must be within rip
   noise once the disc's speed is taken out (1.5 % of each track plus 0.3 s) - another performance
   1.5-3 s off is refused, proportional drift and vinyl speed pass. Gate (generator 5): right album
   90.4 %, false identifications 3 (was 5), held 0, wrong joins 0, wrong moves 14, idempotent 99.6 %.
   Two tests that identified six untagged tracks in a "Stuff" folder now name the album in the
   folder (IDX-1 (d)). Joining sets left split across folders (C6) is deferred to step 7: in half
   the split cases where every folder names one release, that release is the wrong one (the real
   one hidden), and the evidence is titles alone; content from the local data (step 3) and the
   Discogs dump (step 6) is what can join them safely. Allowing a two-disc tie whose one disc is
   itself a standalone album is refused: owning the single and disc 2 would be joined wrongly.
17. **Lengths with a track missing or extra prove nothing alone (mine, 2026-12-07, open to the owner;
   supersedes the rip-noise rule of decision 16):** the wave B review measured that no length
   tolerance separates a rip of the release from another performance - a 1.5 %+0.3 s bound refused
   another performance only for short tracks (100 % at 2-3 min, 30 % at 4-5 min) while refusing the
   benchmark's own drift and vinyl rips about half the time. So a content (IDX-1) hit that is
   aligned - a track missing or a file too many - is written only when the files' or folder's names
   agree with it or the files carry its release ID; an exact content hit needs 7 tracks or agreeing
   names (decision 16). Decision 16's "proportional drift and vinyl speed pass" was wrong and is
   withdrawn. Also from the review: the rival check of an unknown-artist pick reads the album's own
   title hits (a Discogs rival found by the search counts even when its details fail); a one-disc
   tie keeps disc numbers only when they read 1 of 1 (never a box disc's set numbering).
   Implemented (f2a2498): gate 89.9 % right album (-0.6: seven cases with a track missing or extra
   and no agreeing names now unresolved, none written wrong), false identifications 3, held 0,
   wrong joins 0, idempotent 99.6 %. Four existing tests that took an unnamed aligned hit now name
   the album in their folder. Set joins (SET-1, DSC-10) still accept aligned hits; wrong joins are 0
   on the benchmark - their content evidence is step 7's.
18. **Local MusicBrainz data installed (mine, 2026-12-07; LOC-1, decision 10's condition met):** the
   data file built from the 2026-12-05 dump (13.6 GB, layout 2 with artist countries) agrees with
   MusicBrainz's recorded live answers on the fields the engine reads for about 98 % of the answers
   compared (release look-ups 684 of 692); what differs is data changed after the dump or orders
   MusicBrainz itself does not keep stable (label lists of some multi-label releases, recordings of
   one title). It is installed beside the release index on this computer; removing the file turns
   local answers off. Searches and the final tags' credits still go online (later slices).
19. **Round closed at 8434be9 (2026-12-07):** waves A and B with their reviews' fixes merged; full
   suite 7,178 tests passing; gate (seed 11, n=1000, mix, generator 5): right album 89.9 %, false
   identifications 3 (all Discogs-only sets), held 0, wrong joins 0, wrong moves 14, idempotent
   99.6 %; every negative case (albums in no database, same title other artist, other
   performances, numeric titles) right. From the 61ec039 baseline: right album 86.4 -> 89.9 % while
   the benchmark gained cases built to catch wrong albums. Remaining failures: 126, of which 85 are
   multi-disc sets (joined but unidentified 46, split 28, wrong level 11) - wave C's subject.
20. **Sets, the benchmark's ceiling and two refusals (mine, 2026-12-07, open to the owner):** the
   set analysis (86 failing set units at 8434be9) found the offline benchmark cannot reach 99 %
   as built: ~24 units have no index lengths, so the generator gives their files random lengths
   no content lookup can match, and 3 are scorer artefacts (lookalike releases of unrelated
   groups) - its ceiling is about 96-97 %. So the work splits in two: wave C fixes the reachable
   set classes (discs missing from matched sets, a set folder split by its discs' own album tags,
   one shared album tag without disc numbers, vinyl side edges where names agree, hidden pressings
   by in-order lengths with agreeing names, underscore folder names, a box folder's name searched,
   edition suffixes) and checks a file that may vanish from a plan; then the benchmark is made
   realistic with the local data's real titles and recording lengths, so it measures the code, not
   its own gaps. Refused (a wrong album is worse than none): a box joined from content alone in an
   artist folder that holds exactly its discs (owning the N original albums would be joined), and
   an aligned length match written without agreeing names even over many tracks (re-recordings
   pass on lengths) - decision 17 stands.
21. **The benchmark measures the code, not its own gaps (mine, 2026-12-07; generator 6):** with
   `--real` the generated benchmark takes real track titles, artists, dates and recording lengths
   from the local MusicBrainz data (a track the index lists no length for takes its recording's);
   a unit whose lengths can only be random is "unreachable" and reported apart (never in album %,
   a wrong album there still fails); a pressing-missing unit whose own group has nothing visible
   left is scored unknown (the three lookalike artefacts). Without `--real` the files are
   byte-identical to generator 5. At 322ac6b+ (seed 11, n=1000, mix): plain right album 92.4 %,
   false identifications 3, unreachable 105; real 91.9 %, false identifications 5 (four
   Discogs-only sets, one album in no database with lying tags that only real titles expose),
   wrong joins 0, wrong moves 0, idempotent 99.4 %, unreachable 70. From here the gate is the real
   mode (`--real`), the plain mode kept for comparison with earlier runs.
22. **Step 5 plan: one decide by strangling, not rewriting (mine, 2026-12-07, open to the owner):**
   the plugin already scores with TagMender's match_core (score_candidate, code_twins, classify);
   it disagrees mostly because its own post-classify chain is stricter than REL-2 - in 12 of the 18
   Discogs disagreements its best IS TagMender's release, refused for a catalogue number shared
   although the copy's disc ID proves it. REL-2 as TagMender implements it is canonical. Steps,
   each gated (replay, the real benchmark, the alignment run): (1) the alignment check compares
   release, tier, pressing label and proof rank, a case with recording misses is inconclusive, and a
   gate test with a known-differences list that may only shrink blocks a release on a new
   disagreement (decision 4); (2) TagMender's final verdict (match_albums' tail after the searches)
   becomes a pure decide.py, its I/O results passed in - no behaviour change, the benchmark and
   replay unchanged; (3) DGL-1: beside a proven MusicBrainz release, its Discogs release is written
   only when MusicBrainz links exactly that one among the candidates with nothing of the copy
   against it, or the copy's own code of equal rank proves it - never by similarity, never the
   master's original unlinked; (4) the plugin calls the vendored decide after gathering evidence
   (on its worker thread, never the UI thread) and its stricter chain goes; (5) the plugin's real
   evidence extensions (matrix on scans, printed marks, codeless picks) move into match_core
   under rule IDs, never dropped; (6) the plugin switches Picard's release only on disc-ID or
   barcode proof.
23. **Wave C, sets (mine, 2026-12-07, open to the owner):** a box with a few discs missing (up to a
   fifth) is confirmed by its present discs within the index's tolerance (a partial box still
   needs every length); a set folder whose disc folders are tagged as albums of their own stays
   one album when one release matches every disc exactly; one shared album tag naming the release
   names a set found whole; a disc missed only on tolerance is placed by its folder's name when its
   album's other discs matched; a record's run-in and run-out are allowed on each side's edge
   tracks where names agree (ORN-1); a Various Artists album with a distinctive title is taken
   when nine in ten lengths agree; folder names with underscores read as spaced (FLD-3), a
   multi-part folder name split where the files' tags agree (FLD-4); files numbered differently
   are never copies of each other (TRK-10b) and a copy is listed as left alone (DUP-1). Gates
   (seed 11, n=1000, mix): plain 92.4 -> 93.6 %, real 91.9 -> 93.0 %; false identifications at the
   baseline in both (the gate caught two new ones on the way - c0963, c0344 - closed first); wrong
   joins 0. Next (owner, 2026-12-07: "work on your weak points, which is basically box sets. Try a
   few soundboards as well"): a box-set focus in the benchmark and soundboard negatives.
24. **Box sets measured on their own; soundboards (owner direction, 2026-12-07; generator 7):**
   `--focus boxes` generates only boxes (large 10-50 discs, partial, discs named and tagged after
   their original albums, Discogs-only, one disc alone, two boxes side by side); the `soundboard`
   kind is a live show of a real artist (real song titles, fresh longer lengths, dated venue
   names), expected to claim no release. Results (--real, seed 11): soundboards 100 of 100 right
   (LIV-1: the album's own tags, no release); boxes 77.7 % right album - two boxes 95.5 %, original
   albums 91.8 %, large 87.4 %, partial 69.8 %, one disc alone 41.3 %, Discogs-only boxes 4 false
   identifications and 20 split - and 189 WRONG MOVES in four boxes (an original-albums box split
   into its albums and moved; a box with 11 of 139 files left out of its plan). A set is never
   split (3.5): wave D fixes those first, then box accuracy. The mix (generator 7, --real) at
   cbac778: right album 93.1 %, false identifications 5, wrong joins 0, wrong moves 0, idempotent
   99.5 %.
25. **Step 5 parts 1-2 done (mine, 2026-12-07):** the alignment gate compares the MusicBrainz and
   Discogs releases, tier, pressing label and proof rank; a row with a recording miss (or a plugin
   path not modelled) is inconclusive; tests/test_alignment_gate.py (opt-in with
   TAGMENDER_ALIGN_GATE=1: the full run takes ~30 minutes) fails on a new disagreement or a stale
   entry of tests/known_alignment_differences.json (4 entries from the pre-step-5 baseline). Today
   only 2 of 175 albums are judged (isolated): the rest have recording misses - the replay's
   recapture widens it. TagMender's final verdict is decide.py (imports only re and match_core; no
   I/O, checked by a test); match_albums gathers the I/O first and calls it. The benchmark (1000
   cases, plain and --real) and the replay (175 albums) are identical case for case. Next: DGL-1
   (a Discogs release beside a proven MusicBrainz one only by link or proof), then the plugin
   calling decide.
26. **Wave D part 1, box safety (mine, 2026-12-07, open to the owner):** a tree one release holds
   exactly is never moved apart, even when each disc is an album of its own (original-albums
   boxes); albums each their own release that one release holds together are all filed or all kept
   in place; folders the index places on different discs, two side-by-side disc folders, and a
   hybrid SACD's layers are never copies of each other; only files read_album dropped are listed as
   copies (DUP-1); a disc placed by its folder's name agrees track by track (3 % per track, the
   record's edges allowed) and needs agreeing names; "a few discs missing" is a fifth of five or
   more; a Various Artists title is distinctive by evidence (one VA release group of it found, 6+
   lengths agreeing), not a word list (3.8b). Gates (--real, seed 11): boxes (n=500) wrong moves
   189 -> 0, right album 77.7 -> 78.3 %, original-albums boxes 94.1 %, false identifications 4,
   wrong joins 0; mix (n=1000) right album 93.0 % (-0.1 against 93.1), false identifications 5,
   wrong joins 0, wrong moves 0, idempotent 99.4 % (-0.1: c0864 keeps a split on its second run -
   open). Accepted and the floor re-based on these numbers rather than loosening the review's two
   wrong-album guards (a disc placed on a medium without lengths; one of three discs missing on
   drift): the cases lost are unresolved, none written wrong.
27. **Correction to decision 26 (mine, 2026-12-07):** its "never moved apart" held for a whole plan
   (the app, the CLI, the benchmark) but NOT for the watcher, which plans one album at a time - an
   original-albums box dropped in a watched folder could still be filed apart (independent review,
   reproduced). Also from the review: a duplicate rip in "CD1"/"CD1 (copy)" read as two discs; an
   artist's own folder of originals some box also holds no longer filed; a disc placed by name
   missing the whole-disc bound; c0864's layers split by TagMender's own tags on a second run.
   All five are being fixed with the watcher path driven in the tests; decision 26 counts as done
   only after that.
28. **Wave D closed (mine, 2026-12-07, open to the owner):** the review's five findings fixed - the
   watcher plans the folders one release ties together in one plan, and an album tied to a folder
   outside its plan is tagged in place (never filed apart, from the watcher, the app or the CLI);
   a copy folder or a disc ripped twice is never a second disc; an artist's own folder of the
   originals a box also holds is filed again; a disc placed by name keeps the whole-disc bound; an
   album's own layer tags read again keep it one album (c0864). Gates (--real, seed 11): boxes
   (n=500) wrong moves 0, false identifications 4, wrong joins 0, right album 78.3 %; mix (n=1000)
   right album 93.0 %, false identifications 5, wrong joins 0, wrong moves 0, idempotent 99.5 %.
   Accepted limits: an inbox holding exactly a twofer's albums is kept in place; an album whose
   tied sibling is not due waits in place until it is.
29. **Wave D part 2, some discs of a box (mine, 2026-12-07, open to the owner; SET-2, 3.6b):** one
   disc of a box alone, or a partial box, is that box's discs when every present disc matches one
   medium of the release track for track (never aligned, never placed by a folder's name), no
   release of another group holds them, and the discs are not each an album of their own; tagged as
   disc N of M with the box as the album, below the filing score (kept in place). Random albums of
   real lengths passed the check 0 of 4,000 times. Box focus (--real, seed 11, n=500): right album
   78.3 -> 86.5 % (one disc alone 41.3 -> 73.9 %, partial 69.8 -> 80.2 %), false identifications 4,
   wrong joins 0, wrong moves 0; mix unchanged (93.0 %, 5, 0, 0, idempotent 99.5 %). Open: two box
   cases change on their second run (c0370 another pressing of the group; c0100 sibling discs of one
   box joined only on the second run) - and an independent review before it counts as done.
30. **SET-2 not done (mine, 2026-12-07):** its independent review found it can write the wrong disc
   and titles at tier exact when a lone disc sits in a sub-folder or a partial box carries the
   owner's own disc tags (the index's disc place never reached the tagging step), that sibling disc
   folders of one box joined only on a second run, and that among alike holders it ignored the
   copy's disc IDs (a pseudo-release written while the official release carries them - against 1b
   item 4a). Fixes in progress; decision 29 counts only after them.
31. **SET-2 done (mine, 2026-12-07, open to the owner; closes decision 30):** some discs of a box are
   each mapped from their own folder to the disc the index found and must be written at that place
   track for track, or nothing is written (owner's disc tags alone in one folder give nothing); a
   box's untagged sibling disc folders are numbered from the index and joined on the first run;
   among releases holding the discs alike, the one carrying the copy's disc IDs (rebuilt from
   lossless rips, looked up in the index) is proven when it is the ONLY carrier, else an Official
   release over a Pseudo-Release, else the closest as a guess (1b item 4a). Gates (--real, seed 11):
   boxes (n=500) right album 87.1 % (from 78.3 at decision 26), idempotent 97.7 %, false
   identifications 4, wrong joins 0, wrong moves 0; mix identical (93.0 %, 5, 0, 0, 99.5 %). Open:
   SET-1's second run saw one disc's files twice (deduplicated, cause not found); the disc-ID proof
   is new release-certainty logic - reviewed with DGL-1.
32. **DGL-1 and the disc-ID proof not done (mine, 2026-12-07):** DGL-1 (merged 04a312a: beside a
   proven MusicBrainz pick its Discogs release only by MusicBrainz's single link or the copy's own
   code) left the plugin-only disagreements at 47 (they are albums TagMender holds at album level
   or leaves unresolved - step 5 part 4's work). Its independent review found the rule bypassed on
   every path through _forced (a chosen release, index and set picks: the first of several linked
   Discogs releases written), a repress of another year accepted, the twin's format clues judged
   differently in two layers, a disc ID taken as proof while another pressing of the album simply
   lists no disc IDs (MusicBrainz lists only submitted ones), and a proven index pick leaving the
   files' old release ID beside the new one's tags. Being fixed; both count only after that. The
   Discogs monthly dump (2026-12-01) is downloading for step 6.
33. **Local Discogs data, slice 1 (mine, 2026-12-07, open to the owner; DGL-LOC, step 6):** built from
   the 2026-12-01 monthly dump (19,658,112 releases, 19.7 GB, 16 minutes), same rules as LOC-1:
   answered locally only when complete, never cached as live, a stale dump used only when Discogs
   is busy or down. Local: release look-ups (1,769 of 1,811 recorded agree; the rest data changed
   since), barcode-only searches (the same releases in 102 of 104). Online: catalogue-number search
   (Discogs matches its words loosely - 76 of 132 differed), masters (the dump has no tracklist),
   free text. Not yet installed, decided first: covers are asked of the network whenever a local
   answer has none (the dump has no pictures); a field only a live answer carries (date added or
   changed, estimated weight, sale flags) is never removed or changed by a local answer, so a run
   gives the same tags whichever answered; a master's versions are answered locally only when
   Discogs is busy (its order among equals is its own). Then an independent review, then install.
34. **DGL-1 and the disc-ID proof done (mine, 2026-12-07; closes decision 32):** on every path through
   _forced (a release you chose, index and set picks) a Discogs release goes beside a MusicBrainz one
   only when MusicBrainz links exactly one (shape and format checked) or the copy's own code proves
   exactly one of several - never the one of several a shape check leaves (likeness, not proof); a
   guessed pick writes no Discogs pressing; a Discogs entry of another year agrees only by VIN-11's
   'near' rule, and every carrier of the code counts for uniqueness; a format clue against both the
   MusicBrainz pick and its twin no longer refuses the twin (one rule in both layers); a disc ID
   proves a pressing only when exactly one release carries it AND no other pressing of the album
   lists no disc IDs (MusicBrainz lists only submitted ones); a proven pick over the release the
   files name replaces that release's IDs (TAG-3). Gates unchanged (mix 93.0 %, 5, 0, 0, 99.5 %;
   boxes 87.1 %, 4, 0, 0, 97.7 %). Two box tests' fixture now gives the other pressing another disc
   ID (where it listed none, the disc ID proves nothing - decision 32).
35. **Local Discogs data installed (mine, 2026-12-07; DGL-LOC, decision 33's conditions met):** the
   review's findings fixed - barcode searches ignore leading zeros as Discogs does and also index
   12-13 digit runs of matrix and other identifiers (168 of 170 answered recorded searches give
   Discogs' exact set; the 2 others miss a release with another barcode Discogs matches by prefix);
   the album says "answered locally" also when the Discogs search ran on its parallel thread; a
   change made only of live-only tags (dates added/changed, weight, sale flags, community, page
   address) on an album already carrying that Discogs release is no reason to write; the page
   address is live-only; the build strips illegal XML characters, names any release it cannot read
   (never skips), and is fsynced and marked complete. Rebuilt in 14 minutes (19,658,112 releases,
   19.7 GB, layout 2); release look-ups agree on 1,775 of 1,811 recorded (the rest data changed
   since). Installed beside the release index; removing the file turns it off.
36. **Your files' own release kept over a shared disc ID (TAG-6, BOX-5; mine, 2026-12-08, accepted by the owner 2026-12-08 in 44; was open to the
   owner):** the owner's real test (Radiohead - I Might Be Wrong, disc 6 of the 2007 box the files name,
   Discogs 2412294) wrote a standalone pressing "by disc ID ... on 5 pressings" and replaced the files'
   own ID. A disc ID (or barcode, catalogue number) several pressings carry is the catalogue tier of
   1b item 4a, proof of none; so when the files' own release ID (any tagger's) names exactly one other
   release of the album whose disc is the files - every track title for title, any listed length
   agreeing, nothing of the copy against it, not unofficial - it is kept at that same catalogue tier,
   the code's carriers in the notes. BOX-5 lets a release the files name be compared as the disc
   their disc number names when it lists no lengths. A code on one pressing alone still proves it.
   Narrowed after review (2026-12-08): the code must be unknown on the files' release, never another
   (a MusicBrainz release listing another disc ID, or another catalogue number, is not kept; a Discogs
   entry lists no disc IDs); the pick's own twin is not kept in its place; a box disc without a title
   stands by its track titles, never by the album's title. Open to the owner: TAG-6 lets another
   tagger's release ID decide between a shared code's carriers and that release (TAG-2 said it picks
   nothing); it is kept at the catalogue tier only.
37. **A bootleg listing no lengths is Album only, not unresolved (R9a; mine, 2026-12-08, open to the
   owner):** the real test's Place Pigalle (no IDs) came out unresolved, its closest candidate the right
   release at 100, while Pink Floyd - The Final Cut in the same situation was Album only: R9's album-only
   answer demanded listed lengths agreeing, and Place Pigalle's releases list none (its album sure by
   its catalogue number on the scans and 70 of 70 titles). The album-only answer now accepts what
   classify accepts for any release without lengths; the bootleg is still never exact without proof.
   Narrowed after review (2026-12-08): the guards official album_only applies to a no-lengths tie -
   artist and title exactly yours, every title in order (at least three), no other album as close.
38. **The files' own Discogs release is a checked candidate, its discs in any order (TRK-8a; mine,
   2026-12-08, open to the owner):** the real test's Pavlov's Dog - Essential Recordings 1974-2018
   (files naming Discogs 31787873, a Discogs-only 5CD box) went unresolved with another album as the
   closest. The release the files name was fetched and scored (live, and from the local Discogs data),
   but the owner's discs 3 and 4 are the release's 4 and 3, and TRK-8's re-ordering needed proof the
   copy lacks. The release the files name may now be re-ordered disc by disc when every length fits
   (verified by the layout, never trusted on the ID). Replayed offline: the box is the pick, 68 of 68
   lengths; its pressing stays unproven (24-bit files are no rip of its CDs: Album only). After review
   (2026-12-08) the files' release ID opens only the disc-order view, never the missing-tracks one.
   Gates for 36-38 (5f3f94e, --real, seed 11, n=1000): mix 93.0 %, false identifications 5, wrong joins
   0, wrong moves 0, idempotent 99.5 % (unchanged); boxes 85.6 % against 85.5 % on 9a56e8a at the same
   settings, false identifications 9 and wrong moves 107 on both (the same cases), wrong joins 0,
   idempotent 99.1 % (99.0); one box case better (c0507), none worse.
   Gates after the review's fixes (431b2dd, same settings): mix 93.0 %, 5, 0, 0, idempotent 99.5 %;
   boxes 85.6 %, false identifications 9 and wrong moves 107 (the same cases as 9a56e8a), wrong joins
   0, idempotent 99.0 %; c0507 still better, none worse.
39. **A folder named as a release that holds some of its folders keeps the rest (SET-0; mine, 2026-12-08,
   open to the owner):** the box benchmark (--real, seed 11, n=1000) counted 107 wrong moves in five
   boxes. Three (c0707, c0636, c0469) were one cause: a disc's lengths drifted beyond the index's
   tolerance, the index matched the box's other discs and kept them, and the drifted disc - matched
   alone as its original album, unproven - was filed out of the box. A folder whose name names a
   release of the index that holds two or more of its folders (most of its discs there) is now that
   release's folder: its albums no proof files are filed together with them or all stay. Not an
   artist's own folder unless its whole name is the release's title (and not the artist's name).
   The other two (c0553: twenty discs in the artist's folder, seven with unknown lengths; c0715: a
   Discogs-only box of fifty albums in "Stuff") carry no evidence of the box in content or names and
   are left: the albums they may be are filed as such.
   Gates (d9cae15, --real, seed 11, n=1000): boxes 85.6 %, false identifications 9, wrong joins 0,
   wrong moves 69 (107 on 7473c0a: c0469, c0636, c0707 now kept whole in place, no case worse),
   idempotent 99.0 %; mix 93.0 %, 5, 0, 0, idempotent 99.5 % (unchanged).
   Narrowed after review (2026-12-08; mine, open to the owner): holding every unproven album of such a
   folder held unrelated albums too ("Greatest Hits" holding a whole two-disc "Greatest Hits" beside
   other artists' albums; a whole proven box beside a bonus album). Now only a folder that can be a
   missing disc of the release - each of its discs fitting a different missing audio disc by track
   count, one either way - is held with the release's own folders; a release with no disc missing
   holds nothing beside them; a proven album is held only as one of the release's own folders. An
   artist's folder is judged by the files' own album artists too, not only the index's credit
   ("Bob Marley - Live" and a "Live!" credited "Bob Marley & The Wailers"). The watcher's one-album
   plan ties a drifted disc to the box's folders as the plan-wide check does (plan.set_ties).
   `engine.index_named_set` became `engine.index_named_ties`.
   Corrected after a second review (2026-12-08; mine, open to the owner): the missing discs were
   handed out first come, in folder-name order - a proven album, or an unrelated one, sorting before the
   drifted disc took its place, and of two drifted discs out of name order one was lost. The engine now
   only lists which missing discs each folder can be (`engine.index_named_sets`); the plan leaves out the
   proven and matches the rest to the missing discs (a maximum matching, `engine.named_ties`). The
   watcher plans a proven box folder with every folder that may be its missing disc (before, only an
   unproven album was tied, and the watcher filed the box and left the drifted disc), so it holds what
   the plan-wide check holds.
40. **The benchmark judges every piece of an unknown album; a claim inside it is counted apart (mine,
   2026-12-08, open to the owner):** the scorer read a false identification from the piece holding most
   of an unknown unit's files only - nine Discogs-only boxes split in pieces had a claim on a smaller
   piece scored right, and fixing a main piece only moved the claim. Every piece is judged now. A claim
   whose every disc is a disc of the hidden release (by the index's lengths, each disc a different one)
   is CONTAINED - the files really are that release's discs, and nothing in 1b 4a tells it from a box
   the database lacks - and is reported in a column of its own ("contain"), neither right nor a false
   identification; a claim on a release with discs the copy lacks, or an unrelated one, is a false
   identification. The generator now also hides, with a not_in_db or Discogs-only release, the
   album's other database entries - the same title, artist credit and audio disc layout in another
   release group (c0518: the box's twin was found and written at album level, rightly). Figures before
   and after this change are not comparable: the gates were run again on the same engine (b6f3649).
41. **Some discs of a box tagged as another album are not that box's (SET-2 A1; mine, 2026-12-08, open
   to the owner):** c0639 of the box benchmark - five discs of AC/DC's "Bonfire", every file tagged
   "Bonfire" - were taken by their lengths as discs 8 and 21-24 of a 27-disc "The Complete
   Collection" and written exact. IDX-1's names check refused another album only when the artist
   differed too. A SET-2 part hit is now refused when the files' own album tags give one title unlike
   the release's, whatever the artist, unless each disc's tag is its matched disc's own title (a box's
   discs tagged as their original albums). From an Opus advice report on the nine Discogs-only false
   identifications. Gate (0c6becf, new scorer, against 31877ab): boxes false identifications 11 -> 9
   (c0639, c0685), album 85.6 % -> 85.3 % (c0224, c0645, c0799 lost), wrong joins 0, wrong moves 69;
   mix unchanged (93.0 %, 11, 0, 0). Narrowed after the gate: a release holding the discs alike titled
   as the tags (the album's entry in another wording) is no other album - c0224 back; c0645 and c0799
   are bad_tags cases whose files are tagged as another album: lost by design.
   After a second review (2026-12-08): A1 now also guards SET-1's partial box of sibling folders
   ("Bonfire CD2", "Bonfire CD4" joined as discs of another box) - it held only within one folder.
42. ~~**A release with discs missing is a set only with what can be its missing discs (SET-1 A2; mine,
   2026-12-08, open to the owner):** c0690 and c0718 joined folders as a release missing some discs
   (a 40-disc "The Masterworks" missing six discs of 21, 22, 15, 15, 17 and 18 tracks) while the folders
   it left out beside them (27, 22, 21, 26, 19 and 18 tracks) could not be those discs. The pick is now
   refused unless the music discs left out (six tracks or more) are no more than the missing discs,
   each of a different missing disc's track count, one either way - the drifted disc of decision 39
   still joins; with more than a few discs missing (a partial box), any such disc refuses it.~~
   **Dropped (mine, 2026-12-08):** gated (a360375, new scorer, against 0c6becf) it changed no false
   identification - c0690 and c0718 stay claimed by their per-folder SET-2 pieces, as the advice
   foresaw - and made c0690 no longer idempotent (boxes idempotent 99.0 % -> 98.9 %); reverted.

43. **A disc ID proves the CDs, not the product the files say (SET-2 C; mine, 2026-12-08, open to the
   owner):** c0503's six discs carry disc IDs found on "DOUBLE HEADS" alone and were written as that
   pressing, proven, while every file says "1980–1981", 10 discs. The disc-ID carrier among a set's
   holders is now a guess (written without a tick, the carriers in the notes) when the members' own
   tags agree on more discs than the release has or on one album title unlike its title (the spirit of
   decision 36). It stays a claim; only its tier changes.
   Gate (fd99ece, new scorer): no case changed on either run - c0503's carrier was already written
   as a guess there (another holder lists no disc ID: TOC-3); kept for the case the test describes.
   Corrected after a second review (2026-12-08; mine, open to the owner): C compared the tags with the
   index's top holder's title and its audio discs; it now compares them with the carrier of the disc IDs -
   its own title, or a Pseudo-Release of the same discs (a translated title), and every medium of it as a
   tagger counts them (a CD+DVD set tagged "of 3" is no bigger set). And one release alone holding a
   set's discs by their lengths was written as a proven pressing (nothing ranked it, nothing marked it a
   guess): it is now proven only when its media carry the copy's disc ID of every disc there (then C
   applies), else written as the only release the lengths fit, not proven - inferred, no tick, never
   filed unasked - as several alike already were (1b 4a: no pressing from lengths alone).
   Gates for 39 (narrowed), 40, 41 and 43 together (3f38f4a, --real, seed 11, n=1000, new scorer,
   against 31877ab): boxes 85.4 % (85.6), false identifications 9 (11; c0639, c0685), contained 6,
   wrong joins 0, wrong moves 69, idempotent 99.0 %; mix 93.0 %, 11, contained 3, 0, 0, idempotent
   99.5 % (unchanged). Lost: c0645 and c0799, bad_tags cases tagged as another album (41, by design).
   On the old scorer, 39 narrowed (b6f3649): boxes 85.6 %, 9, 0, 69; mix 93.0 %, 5, 0, 0.
   Gates after the second review (6e102d9, same settings, new scorer): boxes 85.4 %, false
   identifications 9, contained 6, wrong joins 0, wrong moves 69, idempotent 99.0 %; mix 93.0 %, 11, 3,
   0, 0, 99.5 % - no case's outcome changed against 3f38f4a. Tagged in place, not filed: boxes 601 ->
   795, mix 793 -> 840 units - the sets one release alone holds by lengths, now inferred, not proven.
   Corrected after the merge's full run (2026-12-08; mine, open to the owner): the one-holder pick was
   also capped below the filing floor as a guess, so a partial box of one release was never filed
   (tests/test_v0943_partial_box.py). Its album is sure; only its pressing is not: it is now written
   with the pressing tier "inferred" (TAGMENDER_PRESSING, never "proven") and filed as any tagged album
   is (3.6, 3.6b). Several pressings alike stay a guess, as before. **Superseded 2026-12-11 by decision
   56 (owner): the one holder by lengths is written album only, no pressing; its filing unchanged.**
   Gates (f187e4a, new scorer): boxes 85.4 %, 9, 6, 0, 69, idempotent 99.0 %; mix 93.0 %, 11, 3, 0, 0,
   99.5 % - unchanged. Tagged in place: boxes 699 (601 before the one-holder change, 795 with it capped),
   mix 806 (793, 840). The rest are albums whose score is below organize_min_confidence: they were filed
   by file_below_score only because their pressing passed as proven; MOV-5b (2026-12-06) files below the
   score unasked only an album proven exactly, never one whose pressing is inferred - so they are tagged
   where they are, the move offered.
44. **Owner rulings on decision 36 and on filing inferred albums below the score (owner, 2026-12-08):**
   after the second real test (826c5fc: as_is boxes 8/10 right with the other 2 not judgeable,
   soundboards 10/10, no wrong album, split or wrong move), the owner accepted my two recommendations
   ("go"). (1) Decision 36 (TAG-6, BOX-5) stands as the owner's rule: when the copy's code is on several
   pressings, the release the files' own tags name is kept - catalogue tier, the code's carriers in the
   notes - only where that code is unknown on it, never different, and nothing of the copy is against it.
   It amends TAG-2 ("another tagger's IDs pick nothing") for that case only. (2) MOV-5b stays as decided
   2026-12-06: an album whose pressing is inferred (decision 43's one holder by lengths) and whose score
   is below organize_min_confidence is tagged where it is, the move offered, not filed unasked. More of
   them are to be filed by better evidence (codes from folder names and scans, Discogs-only releases in
   the content index), not by lowering the rule. Decisions 37-43 stay mine, open to the owner.

45. **A barcode in your files' album title is your copy's barcode (BAR-19) (mine, 2026-12-08, open to the
   owner):** the owner's real test, case 20 (Radiohead - I Might Be Wrong, disc 6 of the 2007 7CD box, its
   release IDs removed): every file's album tag reads "I Might Be Wrong. Live Recordings [7CD LTD Edn 2007
   Box Set #5099951722920]", the box's barcode (Discogs 1216703, MusicBrainz 5fdd4427); TagMender read
   barcodes from barcode tags and the folder name only (BAR-14), so it never searched it and wrote a
   standalone CD by a disc ID on five pressings (catalogue tier). Now a 12- or 13-digit number standing
   alone in every file's album title, its check digit valid, is read as BAR-14's folder-name barcode (the
   owner's own words, never another tagger's), searched, and proves the release carrying it alone when that
   release's disc fits the files (BOX-3: track count, titles in order, listed lengths). DSC-12a ("a disc ID
   proves the disc, not the box") counts such a barcode - and BAR-14's folder-name one - as the files'
   code of the box. On several pressings it stays REL-2's catalogue tier; one failing its check digit is
   no barcode. Note: the files' own Discogs ID 2412294 (the real test's ground truth) is the box on a
   memory stick (WAV), not the CD box the barcode names; with the IDs kept, the barcode now names 1216703.
   *Amended (mine, 2026-12-08, open to the owner), after two reviews:* (a) the title's barcode is
   compared without leading zeros, as the tags' codes are (a 0-leading EAN-13 or its UPC-A form). (b) A
   title barcode equal to the barcode in the tags, when another tagger wrote the tags, is that tagger's
   word (its script's "%album% [%barcode%]"; TAG-2, decision 36), never your copy's; one your folder name
   names too stays yours (BAR-14). Case 20's files carry no barcode tag, so their title barcode still
   proves. (c) DSC-12a reads your folder-name and title barcodes as the matcher read them (the title as
   before TagMender's job, the folder's first name: REP-1), so an album an earlier job tagged is repaired
   as a fresh copy would be; and they promote TagMender's own earlier guess of that release (TIR-1 keeps
   only the codes that job wrote from counting).
46. **The box's barcode over the release the files name (owner, 2026-12-08):** for the real test's
   Radiohead folder (disc of a 7CD box; files tagged with Discogs 2412294, the Memory Stick edition; the
   album titles and the parent folder carry the CD box's barcode 5099951722920, Discogs 1216703 / MB
   5fdd4427), the owner ruled: "The evidence is in the barcode. I would trust the barcode that comes along
   with the box set. I may have picked the wrong version to tag it." This confirms REL-2's order for this
   case: the copy's own barcode, from its folder name or album title, outranks another tagger's release
   ID (supports decision 45, BAR-19). tools/real_test.py takes the owner's correction of a folder's
   ground truth from the pick file's "truth" entry (`corrected_truth`), so this folder is now judged
   against 1216703 / 5fdd4427.

47. **A code on one release proves it over a stronger code several pressings carry (REL-2) (mine,
   2026-12-08, open to the owner):** live, case 20 still lost the box after BAR-19: the title's barcode
   was read and searched, and the box (Discogs 1216703 / MB 5fdd4427) was scored as disc 6, "barcode
   agrees" - but your disc ID on three standalone MusicBrainz CDs (two Discogs entries through them)
   counted as the box's rivals (`mc.pressing_proven`: any candidate proven as strongly or more), so the
   box was proven by nothing, and being 2007 against the album's 2001 it scored 95.8 behind them in the
   tie. Now a stronger code that several pressings carry is no rival (it proves none of them, REL-2's own
   words); a stronger code on one other release still contradicts. And in a tie, the one pressing your
   copy's barcode, disc ID or matrix proves leads it, whatever the year or country put ahead
   (`mc.classify`). Rank 1 (a catalogue number) is not promoted so. The live re-run gives Discogs
   1216703 in both variants. Also: tools/real_test.py judged a soundboard pick's folder by the pick's
   kind, so "no release" counted right for an album whose files name one; each album is now judged as
   the kind it is.
   *Narrowed (mine, 2026-12-08, open to the owner), after review:* the first form let any stronger
   code several scored entries carry stop counting, so a barcode on three releases proved one, two
   Discogs entries of one MusicBrainz release counted as "several", a MusicBrainz release listing other
   disc IDs was proven over your disc ID, and borrowed or neutralised disc IDs (_weigh: Discogs's, TOC-3's
   discid_less) picked pressings again. Now (`mc.sole_code`) your barcode or catalogue number proves X
   over your disc ID only when no other pressing carries it or any code of yours as strong (the disc ID
   set aside), your disc ID is unknown on X (a Discogs entry, or a MusicBrainz release known to list
   none there), and it is on two or more distinct MusicBrainz releases. Only such a pressing is promoted
   in the tie (never by a disc ID), as proven: the country order's guess and its note are dropped.
   *Across both databases (mine, 2026-12-08, open to the owner), after the review of 24d7226:* a
   Discogs entry's disc ID was taken as unknown always, so a MusicBrainz release listing other disc IDs
   was proven through its Discogs twin; and the rival check saw one database. Now
   `match_albums.sole_code_lookup` (before the two results are combined) marks the pressings
   `mc.mark_sole_codes` allows - no pressing of either database (its own twins aside) carrying your
   code or one as strong, and the MusicBrainz release of that pressing (the release itself, or the
   scored ones linking the Discogs entry) looked up (inc=discids, at most three, cached) as listing no
   disc ID on your files' medium; a failed look-up proves nothing, a Discogs entry no scored
   MusicBrainz release links is unknown - and scores both again. TAG-6's keeping of your files' Discogs
   release likewise asks its MusicBrainz release (looked up by `tagged_discid_less`). Radiohead's box,
   MusicBrainz 5fdd4427: its disc 6 lists no disc ID (disc 7 lists one), so the barcode proves it.
   *Simplified (mine, 2026-12-08, open to the owner), after the fourth review:* marks kept on the
   album (made once, before the scan, shop, gnudb, fingerprint and other steps added candidates, and
   carried through every later scoring) missed rivals found later; every MusicBrainz release linking a
   Discogs entry counted as its own twin; and the box's disc (an audio-disc number) was compared with
   MusicBrainz's raw medium position. Now nothing is kept on the album and `sole_code_lookup` is gone:
   `match_albums.sole_code_final` runs once, after every step and just before `decide.settle`, on the
   final candidates of both databases (`mc.mark_sole_codes`); a twin counts only one to one (any other
   linking release is another pressing); the medium is your audio disc as the MusicBrainz candidate
   numbers it (`mc.disc_media`: video skipped, SACD layers one disc), also in `tagged_discid_less`; a
   Discogs box disc for a MusicBrainz release without its own box view proves nothing. Only when a
   marked pressing is not already the pick are both results scored again (fresh, unmarked entries,
   marked again from the cached look-ups) and combined.
   *Placed (mine, 2026-12-08, open to the owner), after the review of 2fc37ac:* `sole_code_final` now
   runs after the country step and before the release rules are asked of the pick, so a pressing it
   switches to is gated like any; and it changes nothing unless a marked pressing actually leads its
   database's result after classify (promoted in its tie) - then the two are combined with the
   profile's country order and release preferences, as the country step combines them. A mark outside
   the tie leaves the country step's pick and status as they were.

48. **Your folder's code decides among pressings the index holds alike (IDX-1, REL-2) (owner,
   2026-12-08):** asked whether a catalogue number in the folder name should be used where IDX-1 finds
   several pressings by their lengths alone, the owner answered: "if the catalogue number in the folder
   name gives you hints towards tagging then yes". Found on "[2009.03.23, RHEADCDX 1] PAblo HONEY [2 CD +
   DVD, box set, ltd.]" (tags stripped of IDs): the index found seven pressings alike and wrote the one
   carrying RHEADCDX 1 only as the closest ("inferred", its confidence held below filing), the folder's
   number never asked - the search path reads it, the content path did not. Now `Engine._content_identify`,
   when your disc IDs prove none of them, asks `_folder_code_pick` with the folder read as the matcher
   reads it (`read_album`: BAR-14/BAR-19 barcodes, the folder's own catalogue numbers, its name before
   TagMender's job - REP-1): a barcode on one of the tied pressings alone proves it (proven, as REL-2
   (1)); a catalogue number on one alone gives the catalogue tier (REL-2 (2), marked so); a code on
   several narrows the tie to them, still a guess; on none nothing changes. It never overrides stronger
   evidence: your tags' barcode another than the folder's (nothing read), a pressing listing another
   barcode than your copy's (never picked; unknown is fine), your disc ID on some of them (only those),
   an aligned hit (the album only). One reader of the folder's codes and REL-2's tiers, no second
   decision path. SET-1's sibling-folder sets (`_index_set`) are not changed by this decision. Tests:
   tests/test_v0980_idx1_folder_code.py.
   *Narrowed (mine, 2026-12-09), after review:* two defects, each found by a probe. (1) Where your copy
   has a disc ID that no tied pressing carries, a pressing listing other disc IDs on your medium was
   still picked by the folder's code. Now TOC-3's test (`_lists_other_disc_ids`, taken out of
   `_holders_ranked` and shared) rules it out: unknown is fine, different never. (2) The tags' barcode
   counted whoever wrote it, so a barcode Picard copied from its own pick ruled out the other pressing
   sharing your folder's number and made that number "on one alone". Now only your copy's own barcode
   counts (`decide.copy_barcode`), and a code is counted over every tied pressing listing it before
   any is ruled out: shared, it only narrows; on one that is ruled out, nothing changes. Left as it is:
   an album the search found album-only, whose files name another tied pressing, is not taken over by
   a folder barcode (the IDX-1 gate before it is unchanged). *Recheck (mine, 2026-12-09):* your own
   barcodes disagreeing (the folder's and your own tags', or two in the folder: `decide.copy_barcode`
   finds none) left no barcode to rule pressings out, so a catalogue number promoted a pressing of a
   third barcode; now no folder code is used then. *The live case (mine, 2026-12-09, open to the
   owner):* the real "PAblo HONEY" folder, its release IDs stripped (real_test's no_ids), still comes
   out "closest" - correctly by these rules, not by a missed reading: the folder's RHEADCDX 1 is read
   (`catnos_folder_own` = rheadcdx1) and is on 8bc2ad8e alone, but (a) your files' tags carry barcode
   5099969360626 and catalogue number RHEADCDN 1 - MusicBrainz 509ca2da's, which Picard wrote; with the
   IDs stripped they read as your copy's own, and 8bc2ad8e lists 5099969360428 - and (b) CD ONE's disc
   ID rebuilt from the files is on no release, while 8bc2ad8e lists another there (CD TWO's is on it and
   four others). Either is "stronger evidence against" under this decision. Taking 8bc2ad8e would need
   the owner to rule the folder's number over the tags' barcode, or a rebuilt disc ID found on no
   release to count as unknown rather than different.
49. **A copy that is no CD rip has no disc ID rebuilt from its lengths (TOC-4) (mine, 2026-12-09, open
   to the owner):** the owner's real test, "Nektar/1973 - Remember The Future [50th Annv 4CD]": the files
   are the 2023 digital release (MusicBrainz 3eca5201, 4 "Digital Media", 21 tracks, no barcode or
   catalogue number) and name it in their own tags. TagMender wrote instead the 4CD + Blu-ray box
   (a21f8e62, barcode 5013929484696, Discogs 28996906), exact, confidence 100 - over the files' own ID
   (TAG-3 "replace", the score at the threshold) and with the IDs stripped alike. Nothing on the copy
   carries that barcode. Root cause: discs 3 and 4 of the download are whole CD sectors (cut from the
   CD's master), discs 1 and 2 are not (7 of 21 tracks off the sector); `disc_tocs` rebuilt a TOC per
   disc, so discs 3 and 4 had disc IDs - the box's CDs 3 and 4 carry exactly those (a digital release
   carries none) - and the matcher's "disc TOC" clue (via disc_id) proved the box, REL-2 (1). A TOC
   rebuilt from lengths proves only that the audio has the CD's lengths, which a download of the same
   master has too. Now a copy whose CD-quality lossless tracks include two or more that are not whole
   sectors (MED-24 lets one be trimmed) is no CD rip, and no TOC is rebuilt from its lengths on any
   disc (`match_albums.not_cd_rip`, in `merge_tocs` and `engine._disc_ids`); a rip log's or cue
   sheet's TOC is unchanged. The live copy now plans: IDs stripped - album only, the original release
   (REL-2 (3)); as it is - the files' own 3eca5201 kept (IDX-1's "closest", the files naming it).
   Left as it is: a copy mixing CD-ripped discs with downloaded ones loses its rebuilt disc IDs (album
   only rather than a pressing - never a false one); the folder's "4CD" still leaves the digital
   release out of the search's candidates. Tests: tests/test_v0981_toc4_digital_not_cd.py.
   *Amended (mine, 2026-12-09), after review:* TOC-4 was judged per folder read, so in a set of disc
   folders each planned alone first (DSC-10 / DSC-14 / DSC-22 / SET-1: `_release_set_groups`,
   `identify_all`) a download's whole-sector disc folder still got its rebuilt disc ID and the box
   (exact, its barcode). Now the copy is judged whole: every file of the set the folder is part of
   (`Group.siblings`, `engine._copy_files`, handed to the matcher as `copy_files`: `read_album` ->
   `copy_not_cd` -> `merge_tocs(no_cd=...)`; `_disc_ids` on the content path likewise). No second
   notion of a set: the grouping the set code already made. Left as it is (refuted in review): a folder
   holding only whole-sector discs is indistinguishable from a CD rip without a log.
   *Amended again (mine, 2026-12-09), after a recheck:* (1) a cue sheet of one file per track, each
   track at its file's start (INDEX 01 00:00:00, as foobar2000 or a download tool writes it), gave the
   TOC the lengths give, and `merge_tocs` took it where it had dropped its own: the download was filed
   as the box, proven. Now, for a copy that is no CD rip, `cue_tocs(bare=False)` leaves such a cue
   out, and a cue TOC equal to the one the lengths rebuild is dropped too; a rip log's TOC, a CDTOC
   tag and a single-file image's cue (its INDEX 01 lines are track starts) stay. (2) `_copy_files`
   pooled DSC-11's "albums" clusters ("Album [CD]" beside "Album [WEB]", "Album" beside "Album (2015
   Remaster)"): separate copies, so a real CD rip lost its rebuilt disc ID to a download beside it.
   Now only the shapes whose folders are the parts of ONE copy pool (`engine.ONE_COPY_SHAPES`): DSC-10
   "discs" and "numbered", DSC-22 "titled", DSC-14 "discids", SET-1 "index"; never "albums" (both
   places that set it: `_one_release_groups` and the DSC-11 copies of one album folder).

50. **Your disc ID is never left out for a catalogue number typed beside it (TOC-5) (mine, 2026-12-09,
   open to the owner):** a real miss of the owner's 99% test, Blank & Jones - So80s (So Eighties) Vol. 3
   [3CD] (Opus, three EAC logs with full TOCs, ripped February 2011). The logs were read and fit every
   disc; their three disc IDs are all on MusicBrainz e5d3936d (Soulfood, catalogue number listed there
   "SCD 0317"). The logs' output folder types "(SC 0317)" (CAT-13), read as the folder's number - the
   number MusicBrainz lists on b2ef9865, a 2015 entry sharing the barcode and the lengths and listing no
   disc ID (Discogs lists "SC 0317" on both its entries, 2499803 of 2010 and the 2015 repress 8554591).
   `classify`'s folder-name rule left e5d3936d out ("folder catalogue number is not on it"): its
   exemption for a release your copy proves applied only when no proven release fitted the folder name,
   and the catalogue number was not part of that fit, so the only proven release was itself the "fit"
   and was dropped. b2ef9865 alone was left, and PRF-1 proved nothing (album only). Now the number
   leaves out a release your copy proves (exact disc ID, barcode, the files' shop link) only when some
   other release your copy proves carries it; then it still picks between them. Nothing else changes:
   the matcher's weights (EVI-1) are untouched, so with nothing else the two releases are a conflict
   PRF-1 does not settle (album only, as before); here DAT-3 (the logs' 2011 against b2ef9865's 2015)
   leaves the later entry out and e5d3936d is proven by its disc IDs, exact. Not changed: IDX-1's
   `_disc_ids` rebuilds disc IDs from the files' lengths only, never from the logs (a lossy rip gets
   none there); on this album it changes nothing (b2ef9865 lists no disc ID: TOC-3's unknown, still a
   guess) and is left for a separate decision. Tests: tests/test_v0982_toc5_disc_id_over_typed_number.py.
   *Narrowed (mine, 2026-12-09), after review of 1020ca6:* TAG-3's hold (another tagger's release
   that the folder name rules out) still counted the typed number against the release your disc IDs
   prove when it was the pick itself, so the same album tagged by Picard with e5d3936d was held for
   review ("the folder name rules that out") while untagged it was exact. Now a tags' release that is
   the pick, proven by your copy and kept though the number is not on it, is not contradicted; the hold
   stays for a tags' release that is not the pick (the number's release outscoring the one your disc
   IDs prove: one of the two is wrong, a person decides). Renamed TOC-5 / decision 50 (TOC-4 and
   decision 49 went to the parallel Nektar fix).
   *Recheck (mine, 2026-12-09), after f3404d7:* "some proven release carries the number" was read as
   "the number is not absent from it", and a release listing no catalogue number is never "absent": a
   second entry carrying your disc IDs and no number (a duplicate or regional entry) let the typed
   number leave the numbered one out, and the number-less entry was taken unheld. Now the number must
   be on the proven release (`folder_catno_agrees`); two proven entries neither carrying it stay side
   by side, nothing left out by the number, and their tie is held for review as any. And the TAG-3
   reason was untrue where the tags' release is one your copy proves and TOC-5 kept (the folder name
   did not rule it out): it now says your disc ID (barcode, shop link) proves the tags' release and the
   typed number names the pick - one of them is wrong, a person decides.
   *The live run (mine, 2026-12-09), after 45674b6:* the real folder still came out album only. With the
   owner's settings the scans are read: the barcode 814281010050 (on both MusicBrainz entries) and
   "SC 0317" printed on them. So b2ef9865 was proven too, by the barcode it shares with e5d3936d,
   and as the proven release carrying the number it let the number leave e5d3936d out ("the name
   picks among proven pressings"). DAT-3 then had no 2010 release left to prefer, b2ef9865 (2015) was
   MusicBrainz's pick, and PRF-1 proved nothing (e5d3936d's disc IDs outrank it; on Discogs 2499803
   tied with 13731457). Now the number leaves out a proven release only for a release carrying it that
   is proven as strongly: your exact disc ID outranks a barcode, and a barcode both share does not tell
   them apart - the disc ID does. Equal proof (your disc IDs on both, or the barcode only on both):
   the number still picks. Tests: `test_TOC5_a_barcode_both_share_*`, `test_TOC5_your_disc_id_on_both_the_number_still_picks`.
   *Review of 4d2049c (mine, 2026-12-09):* TOC-5 ranked the proof with its own test (an exact disc ID
   clue only), while PRF-1 (`copy_proves`) also ranks a Discogs entry your disc ID reaches through the
   MusicBrainz release that links it (and your disc's matrix). So on Discogs the entry linked from the
   disc-ID release, listing SCD 0317 as MusicBrainz does, ranked as barcode-only - equal to the 2015
   repress carrying the number - and the number left it out: combined review, or the repress unproven.
   Now TOC-5 ranks by `copy_proves` itself (3 disc ID, 2 barcode / shop link / matrix; the catalogue
   number being weighed is not proof): one ranking. A link CTDB found by a near match (TOC-2) is still
   no proof and is left out by the number as before. Without the logs' date, the number's release still
   leads on each database by the matcher's weights and PRF-1 proves nothing: album only, as decided.
   *Recheck of ab7da52 (mine, 2026-12-09):* ranking alone let the number settle a conflict between two
   codes of the copy: your barcode on one release, your disc's matrix on the other - both rank 2 - and
   the number on the matrix's release left the barcode's out (no runner-up, no reason). Now the number
   breaks only a tie the code cannot: releases proven by the SAME code (your disc IDs on both, the one
   barcode on both). Different codes naming different releases leave nothing out; the pick and its
   runner-up are as before TOC-5 (PRF-1 proves neither: album only). A matrix read only in the scans'
   page text is a clue, never proof (matrix_clues), and TOC-5 does not count it; only the disc ring's.
   Left as it is, reported: PRF-1's `copy_proves` itself ranks any "matrix" clue 2, the page-text one
   included - pre-existing, not changed here.

51. **A live show whose closest listing is the same name on another date keeps its own tags (LIV-2)
   (mine, 2026-12-09, open to the owner):** a real miss of the owner's 99% test, Gov't Mule -
   "2009-12-31 Live At The Beacon Theatre, New York, NY [3 disc]": an official soundboard download
   (its text file says "OFFiCiAL DL (SBD)" and lists four discs, 10+9+13+8 tracks) re-encoded into
   three folders, "Disc 2" holding the official discs 2 and 3 interleaved, so 18 files share their
   track numbers. No barcode, catalogue number or disc ID; neither MusicBrainz nor Discogs lists the
   show (two researchers). It was left Unresolved with nothing written: its closest listing, MusicBrainz
   2e9f8328 "Live at the Beacon Theatre (New York City, 12/31/2017)", scored 48.9, and LIV-1 read its
   title similarity (over 0.75) as "a listing of this album". The repeated track numbers were not the
   cause (they only added a reason). Now a listing whose title names a full date, none of whose
   readings (month or day first) is your show's date, is another show: LIV-1 applies as for any show no
   database lists (album_only, album known from your tags, no release ID, nothing of a database
   written), with a note naming the listing. Not changed: a listing titled with your show's date or
   with no full date is decided as before - matched when it fits, a tie of pressings TIE-1's, a
   low-scoring one Unresolved; a two-digit year (12/31/17) is not read as a date. The shared track
   numbers are left as the files have them: the files' names (201.DL, 201.F) do not say which disc
   each is on, and the official layout is only in the text file, which is not read for this; no disc
   number is invented. Tests: tests/test_v0939_liv2_another_show.py.
   *Amended (mine, 2026-12-09), after an independent review of c80e8be:* (1) any digits shaped like a
   date counted: "Live at the Beacon Theatre (12/30-31/2009)" was read as months 30 and 31 and called
   another show for a 2009-12-30 or -31 show, "2009-12-30/31" as the 30th only, and "13/13/2009" as a
   date. Now only real dates count (`engine._listed_dates`), and a range of days - 12/30-31/2009,
   2009-12-30/31, 30-31.12.2009 - is another show only when your date is outside it. (2) only the
   closest listing was checked: with another date on top and your show's date (or none) on a lower
   listing, the album was kept on its own tags beside a listing that may be it. Now every listing of
   either database whose title similarity is 0.75 or more must name another date; one that does not
   leaves the album decided as before (Unresolved, for review, with that listing). The matcher's scored
   lists (`decide.py` `mb_scored`, `discogs_scored`) now carry each release's title for this; nothing
   else reads it (an added key: the Picard plugin's vendored copy needs no change to keep working).
   Not done: month names ("Dec 30-31, 2009") and two-digit years are not read (such a title counts as
   naming no date: decided as before). A New Year's Eve show listed under the next day's date
   (1/1/2010) counts as another show. With the closest listing titled unlike your album, a lower one
   titled as it still does not stop LIV-1 (unchanged from LIV-1).
   *Rechecked (mine, 2026-12-09), after a recheck of a6c0981:* a run of days across a month or a year
   was read as separate dates or misread ("12/31-1/1/2010" as 1 January only, "30.11.-1.12.2009" as
   2009-01-12), and a run longer than 8 days (a residency, "12/15-31/2009") fell back to its first
   day: each called a show inside it another show. Now `engine._listed_dates` reads each date as the
   spans (first day, last day) it can be, with no cap on a run's length; a run's start written before
   the date (12/31-, 30.11.-, 10-) is read with it, a start later in the year than the end taken in
   the year before. And as a safety net a title naming two dates or more can be your show when your
   date lies between the earliest and the latest of them (12/30/2009-1/1/2010, 2009-12-30 -
   2010-01-01). Only a title whose every date and run leaves your date out is another show.

52. **Rows of one release looked up apart are looked up together; a disc beside it is not missing
   (SET-0, DSC-11, LKP-1, DSC-12) (mine, 2026-12-10, open to the owner):** a real case of the owner's:
   a release of two CDs split by an old job into two sibling album folders, "<Album>/Disc 01" (5
   tracks) and "<Album> ~128b/Disc 02" (15 tracks). The owner opened the first folder, added the
   second to the list, pressed Look Up on row 1, then on row 2, then Apply. Each look-up planned its
   row from its own folder alone: SET-0 kept each where it is ("one release holds it together with the
   folder ... beside it (by every disc's track lengths)") and DSC-12 said "disc 2 missing" of the one,
   "disc 1 missing" of the other - contradicting the SET-0 note - and Apply ran both stored plans as
   they were: the release never filed as one album, though one look-up of both rows, or a plan of
   their parent, joins them into one (Disc 01 + Disc 02). A row waiting for that folder during row 1's
   look-up (LKP-1's "folder") was looked up alone after it, the same way. Now (1) Look Up of a row also
   looks up the listed rows one release may join it with (`engine.set_mates`, `gui/overview.py`
   `with_set_mates`): what `engine.set_sibling_roots` would read from one parent with it - by their
   folders' names (DSC-10/DSC-11, as before) or by TIED, the pairs the rows' own plans keep together by
   content (each row's SET-0 `set_kept` sibling beside the row's folder). Every guard of
   `set_sibling_roots` stays (only rows read from their own album folder, at most
   SET_TRIAL_MAX_DISCS, never a parent that is the library or a watched folder) and `siblings_kept`
   is still asked before planning from the parent. A set's rows are looked up again even when already
   looked up the same way - the row asked for too, so neither is planned without the other - unless
   every row of the set was (then asked as before); the line under the list says how many were looked
   up with their set. Asked while another look-up runs, such a row does not join it as a plan of its
   own folder (LKP-1): it waits ("folder") and is looked up with its set after.
   Never a row of another profile, applied or being applied, taken out, or left out by you; nothing
   unlisted is pulled in (a lone listed disc stays where it is, SET-0). Named for a set by a name
   only, or by the box branch's sibling, a row's tie is a prior as any name: the plan of the parent
   decides, as always. (2) DSC-12: in SET-0's content branch the plan records in `set_kept["held"]`
   the disc positions the folders beside the album hold, by the index's best hypothesis holding the
   album's folder with them (`plan._held_by_ties`, `engine.index_kid_sets`), only when that
   hypothesis's release is the album's own (its MusicBrainz ID); `_sets_missing` counts them as there.
   A disc nobody holds is still missing; the name-only SET-0 branches are unchanged. Not changed:
   Apply and the executor (Apply runs the reviewed plan; halves applied apart stay in place, safe);
   the joined look-up replaces both rows (`looked_up_one`), so the earlier plan of row 1 is not
   applied beside it - by key, and (review fix, 2026-12-10) by files: a row not applied every file of
   which is in an album found is that album's row now (`rows_held_by`), so a look-up cancelled after
   the joined album came in, before the mate row's own key, never leaves the mate's old in-place plan
   ready beside the joined one (one file in two albums of one Apply). A row sharing only some of its
   files keeps its row; a row applied or being applied keeps it as APL-1 says. Second review fix
   (2026-12-10): a row's files count as held when the album found plans or skips them (`srcs_of`:
   "already there", a copy - one file the joined plan skips no longer leaves the mate's old plan
   ready); only that row goes, never another row of its key whose files no album found holds; its
   marks (LEAVE_OUT, AWAIT, BUSY_OK) go to the albums found holding any of its files, as to those of
   its key (a disc you left out stays out inside its set's album); Apply refuses two albums planning
   one file (`files_twice`: says why, applies nothing - a partial overlap left by a cancelled look-up);
   and APL-1's busy folders take a key still looked up whose row an album found took (its key's
   folder, `looked_up_dirs`) and an album's files' folders (`album_dirs`), so the set's album is not
   applied beside the look-up while the mate's key still reads its files. Folders tied by content only, named as no set, are planned together from their
   parent and filed into one album folder as two rows (no name joins them into one album). Third
   review (2026-12-10): a folder beside it holds a disc only when its files' own disc numbers, where
   they have one, are that disc's (`plan._tagged_as`): two discs of one release can share their track
   lengths, and a second copy of disc 1 the index places as disc 2 by lengths alone is no disc 2. Tests:
   tests/test_v0983_set0_lookup_together.py, tests/test_v0984_dsc12_held_by_sibling.py.

53. **A set is looked up once; the album found takes its folders' listed rows (LKP-2) (mine,
   2026-12-11, open to the owner):** the owner's case of 2026-12-10: the owner dropped
   "Miles Davis/TheCompleteColumbiaAlbumCollection" (52 album folders, 70 discs, 18 of them with
   Disc 1/Disc 2 inside) into a list being looked up. SET-1 joined the 52 albums into one release at
   21:29:02 ("one release, 70 discs in 52 folders") and the list showed one joined row, Ready. From
   21:29 to the owner's quit at 21:41, the log carried 937 "timing <folder>" lines for the box's
   folders, in waves of 52, and the 51 other rows stayed in the list, "Waiting..." then
   "Looking up...". It was no requeue loop. It was one look-up of 52 rows, each row's look-up working
   the whole set out again. A look-up of one album of a set reads its sibling albums too
   (`Engine.proposals`, "a set's album is looked up with its siblings": engine.py:10897 at 5ae110c),
   so each of the 52 keys of `Engine.plan_each` (engine.py:11058 one worker, :11135 several)
   iterated all 52 folders (52 "timing" lines) and redid the joined album's artwork, level and its
   418-file plan (`identify_all` is memoised per set, `SharedSets`; `add_artwork`/`apply_level` and
   the planner's build are not). That took 25 to 45 s per row, about half an hour for the box, and
   replaced the joined row 52 times. The rows listed with no files of their own stayed because
   `rows_held_by` (decision 52) took only rows with planned files (`gui/overview.py:2875` at 5ae110c):
   a listed row has `files: []`, and it waited for its own key's turn. With DSC-10's sets
   (SET_TRIAL_MAX_DISCS = 8) the waste was small. SET-1's index sets have no such bound.
   Now (1) `Engine.plan_each` gives an album that a look-up of another album already reached (the
   keys `proposals` iterated, `Engine.reached`) that look-up's answer for it, without looking it up
   again: its own entries of that plan (`_covered_plan`, a snapshot taken before the caller has the
   plan; none when it is in the joined album). This happens in both paths. In the several-worker
   path, albums taken at the same moment as the set's first one are still looked up beside it.
   `SharedSets` works the set out once between them, and the plan of them all keeps each album
   once (`_once_each`: an album with files by its files, a row planned with no files - its look-up
   failed - by its folder, key and listed files). Every look-up's albums go into it: a Cancel can
   stop the first look-up to reach a set part-way through, while another worker's look-up reached
   the rest and gave their keys its answer, so those albums are kept, never left out (a first
   version kept only the first reacher's answer for the keys it reached; the review found that a
   Cancel then gave the rest of the set no album at all, and they left the list). (2) `rows_held_by` counts a listed row by the files it was
   listed with (`row_srcs`: its planned files, else `album_files`). The joined album takes the
   box's listed rows the moment it is found, and it takes their marks too: a disc you left out
   stays out (decision 52). Cancel after the joined album came leaves no listed row of the box. An
   answer for one of its albums arriving after the join changes nothing. A second Look Up of the
   box's row asks nothing ("already looked up"). Not changed: which albums are asked for
   (`with_set_mates`, LKP-1 joins and waits), SET-1 itself, Apply and the executor.
54. **A tick applies a row as shown; filing is File into Library (MOV-6 amended) (owner,
   2026-12-11; the details marked "mine" are open to the owner):** the owner found two things
   counter-intuitive. Ticking a "Ready - Partial" row (plan entry `below_floor`, reason "partial")
   silently looked it up again to be filed into the library. Apply then did not count it: with
   three rows ticked, it said "Apply 1 Album". Owner's decision: a tick always means "apply this row
   as shown". For an offered album (MOV-5/MOV-6: below the floor, or no release proven), that is its
   plan as it is, tagged where it is or not copied. Filing it into the library is a separate,
   explicit action. Now `PlanModel.left_out`, `set_left_out` and `tickable`, and `Overview.to_apply`
   and `highlight_applies`, treat an offered row as any ready row: its box is Apply's, Apply counts
   it, and a highlight ticks it (APL-2). There is no `file_asked` signal and no `ASKED` mark.
   File into Library is on the row's menu, offered rows only (in place of the Album menu's command
   there), and is the button over its tags (Albums' bar and the Inspector). It calls
   `file_anyway_for` and comes back ticked: you asked for it. The Album menu keeps "Move into the
   Library Layout Anyway" / "Copy into the Library Anyway". The Changes column reads
   "tagged in place (no release proven): File into Library moves it" (or "(score 92 < 95)", or "not
   copied (...): File into Library copies it"). The status tooltip reads "Tagged in place because no
   release is proven: ...; not moved into your library. File into Library moves it into your
   library." A greyed Apply, with only offered rows that have nothing to apply selected, says
   "Nothing to apply: tagged in place, not moved into your library: use File into Library". It never
   says ticked rows are skipped. Mine, open to the owner: (a) an offered row with tags to write
   starts ticked, as any ready row (0.8.84 started it unticked only because the tick was then the
   ask to file it; unattended runs tag it in place unasked, MOV-5/MOV-6); (b) an offered row with
   nothing to apply as shown (Up to date, not copied) has no box, as any row with nothing to write;
   (c) WEB-1 holds, Unresolved boxes, OUT-3 busy holds and Use ... and File It...'s AWAIT are
   unchanged, because their reasons were never "the tick is the ask to file". Watcher and command
   line unchanged (`--file-below-score`). Supersedes MOV-6's "In the app a tick files Partial and
   below-floor albums: ... ticking it is the ask ...; an offered row Apply tags where it is stays
   ticked for that, the command files it" and 0.8.84's "below the floor, the tick is the ask, also
   when it has tags to write" (test_v0884_below_floor_tick).
   Wording amended after the HIG review (2026-12-11): one action, one name - the Album menu's
   command is now "File into Library" too (`file_anyway`, its status tip covering a score below the
   floor and no release proven), and the row's menu shows that same command (Your files' menu a twin
   with its words and status tip, for its own selection). Before Apply the words no longer say
   "tagged in place": the Changes column reads "stays in place (no release proven): File into Library
   moves it" ("tagged in place (...)" only once nothing is left to apply), and the status tooltip
   "Apply tags it where it is; it isn't moved into your library. No release of it is proven: it isn't
   on MusicBrainz or Discogs. File into Library moves it into your library." (whole sentences; the
   command's name a `{0}` placeholder from `tr(FILE_WORDS)`; the dangling "no single release of it
   is" now "No single release of it is proven."). A greyed Apply says "Nothing to apply: already
   tagged where it is. To move it into your library, choose File into Library on its row or above its
   tags." (copy profile: "Nothing to apply: not copied into your library. To copy it, choose File into
   Library on its row or above its tags."). Still open: `TIER_TIPS["partial"]` ("the release is
   known, but which pressing is not proven") reads differently from "no release proven".
55. **A rip log of a CD ripped with its gaps left out fits its files (TOC-6) (mine, 2026-12-11, open to
   the owner):** the root cause of the Great Sessions disc IDs going unused. Each disc folder's EAC log
   (in "misc/", read: `match_albums.rip_logs` walks sub-folders) says "Gap handling : Left out": EAC
   cut each track's pre-gap from the files, so every file but the last is shorter than its TOC track by
   the next track's pre-gap (CD1: track 1 11645 sectors on the CD, 11446 in the file, track 2's pre-gap
   "0:00:02.65" = 199 sectors; checked on all 12 tracks to within one sector). TOC-1's fit to the sector
   (`toc_fits_audio`) took every log for another rip's (R10 / Cynic - Traced in Air): `fitting_logs` set
   it aside as foreign, `read_album` never read its TOC, so no disc ID was looked up - not locally (the
   local MusicBrainz copy answers disc IDs: mb_local), not online. It was neither "read but looked up
   only online" nor an ordering problem. Now a log that says "Gap handling : Left out" lists each
   track's pre-gap ("Pre-gap length h:mm:ss.hh"), and its TOC fits files each that track less the next
   pre-gap (the last whole), within two sectors (`_log_pregaps`, `_gaps_cut`, `_fit_lengths`). The fit
   stays exact: files shorter by other amounts, or a log that appends the gaps, are still another rip.
   The TOC (and its disc ID) is the log's, unchanged. Limits: English EAC logs only (the label and
   "Pre-gap length" are matched in English); the pre-gaps are remembered per TOC string for the
   process (a TOC some log said was ripped so, whose files fit the cut lengths exactly).
56. **A release found by its discs' lengths alone writes no pressing (SET-1, SET-2, IDX-1; owner,
   2026-12-11, the "go" on "pressings written from track lengths"; supersedes decision 43's one-holder
   "inferred" and its 2026-12-08 merge correction):** CD2 and CD3 were joined by SET-1 as discs 1-2 of
   MusicBrainz ef107a09 ("Enigma / The Complete Blue Note Sessions, 1952 - 1953", Birdland, IT, 2003) and
   written with its release ID, label, catalogue number, country, ASIN and 2003 date: the one-holder
   branch of `Engine._index_set` set pressing_tier "inferred" and kept every field (decision 43,
   corrected 2026-12-08 so a partial box would be filed). 1b item 4a and PRF-1 say lengths never select
   a pressing. Now every pick of the index by lengths that nothing of the copy proves - SET-1's joined
   album (one holder or several alike) and IDX-1 / SET-2's album by content - is written album only
   (`Engine._lengths_album_only` -> `_album_only(unproven)`): no release IDs, label, catalogue number,
   barcode, country, ASIN, pressing date (the album's first date instead) or media; disc and track
   numbers kept where every holder has one layout (the join itself - disc order and numbering - stays);
   TAGMENDER_PRESSING=original; the notes say "found by its discs' lengths alone (SET-1): the album's
   tags, no pressing's ... (PRF-1, ORG-1)". Kept as before: a holder the copy's disc IDs prove (REL-2
   proven), the pick your files' own release ID names, a pick your folder's barcode or catalogue number
   chooses (decision 48), and REL-2's code tie (your disc ID or folder number on several holders: the
   pick among them written in full as a guess, as REL-2 (2) says). Under the test hook
   TAGMENDER_TESTS_UNPROVEN_EXACT the old behaviour stays (fixtures written before PRF-1). Corrected after
   the second review (2026-12-11): (1) IDX-1's one holder whose media carry the copy's disc ID of every
   disc (a rip log's - also the log of a one-folder album, `_log_folder` - else the TOC its exact lengths
   give, as SET-1's one holder already checked) is not a pick by lengths: written in full as before
   0.9.85, with MusicBrainz busy too (the local index answers). Before this correction such an album was
   demoted to album only with a note saying no disc ID proved it - false. (2) A release ID TagMender's own
   earlier job wrote as its guess - the files carrying TAGMENDER_PRESSING=inferred (0.9.40's lengths-only
   pick, a tie-break's) or marked Partial "pressing guessed" - is not "the release your files name"
   (`_files_named`, for IDX-1 and SET-1): it was read back as the copy's own, so a second plan over 0.9.40's
   Great Sessions writes wrote Enigma in full again, the rip logs never weighed against it. What 0.9.40
   already wrote in the files (label, catalogue number, country) is not taken back by this plan (the
   album-only path keeps values it does not write): undoing job 20261210-212824-92f8 does. Filing is
   unchanged: an album-only album is organised as before (`plan.Planner`: only Partial is never filed),
   so one holder's join at or above organize_min_confidence is still filed as any tagged album (3.6,
   3.6b: a partial box into the box's folder), several alike stay capped below the floor (a guess, never
   filed unasked).
   **Amended after the third and fourth reviews (2026-12-11): decision 61.**
57. **Rip-log disc IDs are read before SET-1 joins by lengths, and refuse a join they contradict
   (SET-3) (owner's request, 2026-12-11; the rule's scope mine, open to the owner):** at the scan,
   before SET-1 accepts a hypothesis, each disc folder's own rip log (one log TOC in the folder or its
   sub-folders, fitting the disc's files: TOC-1 / TOC-6) gives its disc ID, looked up in the local
   release index (`_discs_log_ids`, `_disc_id_media`; no request). A disc whose ID the index finds on
   some medium, not on the hypothesis's medium where the disc would sit, refuses the hypothesis when
   that medium lists other disc IDs (another disc, TOC-3), or - the hypothesis of SET_DISCID_OWN_MAX (3)
   audio discs or fewer - when a release carrying the disc ID holds one audio disc (that album's own
   CD): two or three albums side by side are more often separate, as SET-1 already judged them. A
   disc ID no medium carries is unknown, never against; a big box whose discs are its albums' CDs (its
   media listing no disc IDs) keeps its join. Refused, the next hypothesis is tried and the folders keep
   the set their names gave (DSC-10). At plan time `_disc_ids` now takes a disc folder's fitting log TOC
   before the TOC rebuilt from lengths (REL-2's proof among holders, IDX-1), and a log disc ID the index
   does not know is asked of MusicBrainz (`Engine._log_disc_ids_online`, the look-up each album's own
   match makes, cached): attached to other releases only - none of the holders at its place - the join
   is refused. Also: SET-1's "the folders are named as its discs" (`_set_said`) no longer counts disc
   folders numbered otherwise than the release places them ("CD2 - Vol.1" and "CD3 - Vol.2" as discs 1
   and 2, their "CD1" beside them): a set's names, not this release's. With the real index (the RVG
   single CDs are standalone releases there), that alone refuses the Enigma join even without logs.
   Corrected after the second review (2026-12-11): IDX-1 (an album already one group - by its folder or,
   as after 0.9.40's write, by the "Enigma" disc 1 / disc 2 tags TagMender put on CD2 and CD3) applies the
   same rip-log disc ID check to the releases its lengths find (a refused release still counts as SET-2's
   rival). The `_set_said` folder-number check is replaced by SET-0's numbering (decision 60).
   **Amended after the third and fourth reviews (2026-12-11): decision 61.**
58. **A provider outage on a rip-log disc ID holds the join by lengths (OUT-4) (owner's request,
   2026-12-11):** when the copy's own rip-log disc ID is unknown to the local index and MusicBrainz does
   not answer for it (503/429, any outage), the disc ID could have proven other releases: SET-1's join by
   lengths is not written; each disc is planned alone (each its own look-up, OUT-1's note and retry
   schedule) and the set stays tied (SET-0, not filed). An outage is not evidence of no match. Only a
   rip log's TOC is asked so; a TOC rebuilt from the files' lengths (not certain to be the disc's) is not,
   so a box without logs is not held by every busy minute of MusicBrainz.
   **Amended after the third and fourth reviews (2026-12-11): decision 61.**
59. **A folder named as a set, its sub-folders its discs, is one album named after it (DSC-24) (owner's
   request, 2026-12-11; the rule mine, open to the owner):** "Miles Davis/Great Sessions" holds "CD1 -
   Birth Of The Cool", "CD2 - Vol.1", "CD3 - Vol.2" (and its scans "Great_Sessions_cd_0N_cover.jpg"). Each
   disc alone is proven its 2001 RVG single CD by its disc ID; DSC-10 (B) never searched for the set,
   because folders each matched for sure to a release of their own are a series' volumes, and a whole-set
   search was accepted only when proven exact. Now a set named by its folder (`_disc_set_named`: no music
   of its own, each part one disc folder "CDn - Title" / "Disc n", numbered 1 to k, the folder's own name
   a title, never its artist's folder - `_named_artist`) is searched for whole as its artist and its name
   (`_set_title` gives "Great Sessions"). Where every disc is already proven a release of its own, only
   when the set's name is there a second time - a scan or document named after it
   (`_scans_name_set`: "Great_Sessions_cd_01_cover.jpg") - so DSC-10's "a series of separate releases
   stays apart" (Drops (2001-2004)/Disc 1, Disc 2 beside a 2-CD pack of them) holds. The matcher's album
   only is taken in that one trial (no Partial, web or other fallback: `Engine._trial_album_only`), and
   accepted (`_named_set_pick`) when identified at the auto threshold, titled as the folder is named
   (`_own_title_is`), holding exactly k audio discs, each folder its disc at its number (`_discs_as`), no
   file carrying another tagger's IDs, and each disc's own proof its disc ID only (a barcode or catalogue
   number proves the album's own product: that disc stays its release - DSC-10's existing case), on a
   release of that one disc whose every track title the set's disc there has (the single CD the box
   holds). How disc IDs pointing at the single CDs meet a box found
   by name and track counts: a disc ID proves which pressed disc it is, not the product it came in
   (decision 43 C); the box's discs are those CDs (its tracks, titles and lengths those of each CD), so
   the disc IDs agree with the box but prove nothing of the box's own pressing (its barcode 094635276725
   is nowhere in the copy; Discogs lists no disc IDs, MusicBrainz lacks the box). So the album is the box,
   album only (PRF-1 / ORG-1): its title, artist, disc n of 3 by CDn, its tracks - no Discogs release ID,
   no MusicBrainz ID (none manufactured for the Discogs box), no label, catalogue number, barcode or
   country. A release of that name holding the discs in another order, or a disc proven of another set,
   is no such set: each disc keeps its own proven CD. DSC-11 ("2016 - Title/The Album" + "/The Story":
   "albums" shape), SET-0 and DSC-22 (titled) paths are unchanged.
   Not done: skipping cover OCR when every disc is proven by its TOC - not safe as asked: OCR starts
   before the disc ID answers arrive (`match_albums._process`, scans read alongside the searches), and
   the scans are where a box's own barcode would prove the set's pressing (exactly what keeps Great
   Sessions album only). Time of the 282 s plan (job 20261210-212305-a075, its "timing" line): Discogs
   72.4 s + back-off 30.7 s + queue 9.0 s (112 s, rate limits), OCR 72.1 s (the box's three LP-cover
   scans and covers, cached afterwards), MusicBrainz back-off 25.6 s + queue 14.4 s + 8.5 s (48.5 s,
   503s), web 26.8 s, fingerprint 0.9 s, other 21.5 s.
60. **Disc folders numbered as later discs than a release places them are their set's, not its discs
   (SET-0, DSC-24) (second review, 2026-12-11; the rule mine, open to the owner):** the first version only
   stopped "CD2 - Vol.1" and "CD3 - Vol.2" (beside "CD1") from counting as "named as the release's discs";
   where no disc of them was an album of its own in the index, SET-1 still joined them as discs 1 and 2 of
   Enigma, splitting the set and renumbering its discs (the release group, dates, release type, disc 1/2 of 2
   written; the reviewer's case; three tests had asserted that split). Now a release whose place for a
   numbered disc folder ("CDn", "Disc n", "CD n - Title"; counted among its audio discs, so a DVD before
   them moves nothing) is earlier than the folder's number is not taken - at SET-1's join (the next
   hypothesis tried, the folders keeping the set their names give) and at IDX-1 (one album of such
   folders). A later place is no contradiction: a box holding the set ("Middle/Disc 1", "/Disc 2" as a
   box's discs 2 and 3, SET-1 and SET-2 as before). Limit: a user's own "CD1", "CD2" for what are discs 3
   and 4 of a release is refused (left as before: unresolved or each disc alone), never written wrongly.
   **Amended after the third and fourth reviews (2026-12-11): decision 61.**

61. **Third and fourth reviews of decisions 55-60: TagMender's own guesses taken back, your files' IDs
   kept, MusicBrainz's disc IDs weighed (mine, 2026-12-11, open to the owner where marked):** commits 74a83c4
   and 1f87963; tests tests/test_v0985_box_r3.py, tests/test_v0985_box_r4.py. Each part amends the decision
   it names.

   *Third review:*

   **55 (TOC-6):** no change. The third review found nothing against the gaps-left-out fit.

   **56 (no pressing from lengths) - corrected after the third review (2026-12-11):**
   (3) *TagMender's own lengths guess is taken back, and its mark survives while its ID stays* (finding 1). The
   album-only plan flipped 0.9.40's TAGMENDER_PRESSING=inferred to "original" and left the release ID, label,
   catalogue number, country, barcode and ASIN 0.9.40 had written. The next plan then read that ID as "the
   release your files name" (`_files_named` trusted any marker but "inferred" and Partial "pressing guessed") and
   IDX-1 wrote it in full again. Now an album-only result by lengths (`_lengths_album_only`: SET-1, SET-2, IDX-1;
   also IDX-1's album-wide `_content_album_wide`) over files holding a release ID under TagMender's own guess mark
   (`_tagmender_guess`) takes back what TagMender's job wrote of that guess (`Engine._own_guess_taken_back`).
   It goes through TAG-3's existing history restore (`_restore_own`, the same path `_withdraw_own` uses), so each
   field goes back to its value before that job, or is removed where it was empty. Only what TagMender's job wrote
   and nobody changed since is taken back. A preserved or locked field stays. A field the album only writes itself
   (its date) stays. Nothing is taken back while a database is out, or while the guessed release cannot be read.
   While such an ID stays in a file (no job history shows what it held before: pruned, another computer, 0.9.40's
   job not recorded), the album-only plan keeps TAGMENDER_PRESSING=inferred (its pressing tier) instead of
   "original". The notes say "still marked inferred - never read as the release your files name". A second and a
   third plan change nothing.
   This supersedes the sentence "What 0.9.40 already wrote in the files (label, catalogue number, country) is not
   taken back by this plan ... undoing job 20261210-212824-92f8 does": the plan now takes it back where TagMender's
   job history has the files.
   One thing this does not cover: the owner's own layout, with 0.9.40's "Enigma" tags still on CD2/CD3. It is
   grouped by those tags and stays Unresolved: probed, unchanged from c2c8b32, stable over three applied runs.
   Undoing 0.9.40's job is still the way to DSC-24's "Great Sessions" there.
   (Mine, open to the owner: keeping the mark "inferred" on an album-only album while TagMender's guessed ID
   stays, rather than removing an ID whose earlier value no history shows.)
   (4) *A release your files name is kept by SET-1 as by IDX-1* (finding 3). SET-1 demoted to album only the one
   release the index found that the files' own release ID (another tagger's) names. Since c2c8b32 the album-only
   branch had no `named` guard; 5ae110c wrote it exact. Now the one release the lengths fit that the files name is
   written in full. The closest of several pressings alike that they name is written in full as a guess. Both
   follow IDX-1 and 5ae110c (TAG-2: another tagger's ID is a lead, never proof; review 2026-12-09). The notes say
   the files name it, never "nothing of your copy proves" (`_named_kept_words`, `_named_guess_words`).
   Under the test hook TAGMENDER_TESTS_UNPROVEN_EXACT, a named one holder is no longer marked "inferred", as
   IDX-1 never marked it.
   (5) *TagMender's guess mark on your files' own ID* (found while fixing (4); 3977d61's latent IDX-1 defect).
   IDX-1 writes the closest of pressings alike that the files name as a guess: Partial "pressing guessed",
   TAGMENDER_PRESSING=inferred (TIR-1). 3977d61's `_files_named` then read that mark as TagMender's own guess, so
   the second plan demoted the album to album only and the third wrote it in full again, and so on.
   Now `_files_named` still reads the ID as the files' own when TagMender's job history shows its own job put the
   "pressing guessed" mark on (in TAGMENDER_REASON, not there before, still as it left it) and never wrote the
   MusicBrainz release ID (`_your_id_under_own_guess`). Without such history the mark decides, as before:
   conservative, album only, then stable.
   (Mine, open to the owner.)
   (6) *ASIN goes back with the MusicBrainz release ID* (`_restore_own`). No database's facts list an ASIN, so
   TAG-3 could never attribute one to the losing pressing, and an ASIN TagMender wrote stayed behind every
   take-back. It now goes back when that MusicBrainz release ID is taken back, in every TAG-3 restore path.
   (Mine, open to the owner.)

   **57 (SET-3) - narrowed after the third review (2026-12-11; the rule mine, open to the owner)** (finding 5):
   the one-disc-release refusal broke ordinary sets once 3977d61 applied it at IDX-1:
   - A 2-CD deluxe in "CD1"/"CD2" whose CD 1 disc ID is on the 1-CD album, the deluxe's media listing no disc
     IDs, was left unresolved (b3c5795: album only).
   - The Great Sessions 3-CD box in the index, holding the three folders at discs 1-3 (single CDs carrying the
     disc IDs, the box none), was left unresolved.

   The rule is now (`_disc_ids_against(conn, h, media, ids, where)`): a release H of SET_DISCID_OWN_MAX (3) audio
   discs or fewer, holding the copy's discs by their lengths, is refused for its discs' own disc IDs only when both
   hold:
   (a) EVERY disc H holds has a rip-log disc ID that the local index finds on a release of one audio disc other than
   H, not on H's medium there. Each disc is proven a single CD of its own.
   (b) WHERE, the folder holding those discs, does not name H's title (`_names_release`). WHERE is SET-1's parent;
   at IDX-1 it is the one parent of the disc folders, else the album's folder. An artist's folder never counts as
   naming a self-titled release (`_artist_folder`).

   The TOC-3 branch is unchanged: a disc whose medium in H lists other disc IDs refuses H, whatever the rest.

   Why (a) and (b) separate the cases:
   - The deluxe fails (a): its CD 2 is no single's, so nothing proves the copy is two albums rather than the
     deluxe. Joined, album only.
   - The box fails (b): its folder is named as the box ("Great Sessions" holding "CD1".."CD3"). That is the one
     clue of the copy, other than lengths, that speaks for H. Joined, album only, titled as the box.
   - "Vol.1"/"Vol.2" (each proven its own CD), taken as discs 1-2 of the unrelated 2-CD "Enigma", meet both, even
     under a box-named parent ("Great Sessions (Box Set)"). Refused.
   - The real Great Sessions layout (CD1/CD2/CD3, logs, singles and Enigma in the index, the box only on
     Discogs): SET-0 refuses Enigma first, and SET-3 would also refuse it (CD2 and CD3 each a single, the
     parent not naming "Enigma"). DSC-24 still makes it one album "Great Sessions", album only.

   I did not use "the hypothesis holds every sibling disc folder in numbered order" as a clue for H. "CD1 -
   Vol.1"/"CD2 - Vol.2", each proven its own single CD, would then be joined as Enigma's discs 1-2 on lengths
   alone, though nothing names Enigma.
   Limits: a 2- or 3-CD set whose every disc is pressed as its album's single CD, in a folder not named as the
   set, stays each disc its own CD (as DSC-10 keeps a series' volumes apart). A set with only some discs logged is
   no longer refused by this rule: SET-1's other bars (alone / named / said) still apply.

   **58 (OUT-4) - extended after the third review (2026-12-11)** (finding 2): OUT-4 held only at SET-1's join
   (`_index_set`), not at IDX-1. Disc folders named as the release's discs ("CD1 - Vol.1", "CD2 - Vol.2") are one
   album, so IDX-1 decides. Their rip-log disc IDs were unknown locally, MusicBrainz answered 503, and IDX-1 joined
   them album-only as "Enigma" from lengths, its note saying "nothing of your copy (a disc ID...) proves which
   release it is" though the disc IDs were never checked.
   IDX-1 now asks MusicBrainz for a rip-log disc ID the index does not know, as SET-1 does
   (`Engine._log_disc_ids_online`, also for a one-folder album's own log: `_log_folder`). This happens only when
   nothing of the copy proves the pick (no carrier disc ID, no folder barcode or catalogue number), after IDX-1's
   other refusals.
   - Busy: no pick by lengths. The album stays as its own look-up left it (unresolved there, with OUT-1's retry),
     and its notes say "MusicBrainz did not answer for the disc ID of '<folder>' (its rip log), so it could not
     be checked - it may prove another release (OUT-4): not taken by its lengths now; looked up again (IDX-1)".
   - On other releases only (SET-3): not taken.

   The look-up's own wording no longer says "each disc planned alone", which is SET-1's consequence and not
   IDX-1's.
   `test_IDX1_PRF1_one_holder_carrying_no_disc_id_is_album_only` (second review) had MusicBrainz busy for the lone
   album's unknown rip-log disc ID: that is OUT-4's case. Its fixture now has MusicBrainz answer the look-up
   (knows none), and its expectation is unchanged: album only. The busy case is a new test,
   `test_OUT4_IDX1_one_holder_and_a_rip_log_disc_id_musicbrainz_could_not_check` (unresolved, OUT-4 note).

   **59 (DSC-24):** no change. Its tests pass, and finding 5(iv) is checked by them.

   **60 (SET-0 numbering) - corrected after the third review (2026-12-11; mine, open to the owner)** (finding 4):
   TagMender writes DISCNUMBER as the medium's position (MED-17) and names "Disc NN" from it. A 1 DVD + 2 CD
   release's CDs filed by TagMender in "Disc 02", "Disc 03" were refused as "numbered as disc 2, the release's
   disc 1": unresolved, though b3c5795 had them album only (5ae110c exact).
   `_numbered_against` now accepts a folder numbered as the release's medium position as well as its audio-disc
   ordinal (or any earlier number). It refuses only a number above both: "CD2 - Vol.1" and "CD3 - Vol.2" beside
   "CD1", taken as Enigma's discs 1 and 2, are still refused.
   Limit: a DVD-first release whose CD positions happen to equal a set's folder numbers ("CD2", "CD3" beside "CD1"
   against a 1 DVD + 2 CD release) is now taken.

   Tests that bite (finding 6): the two tests the review found passing with their rule off now each hold a second
   layout only their own rule refuses, inside the same method.
   - `test_SET3_disc_ids_of_single_cds_refuse_a_join_by_lengths`: "Vol.1"/"Vol.2" under "Great Sessions (Box Set)"
     (SET-1 joins any release there), each disc's log on its single CD.
   - `test_SET0_IDX1_disc_folders_tagmender_tagged_as_its_discs_are_not_that_release`: one folder whose discs come
     from 0.9.40's own disc tags, its inferred "Enigma" ID. No folder numbers there, so only `_files_named` holds it.

   Mutant harness (the reviewer's, adapted): scratchpad fix-r3/probe/test_mutants_r3.py writes
   fix-r3/probe/mutants-r3.txt. All 30 test-and-rule pairs fail as they should.

   ---

   *Fourth review:*

   **56 (no pressing from lengths) - corrected again after the fourth review (2026-12-11):**
   (7) *0.9.40's unmarked lengths pick is TagMender's own, not "the release your files name"* (certainty finding 1,
   blocker; old, not caused by 74a83c4). For a lone album whose one release in the index fits its lengths (no
   disc ID on it, MusicBrainz knowing the rip log's disc ID nowhere), 0.9.40 wrote that release in full with no
   TAGMENDER_PRESSING mark: "proven" by implication, TAGMENDER=Resolved. `_files_named` trusted any ID without
   TagMender's guess mark, so every later plan kept it exact. 74a83c4 also added a note saying "your files' release
   ID names it". That broke the owner's no-pressing-from-lengths rule for that whole class of albums already in a
   0.9.40 library.
   Now `_files_named` asks TagMender's job history first (`_tagmenders_own_id`):
   - An ID TagMender's own job wrote, still as it wrote it, is TagMender's pick when that job marked it a guess,
     or found it by the local release index (IDX-1: the job's identification "via" "index", now kept in the job
     history: `match_albums.tagmender_via`). The exceptions: the job recorded that you chose it ("pressing chosen
     by you", CHG-1) or that a code of your copy decided it (a disc ID, barcode, catalogue number, matrix, SID or
     label code: `_decided_by_copy`). Such a pick is never your files' ID. The album-only plan takes it back
     (TAG-3: as before that job; a value you wrote since stays) whether or not it was marked.
   - A search's pick TagMender wrote with no mark stays as before (its proof, often a barcode with no tie, is not
     recorded as "pressing chosen by"). Without the scoping, a plan with MusicBrainz searches busy could have
     demoted such a pick to album only and taken it back.
   - Without job history (pruned, another computer), the mark decides as before. 0.9.40's unmarked IDX-1 pick with
     no job history is still read as your files' (limit).
   (Mine, open to the owner: which recorded reasons count as "decided by your copy". Track lengths, a year, a
   country order and the original date do not.)
   (8) *An ID you put in place of TagMender's guess is yours* (teeth finding 3, minor). If the job history shows
   TagMender wrote ID X and the file now holds another ID Y, Y is yours (or another tagger's), whatever mark is
   left beside it. It is "the release your files name" (TAG-2: kept as they name it, inferred). TagMender's take-back
   no longer names Y as "TagMender's guess", and the release's tags (track IDs) follow Y.
   Limit: a later job of TagMender's that is missing from the history (pruned while an earlier one was kept) and
   wrote another ID would read as yours.
   (9) *Your field policy keeping the release ID keeps TagMender's guess mark* (teeth finding 1, blocker). Under a
   `preserve` or `lock` policy on `musicbrainz_albumid`, the take-back counted the release ID as taken back
   (`_restore_own` does not read policies), so the mark went to "original" while the plan kept the ID. The next
   plan read that ID as yours. SET-1 then wrote TagMender's lengths guess in full as "proven"; IDX-1 changed on
   every run.
   Now `_own_guess_taken_back` drops every field your policy preserves or locks from what it counts as taken back.
   The kept ID keeps TAGMENDER_PRESSING=inferred, and the note says "your field policy keeps musicbrainz_albumid".
   The other fields TagMender's job wrote (label, catalogue number, barcode, country, ASIN, track IDs) are taken
   back as before. Three applied plans: album only, the ID and its mark kept, nothing changed after the first.
   (10) *A release only your files' own ID names is "inferred", never "proven"* (teeth finding 2, major). This
   supersedes (4) above, "the one release the lengths fit that the files name is written in full", in one point:
   it is still written in full, but its pressing tier is now "inferred". That makes it Partial "pressing
   guessed" (TIR-1), never Resolved.
   - At SET-1 this restores 5ae110c (merge review 2026-12-08: "one release alone ... inferred, never 'proven'"). In
     74a83c4 a second plan rewrote 0.9.40's "inferred" mark as "proven".
   - At IDX-1 this changes what 0.9.40 did (no mark). Another tagger's ID is a lead, never proof (review
     2026-12-09; 1b 4a).
   - The next plan reads the ID as yours again: TagMender's job history shows its job put the mark beside an ID it
     never wrote (`_your_id_under_own_guess`). Plan after plan nothing changes.
   - Without job history, the mark makes the next plan read the ID as TagMender's guess: album only, the ID and its
     mark kept, stable.
   The guess reason the plan writes for this case still says "(the closest: nothing of your copy proves this
   pressing)", TIR-1's generic text, as 5ae110c's SET-1 did.
   This also supersedes the third review's sentence "Under the test hook TAGMENDER_TESTS_UNPROVEN_EXACT, a named
   one holder is no longer marked 'inferred', as IDX-1 never marked it": it is marked inferred, with or without the
   hook.
   (Mine, open to the owner: extending "inferred" to IDX-1's files-named release.)

   **57 (SET-3) - corrected after the fourth review (2026-12-11; mine, open to the owner)** (certainty finding 3,
   major, a regression of 74a83c4):
   - The problem: condition (b), "the folder holding the discs does not name H's title", was met by a self-titled
     release. "Miles Davis - Great Sessions" holding Vol.1 and Vol.2, each proven its own single CD, joined them as
     discs 1-2 of a 2-CD release titled "Miles Davis" (album only).
   - The rule now (`_folder_names_set`): a title that is its artist's name, or the artist part of "Artist -
     Album", is named only by the rest of the folder's name. One occurrence of it is the artist. So "Miles Davis -
     Great Sessions" names no "Miles Davis", and "Miles Davis - Miles Davis" does. An artist's folder
     (`_artist_folder`) never names a release, as before.
   - Limit: an album-first folder ("Great Sessions - Miles Davis") whose release's artist in the index is not
     Miles Davis still names a "Miles Davis" release.

   **58 (OUT-4) - corrected after the fourth review (2026-12-11)** (certainty finding 2, major):
   - The problem: MusicBrainz's answer for a rip-log disc ID the index does not list was only used to refuse. A
     release the answer put the disc IDs on was thrown away. The pick then went on by lengths and names, and the
     notes said "nothing of your copy proves" or "no disc ID of your copy proving another" though the engine held
     the answer.
   - The fix: `_log_disc_ids_online` now also returns the media MusicBrainz names. IDX-1 and SET-1 weigh them as
     the index's own disc IDs (`_disc_id_media(..., more)`, `_holders_ranked(..., more)`, REL-2):
     - the one holder carrying the disc ID of every disc is proven (exact, written in full);
     - among pressings alike, the one carrying them is proven when none of the others lists no disc ID there;
       otherwise it is the pick, written in full as a guess (TOC-3: another listing none is unknown, not another
       disc);
     - your files naming another of them (listing none) is still kept as they name it (review P5), and the note
       says where your disc ID is ("your copy's disc ID is on X, but Y lists no disc ID there ... so it proves
       neither");
     - a note says "your rip log's disc ID, which the release index does not list yet, is on MusicBrainz release X
       (asked of MusicBrainz now: REL-2)".
   - At IDX-1 the look-up is now made before the pick by your files' names and the album's other refusals, when
     the index (disc IDs, folder code) does not make the pick sure. It is the look-up the album's own match makes,
     cached. The refusal on its answer (busy: OUT-4; other releases only: SET-3) still applies at the same place
     as in 74a83c4.
   - Unchanged and open to the owner (certainty finding 5, minor): a lone album whose log's disc ID MusicBrainz
     does not answer for stays Unresolved with OUT-4's note. c2c8b32 wrote it album only. The third review's
     extension of OUT-4 to IDX-1 covers the one-disc album too.

   **PRF-1 / no job history (certainty finding 4, minor; mine, open to the owner, unchanged):** 0.9.40's inferred
   pick with no job history keeps its release ID, label, catalogue number and country in the files, marked
   "inferred", TAGMENDER=Partial, stable. Nothing shows what the files held before, so nothing is removed.

   **Tests that bite (teeth finding 4):** tests/test_v0985_box_r4.py `Gaps` adds tests for M10, M11 and M12 (the
   named guess's confidence cap and its DGL-1 `guessed=`), M14 (the album-wide take-back call), M17 (SET-1's own
   WHERE), M18 (IDX-1's named note) and M6 (the reason "still as it left it"). M13's artist-folder exception is
   tested by `test_SET3_an_artists_folder_never_names_a_self_titled_release`. Mutant results: the stream's report.
   Mutants of the fourth-review fix (scratchpad fix-r4/mutate.py, fix-r4/mutants.txt): all 25 killed, each in
   a copy of the worktree with its line changed, against box_r4, box_r3 and great_sessions. They cover:
   - the history branch;
   - `_decided_by_copy` (always false, always true);
   - the "yours if replaced" line;
   - the policy filter;
   - the self-titled strip and the artist-folder check;
   - the online media kept, merged and re-ranked (IDX-1, SET-1);
   - the carriers wording;
   - the inferred tier (IDX-1, SET-1);
   - the online notes (IDX-1, SET-1);
   - the via scope, and via recorded in the history;
   - the third review's survivors M6, M10, M11, M12, M14, M17 and M18.
   Not added: M2 (the "fields the album only writes itself" filter; only the date can differ, and only where the
   files had their own date before 0.9.40's job and the album's original year differs from the pressing's), M3
   and M4 (the outage / unreadable-release guards of the take-back: the IDX-1 pick that reaches it has already read
   that same release, so neither can be reached with a fixture without patching internals).

62. **TagMender's own guess never hides the set; a name spaced otherwise is the same name (DSC-24, DSC-10,
   NAM-17); what the real test counts (2026-12-12; the rules mine, open to the owner; the Radiohead ruling
   the owner's):** the real test of 2026-12-11 (seed 20261211, 30 random boxes and the owner's two) still
   planned "Miles Davis/Great Sessions" as three albums, though decision 59 makes it one.
   - **Cause, not MusicBrainz's outage:** 0.9.40's job had tagged "CD2 - Vol.1" and "CD3 - Vol.2" as discs 1
     and 2 of its guessed "Enigma" (TAGMENDER_PRESSING=inferred). `release_set_shape` read those disc numbers as
     evidence against the folders' numbers, gave "numbered" and not "discs", and the whole-set search (DSC-24)
     was never made. Decision 59's fixture had no disc tags, so its tests passed. Now a disc number counts
     against the folder's only where the file's release ID is not TagMender's own guess
     (`_files_own_ids`, on the tags as `_files_named` reads them, any format). Known limit: the check is who wrote
     the release ID, not the number, so a number of yours beside a guessed ID is set aside too; the set is still
     joined only as DSC-10 (B) and DSC-24 prove it, each folder its disc at its number.
   - **The guess is taken back there too (TAG-3; the independent review's finding):** the album-only write of a
     search (`Engine.identify`) marked the files TAGMENDER_PRESSING=original and left the guessed "Enigma" ID,
     label and catalogue number in them, so the next plan would read them as the release your files name. It
     now calls `_own_guess_taken_back`, as SET-1's and IDX-1's album-only writes do: what the job history shows
     is restored, else the mark stays inferred. This covers every album-only search result, not only sets.
   - **NAM-17:** "SF Jazz Collective" against MusicBrainz's "SFJazz Collective, Miguel Zenon, ..." scored 0.79 as
     an artist (0.86 against the bare name), for a space. The same letters in whole words, six at least, are the same name (1.0; 0.95 as the lead of a longer
     credit). Two different artists whose names differ by a space only ("Black Bird", "Blackbird") now pass the
     artist check too: their titles and tracks must still agree, as for two artists of one name.
   - **The barcode wins over the files' release ID (owner, 2026-12-12, confirming decision 46):** Radiohead's
     7-CD box names Discogs 2412294 in its files, its barcode 5099951722920 gives 1216703: "you have physical
     proof that that album is from that particular release". TagMender already wrote 1216703; no code changed.
   - **tools/real_test.py:** a folder your exclusion rules keep TagMender from ("[no vox]") is "excluded" and
     not counted; a release ID TagMender guessed itself is no ground truth.
   - **Measured (9c322f5 against a672529, 2026-12-12):** the 32 folders planned again, MusicBrainz often
     answering 503: 25 of 31 the right release as tagged (one folder excluded by the owner's rules), 23 of 31
     without the release IDs; 0 wrong albums as tagged, 0 splits, 0 wrong moves. The first run's 22 and 20 of 32
     are not a like-for-like baseline: the three gained as tagged are truths researched since (Radiohead,
     Azimuth, Unattended Luggage), not changed choices. "Great Sessions" is now one album, album only. Of the six not
     right: four have no release in their files to judge by (Columbia, Cairn, Forgotten Memories, Freedom Jazz
     Dance), one is unresolved (SF Jazz Collective's Stevie Wonder set), one is Great Sessions, its pressing not
     proven. Without the IDs it is still three albums, two of them counted wrong: the test takes the mark off
     but leaves the disc numbers the guess wrote. Open: a catalogue number only in a rip's ".info" text (Cairn) is not read.
     Generated boxes (--real --n 1000 --seed 11): no case differs. Mix, same settings: one case differs, the
     same release group, no longer held. Replay of 111 folders: 69 pass, 17 fail, 25 inconclusive in both, the same
     releases chosen; recordings are missing in many (misses above zero), so it shows no difference, not a pass.
   Tests: `DSC24_SetNamedByItsFolder` (the case's own tags, MusicBrainz answering and busy; the numbers without
   TagMender's mark), tests/test_v0986_own_guess_in_a_set.py (written and planned again, with and without job
   history; other formats), `test_NAM17_*`, tests/test_v0976_real_test.py. Mutants: the old gate and no gate at all
   are both killed.
63. **The AppImage build refuses an app with parts missing (packaging; mine, 2026-12-12, open to the owner):** two
   faults found building 0.9.41 on a desktop machine.
   - pip saw the builder's own packages (~/.local), took PySide6 there as installed and left it out: the window
     could not open. The build now sets PYTHONNOUSERSITE=1 and checks that every pinned package is in the AppImage.
     GitHub's build machines have no such packages, so the published ones were whole.
   - The trim of unused Qt parts removed Qt Quick and Qml, which Qt Multimedia's FFmpeg plugin links to, so the
     plugin could not load and the player never played: in the published 0.9.40 (checked) and any AppImage built by
     the same trim. What the plugin links to is now kept (6 MB more), and the build stops if any of it is missing.
   Checked on the built AppImage: its window opens, and its own Qt plays a FLAC. Test:
   tests/test_v0810_packaged_assets.py (the order of these steps; the checks themselves run in every build).
64. **A busy database is skipped for a while, the album decided from the other one (BRK-2; owner, 2026-12-13):**
   "I am open to switching to Discogs only if MB is busy... as a fall back since it's taking so long to tag",
   and the other way around, MusicBrainz preferred and Discogs refusing: "I'm open to going MusicBrainz only".
   - **Why:** the owner's Great Sessions look-up took 544 s, 355 s of them MusicBrainz (198 s waiting out
     retries, 109 s queued, 48 s answering), with 26 of every 30 MusicBrainz requests answered 503. Every request
     sat through its own ladder of retries (up to 6 tries, 3 to 15 s apart); the outage breaker (S6) skipped a
     host that did not answer, but never one that answered busy.
   - **What:** a database busy to 8 of its last 10 answers (MusicBrainz 503/429, Discogs 429; Discogs' 503
     stays an outage) opens the same breaker with kind "rate_limited": its uncached requests fail at once for
     BREAKER_S (5 minutes), then one trial; a busy trial opens it 5 minutes more, an answer closes it with its
     count started afresh. A request waiting out its retries stops when it opens. Saved and local answers still
     count.
   - **Policy unchanged:** a busy database is no verdict (OUT-1, HF-4, OUT-3): the preferred one busy, the album
     takes the other one's album tags only, never its pressing; the other one busy, the preferred one's release
     as found. The album says which database was busy and is looked up again (OUT-3, the watcher's
     provider_error schedule). What changes is how long that takes, not what is written.
   - **Supersedes** S6's "never after rate_limited" for these two hosts, and test_a_429_storm_never_trips_it's
     expectation (amended, citing this decision). MusicBrainz's usual shedding of a fifth never opens it.
   - **Independent review (2026-12-13):** no data-safety finding. A late busy answer could hold an open breaker
     open longer or change its kind: answers while it is open are no longer counted (test). Its concern that
     OUT-3's retry 30 s after a look-up would meet the breaker does not arise: the app and the watcher make an
     Engine, so an Http and its breaker, for each look-up (test). Hence a busy database is found again by each
     look-up's own requests (8 busy answers), not shared between a look-up and the watcher running beside it.
   Tests: tests/test_v0987_mb_busy_breaker.py (`BRK2_*`: the count, a retry stopped, the trial, late answers,
   a new look-up, the local data, Discogs' 429 and 5xx, three albums through the engine each way). Mutants: 7 of
   8 killed; the survivor (counting Discogs' 503 as busy) changes nothing, as a 503 ladder opens the outage
   breaker first.
65. **One CD split into two folders is one album of it (DSC-25; mine, 2026-12-13, open to the owner):** the owner,
   on Miles Davis "2009 - Legrand Jazz + Ascenseur Pour L'Echafaud" ("Disc Legrand Jazz" tracks 1-11, "Disc
   Ascenseur Pour L'Echafaud" tracks 12-21, one rip log of 21 tracks): "Why is it asking me various other
   choices? There is a single choice that is there in the covers."
   - **Why:** the Ascenseur half was proven to be the 2009 CD (Discogs 6390588) by its scans' barcode, tracks 1-11
     missing; the Legrand Jazz half was planned alone as the 1958 LP, Partial, and the app offered other releases
     for it. DSC-22 lets a proven release claim its sibling folders only as its other discs, and here both are the
     same disc.
   - **What:** in a set of two folders (DSC-22's "titled" shape), the folder matched for sure to a one-disc release,
     its match resting on its own copy (barcode, catalogue number or disc ID), holding one run of its tracks with
     the others all before or all after, claims the other folder when that folder holds exactly as many files as
     the tracks it lacks, the parent folder's name names the release, and the other folder names no other release
     (by another tagger's IDs, by its own match resting on its own copy, or by its tags' own codes or year), and
     unless its own copy proves the CD too, its files are the lacking tracks to the second. The two are read as the one disc and
     kept only when the whole is that release, exact, every track there and every length agreeing; else each
     folder is planned alone, as before. Never on lengths alone; never more than two folders.
   - **Unchanged:** the release tiers (1b 4a). The pressing is the one the copy's barcode proves; the other half
     is that pressing's own tracks, shown by the parent's name, the count and every length.
   - **Independent review (2026-12-13):** no wrong write found; one policy point, taken: the half without its own
     proof joined on the name, the count and lengths within the matcher's 3 s, so a rip of another pressing of the
     same album under a folder named as the CD could join. Now that half must be the lacking tracks to the second
     (TIGHT_S, by title, in order) and its tags must not show another release (_separate_releases: its own
     barcode, catalogue number or year) - unless its own copy proves the same CD too (both halves' scans: joined).
     A split numbered from 1 in each folder interleaves when read as one disc, fails the lengths and stays apart
     (missed, never wrong).
   Tests: tests/test_v0988_dsc25_split_disc.py (`DSC25_*`: the join either way round, both halves proven,
   idempotent, a parent not named so, a half proving another release, other lengths, lengths 2 s off, another
   year, another tagger's IDs, no copy proof, a track too many). Mutants: 9 of 10 killed; the survivor (the early
   file count) is covered by the whole's own track check after it.
66. **A busy MusicBrainz never stops Discogs' search of the scans' codes, nor Discogs' album tags (INV-2, BRK-3,
   WEB-6; mine, 2026-12-14, open to the owner):** the owner's job of 2026-12-14 left five Miles
   Davis albums under "Needs your decision" with pressings to choose from. Two of them ("Modern Jazz Giants",
   "Miles Davis And Horns" [Remastered Prestige]) are discs of the 14-CD box All Miles - The Prestige Albums
   (Discogs 2259979): their files carry the box's barcode, their scans the box's art with each disc's own code.
   MusicBrainz answered busy to most requests that day (BRK-2): the investigation's MusicBrainz search of the
   codes raised, ending it before Discogs was asked; an album's album-only tags, MusicBrainz busy, fell to a web
   shop's tags or the recordings' tier; a web credit's split, MusicBrainz busy, failed the whole look-up.
   - **What:** INV-2: MusicBrainz busy in the investigation is noted and Discogs asked (BAR-4 still records the
     failed search). BRK-3: MusicBrainz busy while
     an album's album-only tags are gathered - Discogs' album tags alone (it fell to the web or the recordings'
     tier: Early Minor, In Person at the Blackhawk). WEB-6: a web credit's split no longer fails the look-up
     when MusicBrainz is busy.
   - **Unchanged:** the release tiers (1b 4a); a box's disc is still that disc of the release the barcode proves,
     its tracks by count, title and lengths.
   - **Tried and withdrawn the same day - BOX-6** (`_box_disc` taking LEN-1's sleeve times, Discogs listing the
     box's lengths up to 4 s short): it made the box a rival as good as the one-disc LP, so with MusicBrainz busy
     BRK-3 refused Discogs' album tags and the album fell to a web shop's tags. It needs the box to win on the
     files' own barcode first (below).
   - **Not fixed here:** a box whose listing swaps two lengths ("Horns": Blue Room and its alternate take) or has a
     typo (The New Miles Davis Quintet: two tracks 37 and 44 s off) is still not recognised as the disc. The box's
     scans in every disc folder print the other discs' own codes (Discogs lists them as "Other, Disc N"), read
     as a barcode against the box; and the files' own barcode tag (the box's, 600753217566) does not yet make
     the box win over the one-disc LP: Modern Jazz Giants stays album-only (ORG-1) - open. Double Image (a
     download whose UPC is on no database) is album-only by 1b 4a.
   Tests: tests/test_v0989_inv_mb_busy.py (`INV2_*`, `WEB6_*`), tests/test_partial.py (`BRK3_*`).
   - **Independent review (2026-12-14):** no wrong write. Taken: a MusicBrainz candidate better than every Discogs
     one by the auto margin is the matcher's own album, so BRK-3 does not decide without it
     (`BRK3_a_musicbrainz_album_clearly_better_*`); the engine copy BRK-3 uses starts with empty band memos, so
     nothing computed without MusicBrainz is kept for other albums; the rival test asserts the refusal itself.
67. **The All Miles box's discs, the Blackhawk box, the set check's speed, six look-ups (REL-3, TRK-14, BOX-6,
   BOX-7, BAR-20, WEB-7, SPD-18, LKP-3; mine, 2026-12-14, open to the owner; LKP-3 the owner's):** the owner asked
   to investigate and fix every issue left open by decision 66, and to look up more than three albums at once.
   - **All Miles - The Prestige Albums (Discogs 2259979), its discs in folders of their own ("[Remastered
     Prestige]"):** the files carry the box's barcode (600753217566) or none; every folder's scans are the box's
     art, printing each disc's own code (Discogs "Other: Disc N"). Four things kept the box's disc from being
     written: (1) Discogs lists the lengths off the sleeve, up to 4 s short (BOX-6, adopted again); (2) a one-disc
     LP scoring higher on the folder's year alone held the barcode-proven box back as "likely another pressing"
     (REL-3: of the pressings within the margin, the one your barcode is on leads - 1b 4a's first tier; the audio
     not being whole CD sectors and the replica sleeves' "Made in U.S.A." do not outweigh it, BAR-1); (3) the scans'
     per-disc codes were read as barcodes on no release (BAR-20: two or more of a box's disc codes on your copy
     are that box's codes; one alone is not, a single CD may carry it); (4) DSC-12a swapped a disc the scans prove
     for a one-disc release of its album by lengths alone (a 1973 Japanese LP for Collectors' Items): the pick your
     copy's barcode proves now counts as "the files say the box". Horns' listing swaps two takes' lengths: your
     barcode and every title in order name the disc (BOX-7). DSC-12a's own-album pick no longer says "the release
     you chose" - nobody chose it.
   - **In Person Friday And Saturday Nights At The Blackhawk, Complete (4CD, C4K 87106, Discogs 24753143):** the
     files (29) are the box; the 13-track Friday 2CD (C2K 87097) shares the scans' barcode and its catalogue number is
     printed on them, so it held the box back and then won the country-order tie. A release of fewer tracks than the
     files ties nothing with one holding them all (TRK-14).
   - **Speed (SPD-18):** planning waited about 6 minutes after identification on an artist folder of 127 albums on
     the network share: SET-0's check read every file's tags, then its header, one at a time, twice. Now once,
     sixteen at a time: 117 s against 370 s (warm) and 422 s (cold), the same ties.
   - **WEB-7:** a shop's credit naming an artist twice is written with each name once.
   - **LKP-3 (owner):** LOOKUP_WORKERS 3 -> 6.
   - **Unchanged:** the release tiers (1b 4a); a pressing is never written from lengths alone; another tagger's
     barcode proves nothing.
   - **Still open:** The New Miles Davis Quintet [Remastered Prestige]: no barcode in its files, and its second and
     third tracks are in the other order from Discogs' disc 10 - not matched to the box.
   - **Independent review (2026-12-14):** no wrong write in these cases; four points, all taken: TRK-14 keeps a
     shorter release carrying a code of yours none of the releases holding every file carries (a 13-track CD your
     barcode proves, two bonus files beside it, never lost to a 15-track deluxe); BAR-20 counts only codes read off
     your scans, never tags or folder names; the remembered track order is keyed by inode and change time too (a
     retag keeping size and times); the parallel reads keep the scan's remembered tags (contextvars).
   Tests: tests/test_v0989_inv_mb_busy.py (`REL3_*`, `TRK14_*`, `BOX6_*`, `BOX7_*`, `BAR20_*`, `WEB7_*`),
   tests/test_v0969_box_safety.py (`SPD18_*`).
68. **A fixed scoreboard is the finish line; progress is no longer judged album by album (owner, 2026-12-15):**
   the history review (891 commits in 41 days; the generated gate flat at mix 93.0 % from decision 26 to 66
   while boxes fell 87.1 -> 85.4 %; each real test a new random pick; about one commit in five fixing a fix
   of the days before) showed no comparable measure of "tags my library correctly". `tools/scoreboard.py`
   scores one FIXED case set - the generated benchmark at the gate's settings (mix n=1000, boxes n=500,
   soundboards n=100, seed 11, --real) and the owner's real folders with their expected release
   (real_test's truth corrections, researched where the files name none), pressing tier, key tags and
   destination where given - plans only, the library read through skeleton copies. Each run is saved with
   its commit and compared with the previous one: a case that passed and fails now is a regression (exit 1).
   A folder with no known answer counts as not passing. The cases live outside the repository
   (~/.local/share/tagmender/benchmark/scoreboard/cases.json). "Done" for 1.0: 99 % on both parts (the
   owner, 2026-12-15). A change that can alter an album's result is judged by this score before and after.
   Tests: tests/test_scoreboard.py.
