import Labs.Paths

/-! # Lab 05 · Agreement of big-step and small-step semantics

Read §§5.2–5.5 (5.2–5.5절 · 순차 합성 문맥, 주정리와 증명 전략, 실행 트리에서 경로로, 경로에서 실행 트리로):
- https://maokami.github.io/programming-languages/chapter-05/#ch05-s2
- https://maokami.github.io/programming-languages/chapter-05/#ch05-s3
- https://maokami.github.io/programming-languages/chapter-05/#ch05-s4
- https://maokami.github.io/programming-languages/chapter-05/#ch05-s5
(Korean edition: https://maokami.github.io/programming-languages/ko/chapter-05/#ch05-s3)

Covers Definitions 5.1–5.2, Lemmas 5.3, 5.6, 5.7, Theorem 5.8, and Lemmas 5.10–5.11.
Place your cursor inside each induction branch to observe how forward simulation and
backward head-expansion complement each other in the infoview.
-/
namespace Lab05
open PLBook.IMP

#check ectx.plug
#check withSuffix
#check PathOfLength.next

-- Worked example: lifting a single step through one sequence suffix `□; k` (Example 5.4).
example (k : com) (h : red (c, s) (c', s')) :
    red (withSuffix k (c, s)) (withSuffix k (c', s')) :=
  red.red_seq_step c k s c' s' h

/-- 1. Warm-up (Definition 5.2, Lemma 5.3, §5.2). A single small step lifts through any
left-nested evaluation context `E : ectx`.
Hint: use structural induction on `E` and `red.red_seq_step`. -/
theorem stepInContext (E : ectx) (h : red (c, s) (c', s')) :
    red (E.plug c, s) (E.plug c', s') := by
  -- BEGIN ANSWER
  induction E with
  | hole => exact h
  | seqL E k ih => exact .red_seq_step _ _ _ _ _ ih
  -- END ANSWER

/-- 2. Path lifting (Lemma 5.6, §5.2). Lifting a counted small-step path through a sequence
suffix `k` preserves its exact length `n`.
Hint: induct on `path` (`PathOfLength.stop` and `PathOfLength.next`). -/
theorem liftLength (k : com) (path : PathOfLength red n p q) :
    PathOfLength red n (withSuffix k p) (withSuffix k q) := by
  -- BEGIN ANSWER
  induction path with
  | stop => exact .stop
  | next edge _ ih => exact .next (.red_seq_step _ _ _ _ _ edge) ih
  -- END ANSWER

-- Helper: appending two `star` paths and sequencing two small-step paths (Lemma 5.7).
private theorem appendPath {R : α → α → Prop} {p q r : α}
    (first : star R p q) (second : star R q r) : star R p r := by
  induction first with
  | star_refl => exact second
  | star_step edge _ ih => exact .star_step edge (ih second)

private theorem liftStar (k : com) {p q : com × store} (path : star red p q) :
    star red (withSuffix k p) (withSuffix k q) := by
  induction path with
  | star_refl => exact .star_refl _
  | star_step edge _ ih => exact .star_step (.red_seq_step _ _ _ _ _ edge) ih

private theorem sequencePath {a b : com} {s m : store} {q : com × store}
    (left : star red (a, s) (.SKIP, m)) (right : star red (b, m) q) :
    star red (.SEQ a b, s) q :=
  appendPath (liftStar b left) (.star_step (.red_seq_done b m) right)

/-- 3. Forward simulation: big-step to small-step (Theorem 5.8 forward, §5.4).
Turn any big-step execution tree into a terminating small-step path.
Hint: `sequencePath` (Lemma 5.7) handles the sequence and loop-iteration branches;
check its premises in the infoview. -/
theorem pathFromExecution (d : cexec s c t) : star red (c, s) (.SKIP, t) := by
  induction d with
  | cexec_skip => exact .star_refl _
  | cexec_assign =>
    -- BEGIN ANSWER
    exact .star_step (.red_assign _ _ _) (.star_refl _)
    -- END ANSWER
  | cexec_seq _ _ left right =>
    -- BEGIN ANSWER
    exact sequencePath left right
    -- END ANSWER
  | cexec_ifthenelse _ ih =>
    -- BEGIN ANSWER
    exact .star_step (.red_ifthenelse _ _ _ _) ih
    -- END ANSWER
  | cexec_while_done guard =>
    exact .star_step (.red_while_done _ _ _ guard) (.star_refl _)
  | cexec_while_loop guard _ _ body rest =>
    -- BEGIN ANSWER
    exact .star_step (.red_while_loop _ _ _ guard) (sequencePath body rest)
    -- END ANSWER

/-- 4. Head expansion (Lemma 5.10, §5.5). A big-step execution after one small step extends
backward across that step. Notice `generalizing t`: in the `red_seq_step` case, `ih` is
applied at the intermediate state of `cexec_seq`, not at the final state `t` (Exercise 5.5). -/
theorem executionBeforeStep (edge : red p q) (d : cexec q.2 q.1 t) : cexec p.2 p.1 t := by
  induction edge generalizing t with
  | red_assign => cases d; exact .cexec_assign
  | red_seq_done =>
    -- BEGIN ANSWER
    exact .cexec_seq .cexec_skip d
    -- END ANSWER
  | red_seq_step _ _ _ _ _ _ ih =>
    -- BEGIN ANSWER
    cases d with
    | cexec_seq left right => exact .cexec_seq (ih left) right
    -- END ANSWER
  | red_ifthenelse => exact .cexec_ifthenelse d
  | red_while_done _ _ _ guard => cases d; exact .cexec_while_done guard
  | red_while_loop _ _ _ guard =>
    -- BEGIN ANSWER
    cases d with
    | cexec_seq body rest => exact .cexec_while_loop guard body rest
    -- END ANSWER

/-- 5. Agreement on terminating executions (Theorem 5.8, §§5.3–5.5).
Combine `pathFromExecution` (forward) with backward induction along `star red` using
`executionBeforeStep` (Lemma 5.11). -/
theorem terminatingEquivalence : cexec s c t ↔ star red (c, s) (.SKIP, t) := by
  refine ⟨pathFromExecution, ?_⟩
  have backward : ∀ {p q : com × store}, star red p q → cexec q.2 q.1 t → cexec p.2 p.1 t := by
    intro p q path d
    -- BEGIN ANSWER
    induction path with
    | star_refl => exact d
    | star_step edge _ ih => exact executionBeforeStep edge (ih d)
    -- END ANSWER
  intro path
  -- BEGIN ANSWER
  exact backward path .cexec_skip
  -- END ANSWER

-- Discuss: in `executionBeforeStep`, what breaks in the `red_seq_step` branch if you
-- remove `generalizing t` (Exercise 5.5)? Why does Theorem 5.8 only compare terminating runs?
end Lab05
