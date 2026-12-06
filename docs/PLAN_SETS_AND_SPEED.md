# Plan: recognise box sets and multi-disc releases by content; make Discogs recognition fast

Status: proposal, 2026-12-06. Covers TagMender (TM) and the Discogs Enrichment Picard plugin.

## 1. What is wrong today

### Box sets (TM, and the plugin through the vendored code)
TM matches each folder alone, then tries to join sibling folders into one set using rules about
their **names and layout**. A box that breaks any of those rules is matched disc by disc, and a
disc proven to belong to a bigger release is filed out of its box on its own.

Real failures, all Miles Davis, 2026-12-05/06:

| Folder | Layout | Why it failed |
|---|---|---|
| 2013 - The Original Mono Recordings | 9 album folders "(1956) Miles Davis - 'Round About Midnight", no disc numbers | names not numbered; more than 8 folders; 3 discs filed out alone |
| TheCompleteColumbiaAlbumCollection | 52 album folders "NN - Title (year)", 18 of them with Disc 1/Disc 2 inside = 70 discs | run-together name not seen as a box; disc folders one level deeper split the scan; 52 > 40 cap; rules assume one folder = one disc; each album matched to a different release |
| 2015 - The Prestige 10-Inch LP Collection, Vol.II | Disc 1-5, vinyl rip | MB only has the 11-LP *Complete* set; Vol. II is exactly its discs 6-10; no rule accepts a slice in the middle; vinyl has no disc IDs; 246 s of OCR; MB busy |
| 2014 - The Prestige ... Vol. I | Disc 1-5, vinyl | exactly discs 1-5 of the same Complete set; same outcome |

Failure classes (from the code review; engine.py line refs in the review notes):
1. Albums with Disc N folders inside a box (blocked at five places; one folder = one disc everywhere).
2. Run-together / no-year / CamelCase names (`says_box`, `_ALBUM_FOLDER_NAME`, `_names_release`).
3. More than 8 folders (most paths) or 40 (disc-ID path), including the watcher's path.
4. Partial sets and slices (discs 6-10 of 11; discs 3, 7, 22 of 70).
5. Bonus / DVD / extra-disc mismatch.
6. Same audio on several releases (original album, 5-CD Original Album Classics, 70-CD box): each
   folder picks on its own; nothing intersects across siblings except the capped disc-ID rule.
7. Folder order differs from the release's disc order.
8. Untagged or partly tagged siblings, Various Artists boxes, an artist-named parent.
9. Discs without rip logs (cue only, vinyl, web): the disc-ID rule is unavailable.
10. Boxes inside boxes (Box/Vol 1/CD1).
11. No safeguard: a disc proven for a bigger release is moved out of its box alone
    (plan.py `_lone_discs` / `root_to`; engine `_alone_discs`, `_disc_not_box`).

Why rules on names cannot be patched to completion: every box breaks a different rule, and the
caps exist only because each extra disc costs web requests at 1 per second.

### Plugin speed (measured from discogs_enrichment.log, 227 albums, 2-5 Dec)
- Per album, load to verdict: median 126 s, p90 537 s, worst 779 s. Most of that is **queue**:
  one serial worker, first come first served; Sketches of Spain waited 10 min, then took 100 s.
- Worker time: OCR 52-77 %. The second "harder" OCR pass ran 42 times and changed 0 verdicts.
- Discogs: 8-10 requests per album (p90 18). ~80 % of request time is Picard's 1-per-second
  spacing, not the network. About half of all requests repeat an earlier session's (the cache is
  in memory, cleared at 256 entries and at every restart).
- With "Discogs preferred", nothing appears on an album until its turn, even when MusicBrainz
  already links the Discogs release (104 of 227 albums).
- TM has the same OCR cost (Prestige Vol. II: 419 s, of which OCR 246 s, MB busy waits 103 s), and
  TM and the plugin read the same scans twice, into two different caches.

### Three products, three ways of finding the release
| | TagMender | Discogs Enrichment (Picard) | CoverUp (Picard) |
|---|---|---|---|
| Finds the release by | engine.py + match_core (bottom-up, name rules for sets) | Picard's MB match, then vendored TM decide + its own Discogs search | Picard's MB match; Discogs via MB link; own matching/ |
| HTTP / pacing | own client, 1.1 s per host, shared pace file | Picard's queue, 1 per s per host | own net.py |
| Cache | sqlite http_cache, ocr_cache | Discogs in memory (lost at restart), own ocr.sqlite | own |
| OCR of scans | yes | yes (twice: second pass) | no |

The same Discogs release is searched, fetched and scans read up to three times by three codes.

## 2. Target architecture: one identity core, three shells
One shared, vendored package (`tm_core`: TM is its home, the plugins vendor it as today's tm_*):
1. **Evidence** - read a folder tree once: discs, track counts, lengths, tags, logs/cue TOCs,
   scans' codes (OCR, cached once for all three).
2. **Release index** - local sqlite from the MusicBrainz (and later Discogs) dumps: every medium's
   track count and lengths, disc IDs, barcodes, catnos, Discogs links.
3. **Identity** - content first: the release(s) that hold the folder tree's discs (whole, slice,
   or none), then the pressing (scans, codes) - one decision code for all three.
4. **Net** - one HTTP layer: persistent cache (sqlite, TTL, LRU), per-site pacing at each site's own
   limit, busy = no verdict (OUT-3).
5. **Trace** - every decision writes a compact record (evidence, candidates, verdict, why) to the
   case store (section 6).
The shells keep only what is theirs: TM (files, plans, jobs, watcher, GUI), Discogs Enrichment
(Picard tags), CoverUp (pictures). CoverUp takes the release identity from the core instead of
its own matching, and pictures from the same cached release pages.

## 2b. Principles
1. **Content decides, names only break ties.** Disc count, per-disc track counts, track lengths,
   disc IDs, fingerprints. These do not depend on how a folder was named.
2. **Never split what is not proven whole.** A disc of a bigger release is held where it is.
3. **One decision code.** TM decides; the plugin vendors it (tools/vendor_tagmender.py).
4. **Measured, not guessed.** A fixed benchmark from the user's library; every change is scored on it.
5. **No hidden long work.** Building the index is an explicit, visible action; look-ups only read it.
   Without the index everything works as today.

## 3. The plan

### Phase 0 - stop the damage and the obvious waste (first)
TM
- **Safeguard (new rule SET-0):** a disc matched to a release with more discs than are proven, whose
  folder has sibling music folders, is never moved: it is held Unresolved ("part of a set not proven
  whole"). Engine: `_alone_discs`, `_disc_not_box`, `identify_all`; plan level as a last line:
  `Planner._album` op chain, `root_to`, `_join_home`. Applies to the watcher too.
- Release the already-written titled-box rule (renumber: DSC-21 is taken; use DSC-22) and TRK-12
  ("(aka ...)" titles).
- `says_box`: read run-together names word by word (TheCompleteColumbiaAlbumCollection,
  The_Complete..., The.Complete...).

Plugin
- Gate the second OCR pass: run it only when the first pass found no codes at all (0 of 42 changes).
- Persistent Discogs cache: sqlite next to ocr.sqlite, LRU, release/master pages 30 days,
  searches/versions 1-7 days; honours "use cache" and "Clear cache".
- Read each folder once per album (pass the copy worker's results into the main job).
- Log MusicBrainz requests and per-stage times (the unmeasured ~16 %).

Both
- **One OCR cache for both** (same key: file path + size + mtime + engine settings), so a scan read by
  TM is never read again by the plugin, and the reverse.

### Phase 1 - the benchmark
- Label the library's sets once: folder -> release (MB and/or Discogs), disc numbers, or "not a set".
  Start: Mono box, Columbia box, Prestige Vol. I/II, Directions, Silent Way, Jack Johnson, Bitches
  Brew, Just Squeeze Me, On the Corner, plus folders from the census (folders holding 3+ music
  folders; scan running) - the user confirms a proposed list.
- Two levels: (a) offline shape check (tools/perf_check.py --scan, no network);
  (b) full decisions replayed from TM's http_cache (a replay FakeHttp, new), so runs are offline,
  fast and repeatable.
- Score: sets recognised whole, discs numbered right, discs wrongly moved (must be 0), time.

### Phase 2 - the local release index (TM builds it, both read it)
Source: the MusicBrainz core dump (`mbdump.tar.bz2`, 7 GB, CC0, twice a week). Streamed, never
imported into Postgres; only these tables: release, medium, track (length), cdtoc, medium_cdtoc,
release_label, release_group, medium_format, l_release_url/url/link (Discogs links).
- Contents: every medium of every release: release, position, format, track count, lengths packed;
  plus barcode, catalogue numbers, release group, Discogs release ID, disc IDs.
- Size (estimate): multi-disc releases only (~325k releases, ~0.9M media) 80-150 MB; all media
  1-1.5 GB. Start with multi-disc + every medium's (track count, length vector) without titles.
- Discogs dump (10.6 GB monthly, CC0) as a second stage: only releases with quantity >= 2 or "Box
  Set"; disc numbers parsed from positions ("1-3", "CD2-5"). Needed for releases MB lacks (the
  Prestige volumes are likely such).
- Build: an explicit "Build release index" action in TM (Preferences), with progress, cancellable,
  refreshed when the user asks or on a schedule they choose. Location readable by Picard's flatpak
  (to verify: the plugin's sandbox has home access).
- Online look-ups stay for everything after identification (one release fetch).

### Phase 3 - content-first set identification (new rule family SET-*)
1. Candidate tree: any folder with 2+ music sub-trees, whatever its name (depth up to 3). Discs =
   leaf music folders in natural order; an album's Disc 1/Disc 2 count as two discs.
2. Each disc's key: track count + lengths (plus its disc ID when a log/cue gives one).
3. Index query per disc: media with the same track count whose lengths agree within tolerance
   (per track +-2 s, like MB's fuzzy TOC but local and on every format, vinyl included).
4. **Intersect** candidate releases across the sibling discs; keep releases holding all of them in
   an order-consistent mapping. Results:
   - whole release fits -> one album; disc numbers from the release (Columbia: 70 of 70; Mono: 9 of 9).
   - a contiguous slice fits (Prestige Vol. II = discs 6-10 of 11) -> look for a release that is
     exactly the slice (in MB or Discogs index); if found, that; if not, policy decision (see 5).
   - discs fit several releases equally -> names, barcode, catno, scans break the tie; else held.
   - nothing fits -> today's rules (fallback), with the SET-0 safeguard.
5. Then one online fetch of the chosen release for full metadata; Discogs via its MB link or index.
6. No caps: the cost is local. Track titles and AcoustID confirm, never decide alone.
7. The old name rules (DSC-10/11/14/21/22) stay as fallback while the benchmark shows where the new
   path wins; retire them rule by rule when it does.

### Phase 4 - plugin speed, part 2
- **Identify first, prove the pressing after:** with the index, the release (and its Discogs
  link) is known in milliseconds; show those album-wide tags at once, marked pressing unproven
  (as PRF-1 does), then let the OCR/scans pass prove or change the pressing. Scans stay first for
  the pressing ("tag without intervention"), but no longer block the album's identity.
  Needs the user's OK for "Discogs preferred" (early tags from the linked release).
- Discogs pacing to Discogs' own limit: 60 per minute, burst allowed, read
  X-Discogs-Ratelimit-Remaining, back off on 429 (Picard's per-host minimum delay ~250 ms).
- Optional, measured live first: fetch the next queued album's Discogs pages while the current one
  is in OCR (network only, one album ahead, no MB requests). Not more worker threads (0.17.31).
- Smarter fetch order in tm_readers.discogs_search (coded results first, stop early): in TM, then
  re-vendored; benchmark first.

### Phase 5 - plugin parity for sets
- The plugin vendors the SET-* code and reads the same index: a Picard cluster from a box folder is
  shown as "disc 6-10 of The Complete Prestige 10-Inch LP Collection", same decision as TM.

## 4. Decisions (made 2026-12-06; the user left architecture and solution to me)
1. **Data:** the MusicBrainz core dump (CC0) is downloaded to ~/.local/share/tagmender/dumps/;
   the index is built to ~/.local/share/tagmender/release_index.sqlite (Picard's flatpak reads
   the home folder). The Discogs dump (stage 2) after the MusicBrainz path is measured.
2. **Slices** (a box that is exactly part of a bigger release, no release of its own found in
   either index): held, with the slice named in its reason ("discs 6-10 of ..."). Accuracy before
   coverage: a wrong release identity is never written.
3. **Early tags with "Discogs preferred":** yes - the MB-linked Discogs release's album-wide tags
   are shown at once, marked unproven (PRF-1), and replaced by the final decision.
4. **No local MusicBrainz server** (musicbrainz-docker): too heavy for what is needed.
5. **Benchmark cases live outside the repository** (they name the user's folders):
   ~/.local/share/tagmender/benchmark/cases.json; tools/benchmark.py scores them read-only.

## 5. Learning from every failure (the improvement loop)
1. **Capture, automatically.** Every album that is not proven and applied by itself - Unresolved,
   review, held, partly matched, cancelled - and every correction by the user (manual match in TM,
   another release chosen in Picard, an Undo, a folder moved by hand like Directions) writes a case:
   the folder skeleton (names, tags, track lengths, TOCs, scan codes - no audio), the candidates,
   the verdict and its reasons, the time per stage. Stored locally (`cases.sqlite`), shared by the
   three products.
2. **Label once.** A correction is its own label. Other cases wait in a "needs your answer" list,
   grouped by class with examples; the user answers a class once (a policy), not album by album.
3. **Classify by cause, not by album.** Each case carries a failure class (sections 1 and 3);
   a ledger (`docs/FAILURE_LEDGER.md`) lists class, examples, rule, status, score.
4. **Grow the benchmark.** Every labelled case becomes a replayable fixture (skeleton + cached
   answers). A fix starts with failing cases of its class; it ships only if the whole benchmark
   does not get worse (wrong moves must stay 0).
5. **Measure the same numbers every release:** auto-applied and right (precision, target >= 99.5 %),
   auto-applied share (coverage), wrong moves (0), held for you, time to first tags (p50/p90), time
   to final tags. Thresholds (the 90 % confidence) are set from these numbers, not by feel.
6. **Weekly review** (or when the user asks): the case store grouped by class, biggest class first;
   that is the next fix.

## 5b. Scorecard (every release; tools/scorecard.py for cost and rework)
| Dimension | Weight | Measure | Target ("done") |
|---|---|---|---|
| Accuracy | 40 | benchmark: auto-applied and right / auto-applied | >= 99.5 %, wrong moves 0 |
| Coverage | 20 | benchmark: share applied without you | >= 90 % (rest held, never wrong) |
| Speed | 20 | time to first tags p50/p90; time to final tags | first < 10 s / 30 s; final < 60 s / 180 s |
| Stability | 10 | regressions you report per week; reverts | 0 |
| Efficiency | 10 | token cost per release; rework share (code redone within 4 weeks) | rework < 5 % |
Readiness = weighted share of targets met. Baseline 2026-12-06: $2,312 tokens since 2026-11-08
(API list prices), 492 TM commits / ~40 releases, plugin 74 releases, 6,060 TM lines redone
(14.4 % of new code; rework floor $333). Accuracy and coverage: not measurable until the benchmark
exists (phase 1).

## 6. Order and checks
Phase 0 -> 1 -> 2 -> 3 -> 4 -> 5. Each release: benchmark score, full test suite, independent
review, live measurement (Picard responsiveness for the plugin), tag vX.Y.Z.
