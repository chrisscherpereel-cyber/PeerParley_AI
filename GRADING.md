# How PeerParley grades — every algorithm explained

All grading lives in `peerparley/grading.py` (`compute`). Defaults are chosen so an
instructor can grade without changing anything. Every input below is optional: with
only the $100 allocation and comments (e.g. a plain Qualtrics export) the engine
still works — the rating/ranking fields are simply left blank.

## Notation
- **n** — team size.
- **received** — the dollars a student was given by *each* teammate.
- **received_avg** — the mean of those.
- **team_avg** — the mean of every member's `received_avg` on that team.
- **team_score** — the grade the team starts at (default **100**).

## 1. Pay grade — the core signal
```
pay_grade = received_avg / team_avg          # 100% = exactly the team average
```
Above 100% → teammates valued this student more than average; below → less. Because
it is measured against the team's **own** average, self-allocations or blank answers
can never push a whole team below 100%.

## Peer-adjustment methods (choose one on the *Grading rules* tab)

Every method produces a **normalized peer factor** — a student's peer score ÷ the
team average, so **1.0 (100%) = average**. The grade adjustment then applies the
same way (§2). These are the established, research-validated approaches; they
differ only in *which* peer signal is used.

| Method | Peer signal used | Basis in the literature |
|---|---|---|
| **Points shared** *(default)* | the $100 allocation | WebPA normalized weighting factor (Loughborough; Loddington & Pond et al., 2009) and the CATME/autorating factor (Ohland et al., 2012) — both = individual score ÷ team average. |
| **Rating factor** | mean of the four 1–7 statements | CATME "adjustment factor" computed from Likert competency ratings (Ohland et al., 2012); Likert ratings are often more reliable than a forced dollar split. |
| **Forced-ranking tiers** | High / Adequate / Low ranking | Rank/tier methods, robust to differences in how strictly individuals rate. |
| **Combined** | average of points + ratings | Triangulating two independent signals reduces the influence of any single noisy one. |

**The weighting fraction.** All methods feed the same formula, which is
algebraically the WebPA/SPARK weighting: `individual = group × [(1 − w) + w ×
factor]`, where **w is the sensitivity B**. So B directly limits how much peers
can move the grade (SPARK: Freeman & McKenzie, 2002).

**Correct for rater leniency (optional).** Ticking this z-scores each evaluator's
allocations before comparing students, removing systematic easy-grader /
hard-grader effects — a standard reliability improvement for peer assessment.
Applies to the points and combined methods.

**All are optional and degrade gracefully:** if a method's signal wasn't
collected (e.g. no ratings on a plain allocation export), the engine falls back to
the points allocation automatically.

## 2. Grade adjustment (the ± %)
```
multiplier      = 1 + B · (peer_factor − 1)           # clamped to the caps
                  (1 + B · A · Q · (peer_factor − 1)  # only if "Soften … weak" is on)
individual      = team_score · multiplier
grade_Δ (signed_pct) = individual − team_score        # rounded to your step
```
- **Direction is guaranteed:** `peer_factor > 1` → **bonus (+)**, `< 1` →
  **deduction (−)**, `= 1` → **0**.
- **Order is guaranteed (2.22.0):** within a team, a student with a lower peer
  factor never gets a better grade than a teammate with a higher one. That was
  not true while A and Q were applied: both are per-student, and students who
  contribute little tend to get short comments ("did little"), so their Q — and
  their deduction — shrank most. Measured: a student given 40% less than the
  team average lost 2%, a teammate given 5% less lost 5%. A and Q are now
  **reported, not applied**, unless *Soften adjustments when the evidence is
  weak* is switched on under Advanced options (then any student left out of
  order is flagged).
- **B (sensitivity, default 0.75)** — how strongly peer input moves the grade.
- **caps** — the bonus and the deduction are capped separately: *Maximum
  increase* defaults to **0%** (nobody rises above the team score) and *Maximum
  decrease* to **50%**.
- **rounding (default 5% steps, to the nearest)** — set **separately for
  deductions and for increases** (2.23.0), each with its own step (1% or 5%)
  and direction (nearest, up = toward the higher grade, down = toward the
  lower). The rounded figure is the grade: −2% becomes no change, −3% becomes
  −5%, −8% becomes −10%. A rule only rounds within its own side of zero, so an
  increase never rounds into a deduction or the other way round.

These defaults are from 2.21.0–2.23.0 (sensitivity 0.75 since 2.23.0). Before them they were B 0.5, a 5% bonus
cap, 1% steps to the nearest, and quality scoring.

*Example:* team average $40; a student averaging $70 received → pay grade 175% → a
bonus; one averaging $20 → 50% → a deduction; one at $40 → 100% → no change.

## 3. Agreement weight A (evaluator consensus)
```
spread_i   = SD(received_i) / expected_share        # expected_share = 100/(n−1)
reference  = median(spread) over the whole section  # ≥ 0.05; 0.15 if too small
excess     = spread_i / reference − 1
A          = 1.00                       when excess ≤ 0
             0.50 … 1.00, linearly,     as excess runs 0 → 1.5
             0.50                       at or beyond that
```
If a student's evaluators **disagree with each other more than evaluators in this
section usually do**, the signal is noisier, so their adjustment is softened.
`A = 1` with fewer than two data points.

**Changed in 2.15.0, and it moves grades.** A used to be four fixed bands —
1.00 / 0.75 / 0.50 / 0.25 cut at 10%, 20% and 30% of an even share — and two
things were wrong with that. Forty students could only ever land on four values,
and because A multiplies the adjustment, the multiplier, individual score and
grade change inherited the same coarseness. Worse, the cuts measured spread
against a *scale* rather than against normal: four teammates splitting $100 and
differing by five dollars is ordinary disagreement, but it put the student past
the 20% cut, and a section with normal rater noise came out at A = 0.25 almost
across the board — which, stacked with sensitivity and Q and then rounded, took
every grade change to zero. Measuring against the section's own median spread is
what makes A mean "your raters agreed less than is usual *here*". The floor is
0.50 rather than 0.25 because A is one of three factors already shrinking the
adjustment.

A is therefore **relative**: one student's A depends on how the rest of the
section was rated, in the same way the peer factor already depends on the team
average. The number is shown in the results table and on the summary PDF.

## 4. Comment support Q (do the words back up the dollars?)
From `comments.py`, a 0–1 score for the comments *written about* a student, based on
word count ≥ 25, characters ≥ 150, ≥ 2 sentences, unique-word ratio ≥ 0.45, ≥ 2
contribution keywords, with penalties for repetition and copy-paste across
teammates. **With no comments, Q is neutral (1.0)** so the adjustment isn't
dampened for a reason outside the student's control.

## 5. Feedback points (response quality)
Points for the feedback a student **wrote** about their teammates (default
max **10** — the instructor sets the number, and every method scores out of
it), separate from the grade adjustment. Three methods, chosen from the
dropdown on the *Grading rules* tab:

- **Quality** — the same comment scorer, applied to what the
  student wrote: `points = round(Q_author × max_points)`, averaged over every
  teammate they were asked about.
- **Rough** *(default)* — four tiers, scaled to the maximum (exactly these at 10):

  | points | when |
  |---|---|
  | **0** | no submission |
  | **5** | submitted, but under 5 words per teammate **and** about the same numbers for everyone (the $100 within 15% of an even share, average ratings within half a point, the same ranking) |
  | **7** | some feedback — more writing than that, or numbers that clearly told teammates apart — but not constructive |
  | **10** | constructive: a specific, substantive comment (comment score ≥ 0.6) for at least half of their teammates |

  At other maximums the tiers are 0 / 50% / 70% / 100% of it, rounded.
  Each student's tier and the reason for it are shown on their report panel.
- **Comprehensive** *(2.25.0)* — scored against the practice in the feedback
  guides the course uses (Boud, *Giving and Receiving Feedback*; CORBS and
  Plus/Delta from collaborative-practice guides; *I Like / I Wish / What If*
  from Intentional Teamwork). Seven qualities, each 0–1, weighted:

  | quality | weight | what counts |
  |---|---|---|
  | Every teammate | 15% | a real comment (4+ words) for each teammate; near-identical comments pasted for several count once |
  | Specific | 25% | names something concrete the teammate did (comment score ≥ 0.55 or 2+ concrete terms) |
  | Impact | 15% | says what difference it made ("so…", "which helped…", "because…") |
  | Next step | 20% | an actionable suggestion (the improvement box, or "next time", "could you", "try"…) |
  | Balanced | 10% | strengths as well as what could change, across their comments |
  | Owned & respectful | 10% | no verdicts on the person ("lazy", "never did…"); credit for "I noticed / I felt" |
  | Tells teammates apart | 5% | their numbers are not the same for everyone |

  `points = round(weighted total × max_points)`. Each student's report shows
  the qualities as bars with *Strong / Partly there / Not yet* — never the
  weights or numbers — what they did well, up to five tips, their best and
  weakest comment quoted with how to rework it, and an I Like / I Wish /
  What If model with an example. With the AI feedback writer on, the
  instructor can also have it draft a personal paragraph of coaching from the
  student's own comments (teammates' names removed; never comments about the
  student, scores or confidential notes), edit it and approve it on the
  Results tab; only approved coaching is printed.

## 5a. How each adjustment was reached, and what to review
The instructor summary PDF has two pages for this, and the Results tab shows
the same: **How each adjustment was reached** — for every student, what their
teammates gave them, the team average, the peer factor, the formula with this
evaluation's numbers, any cap, the rounding, and any override — and
**Adjustments to review**, listing:

| flag | when |
|---|---|
| Out of order | a teammate with a higher peer factor ended up with a lower score (possible only with the weights on, or after an override) |
| One rater decides it | leaving out any single teammate's allocation would change the grade by a step or more |
| One rater only | the adjustment rests on one teammate's allocation |
| Raters disagreed | agreement A below 0.75 |
| At the cap | the deduction was limited by the maximum decrease |
| Large deduction | 20% or more |
| Little written support | a deduction with no comments, or comment support Q below 0.30, behind it |
| Borderline rounding | within half a point of rounding to a different step |
| Self-view far above peers | rated themselves 1.5+ points above their team, with a deduction |
| No peer input · Overridden | as named |

Nothing on the list changes a grade; the override on a student's report does.

## 5b. Instructor overrides
On *Results & reports → One student's report*, the grade adjustment and the
feedback points can each be set by hand for any student. An adjustment override
is a percent of the team score (−10 → 90% of the team score) and is **not** held
to the caps; the page warns when it goes past them. The student's report and
every email carry the final figure; the results table's *Overridden* column, the
asterisk on the summary PDF, and the panel itself show what was replaced.
Leaving a box empty, or *Clear*, returns to the computed figure.

## Each evaluation keeps its own rules
Grading rules and overrides are stored with the evaluation they belong to
(`grading__<slug>.ppj`, encrypted like everything else). Changing them while
grading Eval 1 does not touch Eval 2; *Compare* grades each round by its own
rules; starting a new round from an earlier one copies the rules (never the
overrides); deleting an evaluation deletes its rules with it.

## 6. Dimension letter grades
Each of the four rating statements (Team Player, Quantity, Quality, Effect) is
averaged and divided by 7 → a 0–1 score → a letter via `GRADE_SCALE`
(F … A). Shown to the student so they see *where* they're strong or weak.

## 7. Performance (High / Adequate / Low)
- **Forced ranking** when the survey collected it — the label the student's
  teammates settled on. Mean of the 1/2/3 ranks they received, rounded to the
  nearest of the three labels:
  ```
  mean < 1.5         High
  1.5 ≤ mean ≤ 2.5   Adequate
  mean > 2.5         Low
  ```
  Two Adequates and one Low (mean 2.33) is **Adequate**; two Highs and one Adequate
  (1.33) is **High**; a dead tie between two labels resolves to **Adequate**,
  because a split verdict is not a clear High and not a clear Low either.

  **Changed in 2.15.1.** It used to map the mean onto 0–1 as `(3 − mean)/2` and cut
  at 0.8 and 0.4, which demanded a mean of 1.2 or better for High and 2.2 or better
  for Adequate — cuts that sit nowhere near the midpoints between the labels. The
  commonest split verdicts therefore came out a tier low: two Adequates and one Low
  read "Low".
- **Otherwise** the average-based label: above/below the team average by a set band
  (default ±8%). The *agreement guard* softens a "Low" to "Expected" when evaluators
  disagreed a lot (`A ≤ 0.5`). It applies only to this average-based label — an
  instructor who collected a forced ranking asked for the ranking.

## 8. Self-evaluation
The student's own ratings of themselves are graded the same way and shown next to
the peer grades on their feedback sheet, so they can see the gap.

The instructor summary puts one number on that gap:
```
gap = mean over the rating dimensions of (self_rating − peers' mean rating)
```
in points of the original 7-point scale, counting only dimensions where both a
self-rating and at least one peer rating exist — a blank is not agreement. Shown as
a signed number and a word: within ±0.5 is **in line**, above is **higher**, below
is **lower**, and a dash means the student did not rate themselves (or the survey
collected no rating matrix to compare with). It does **not** feed the grade; it is
there because a student who rates themselves a point and a half above their team is
a conversation worth having.

**Changed in 2.15.1.** The column was a yes/no — first "did this student submit
anything", which is Yes for every student in the table, then "did they rate
themselves", which varied but said nothing about what they said.

---
The instructor controls the settings most people touch — **sensitivity B**, the
**maximum increase / decrease**, and how feedback points are scored — on the
*Grading rules* tab, separately for each evaluation, with everything else
under *Advanced options*. What each student *sees* on their PDF is controlled
separately under *Set up survey → What students see in their feedback report*.

## What changed in 2.9.0, and why

Four behaviours here produced numbers that were wrong or disagreed with
themselves. Each was reproduced on synthetic sections before being changed.

**A student nobody evaluated keeps the team score.** An empty list of received
ratings used to average to `0.0`, which is not "no data" but "every teammate
gave this student nothing": multiplier 0.50, −50% on the team score, and a zero
dragged into their team's average, lowering it for everyone else. Such a student
is now excluded from the team average, their multiplier is exactly 1.0, their
performance reads "No data", and tab ④ names them so the instructor can chase
the missing evaluations.

**The $100 goes to teammates, not the whole team.** The expected even share has
always been `100/(n−1)`, so the money was always meant for the other members.
The student form asked for a split across everyone including the student
themselves, required the total to be $100, and then discarded the
self-allocation — which meant a student who kept $40 for themselves distributed
only $60 and lowered every teammate for free. The form no longer offers a box
for yourself.

**Rounding decides the grade, not just the label.** `Round adjustments to 1% /
5%` used to round only the displayed delta while the stored score stayed exact,
so a student could be shown "+5%" against a gradebook figure of 104.44. The
rounded delta is now applied: the report and the score are the same number, and
the cap is re-applied afterwards so nothing can exceed the configured limits.
One consequence is worth planning around — in 5% steps any adjustment smaller
than ±2.5% becomes no change at all, which in a typical section is most
students. **This is why the default step is 1% from 2.15.0 onwards.** Measured
on a simulated section with ordinary rater noise, 5% steps flattened ten
students onto three distinct grades with half of them at exactly the team score,
and 1% steps gave eight. Nothing about the size of anyone's adjustment changed;
only the grid it is reported on. Set 5% on the Grading rules tab if you prefer
round numbers and accept that small differences disappear.

**Correcting for easy and harsh graders stays in dollars.** The old
implementation z-scored each evaluator and then used the standard score where a
ratio was expected, so the adjustment moved onto a different scale entirely: in
testing, one extreme rater swung a teammate from +0% to −35% and reordered the
team. Each rater's allocations are now standardised and mapped back onto the
team's own pooled mean and spread. A rater who splits $40/$35/$25 and one who
splits $34/$33/$33 then carry the same weight, the numbers stay dollars, and the
correction is a no-op when every rater spreads their money the same way. A rater
with no spread at all (everyone the same amount) counts as neutral rather than
as a verdict.

A fifth change is cosmetic but visible: the B−/B boundary was 0.78, which made
B− twice as wide as every other band and B a 0.03 sliver. It is 0.71, restoring
the uniform 0.07 bands. This affects the letter shown beside a rating dimension,
not the grade adjustment.

## What changed in 2.14.0 — the comment-support score Q

Reported from use: the instructor summary's metrics "are same for all students
regardless of input." Four columns were, and all four came from one function.

**The score could only return six values.** `score_comment` was `passed / 5`
over five all-or-nothing thresholds — 25+ words, 150+ characters, 2+ sentences,
enough variety, 2+ keywords. Measured on ten realistic comments, **nine
returned exactly 0.20**, a one-word "fine" among them, because a single word
trivially passes the variety check. So:

* **Q** (written support) was a constant 0.20;
* **Resp.Pts** was a constant 2;
* and because Q multiplies the adjustment — `1 + B · A · Q · (ratio − 1)` — it
  removed about four fifths of every adjustment, which the 5% rounding step then
  took to zero. **Mult** and **Grade Δ** came out identical for the whole
  section.

Each component is now a ramp rather than a cliff, weighted by what it says about
whether a comment substantiates a rating: how much was written (45%), whether it
names something concrete (30%), whether it is more than one sentence (10%), and
whether it is varied prose (15%). Length only counts in proportion to variety,
so padding cannot buy a score — 200 repetitions of "good" scores 0.13, not 0.35.
The keyword list covers the nouns of project work as well as the verbs, and
longer stems match inside a word, so "rebuilt the financial model" is no longer
scored as naming nothing. Repetition and copy-paste penalties are unchanged.

On the ladder of ten real comments the score now runs 0.98 → 0.07, monotonically.

**Q is the average of the comments written about a student, not the best one.**
Taking the best made Q a property of the *team*: one articulate teammate writes
carefully about everyone, so everybody's Q came out the same and the column
could not vary within a team. Two cases that are not the student's doing are
handled deliberately: a survey that collected no written feedback at all leaves
the dampener inactive (Q = 1.0 for everyone, so numbers-only sections still
grade), and a student whose teammates all left their boxes blank, in a team
where others wrote, takes the team's average rather than a zero they did not
earn.

**Resp.Pts is the average across the teammates a student was asked about**, not
their single best comment, and teammates they wrote nothing about count as zero.
One careful comment plus three "fine"s used to score full marks.

**Q still dampens the adjustment**, which is a deliberate choice: ratings backed
by written evidence move a grade more than bare numbers do. The practical
consequence is worth planning around — in a section where everyone writes
briefly, Q sits near 0.3, which with sensitivity 0.5 turns an 11% pay-grade
difference into about 1.5% of grade and then into nothing at 5% rounding. When
that happens the Results tab and the summary PDF now say so, with your own
numbers, and name the two settings that change it.
