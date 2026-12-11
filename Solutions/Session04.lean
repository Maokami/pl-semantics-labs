import PLBook.IMP.Language

/-! # Lab 04 · Small-step semantics and infinite paths

Read §§4.1–4.4 (4.1–4.4절 · 구성과 단계 관계, 유한 경로와 종료, 진행과 한 걸음의 결정성, 무한 경로):
- https://maokami.github.io/programming-languages/chapter-04/#ch04-s1
- https://maokami.github.io/programming-languages/chapter-04/#ch04-s2
- https://maokami.github.io/programming-languages/chapter-04/#ch04-progress
- https://maokami.github.io/programming-languages/chapter-04/#ch04-s3
(Korean edition: https://maokami.github.io/programming-languages/ko/chapter-04/#ch04-progress)

Covers Definitions 4.3 & 4.5, Example 4.6, Lemmas 4.12 & 4.13, Example 4.16, and Corollary 4.17.
Place your cursor after each `#check` or tactic to inspect the residual command and state in the infoview.
-/
namespace Lab04
open PLBook.IMP

-- Example 4.6: `x := 2; y := x` starting from the all-zero store.
def σ0 : store := fun _ => 0
def writeX : com := .ASSIGN "x" (.CONST 2)
def copyY : com := .ASSIGN "y" (.VAR "x")
def σ1 : store := update "x" 2 σ0
def σ2 : store := update "y" 2 σ1

-- The diverging loop `while true do skip` (Example 4.16 / Corollary 4.17).
def omega : com := .WHILE .TRUE .SKIP

#check red.red_seq_step
#check star.star_step
#check infseq_with_function

-- Worked example: an assignment takes one step to `skip`, and `red_seq_step` lifts it
-- to the left of a sequence without touching `copyY`.
example : red (writeX, σ0) (.SKIP, σ1) := red.red_assign "x" (.CONST 2) σ0
example : red (.SEQ writeX copyY, σ0) (.SEQ .SKIP copyY, σ1) :=
  red.red_seq_step writeX copyY σ0 .SKIP σ1 (red.red_assign "x" (.CONST 2) σ0)

/-- 1. Warm-up (Example 4.6, §4.2). Build the complete three-step terminating path
for `x := 2; y := x` from `σ0` to `σ2`.
Hint: chain `star.star_step` with `red.red_seq_step`, `red.red_seq_done`, and `red.red_assign`,
then close the final configuration with `star.star_refl`. -/
theorem threeStepPath : star red (.SEQ writeX copyY, σ0) (.SKIP, σ2) := by
  -- BEGIN ANSWER
  apply star.star_step (y := (.SEQ .SKIP copyY, σ1))
  · exact red.red_seq_step _ _ _ _ _ (red.red_assign _ _ _)
  apply star.star_step (y := (copyY, σ1))
  · exact red.red_seq_done _ _
  apply star.star_step (y := (.SKIP, σ2))
  · exact red.red_assign _ _ _
  exact star.star_refl _
  -- END ANSWER

/-- 2. Progress of commands (Lemma 4.12, §4.3). Every non-`skip` command can take a small step.
Place the cursor at each hole in the `SEQ` and `WHILE` cases to see `ih` and the guard value. -/
theorem progress (c : com) (s : store) :
    c = .SKIP ∨ ∃ d t, red (c, s) (d, t) := by
  induction c with
  | SKIP => exact .inl rfl
  | ASSIGN => exact .inr ⟨_, _, .red_assign _ _ _⟩
  | SEQ a b ih _ =>
    -- BEGIN ANSWER
    right
    rcases ih with rfl | ⟨d, t, edge⟩
    · exact ⟨_, _, .red_seq_done b s⟩
    · exact ⟨_, _, .red_seq_step a b s d t edge⟩
    -- END ANSWER
  | IFTHENELSE => exact .inr ⟨_, _, .red_ifthenelse _ _ _ _⟩
  | WHILE b a _ =>
    -- BEGIN ANSWER
    cases h : beval s b with
    | false => exact .inr ⟨_, _, .red_while_done b a s h⟩
    | true => exact .inr ⟨_, _, .red_while_loop b a s h⟩
    -- END ANSWER

/-- 3. Determinacy of a step (Lemma 4.13, §4.3). Each configuration has at most one successor.
Complete the two sequence cases (Exercise 4.6). Why can `red_seq_done` and `red_seq_step`
never both apply to the same configuration? -/
theorem stepDeterminacy {p q r : com × store}
    (h₁ : red p q) (h₂ : red p r) : q = r := by
  induction h₁ generalizing r with
  | red_assign x a s =>
    cases h₂ with
    | red_assign => rfl
  | red_seq_done c s =>
    -- BEGIN ANSWER
    cases h₂ with
    | red_seq_done => rfl
    | red_seq_step _ _ _ _ _ hskip => cases hskip
    -- END ANSWER
  | red_seq_step c1 c s1 c2 s2 hstep ih =>
    -- BEGIN ANSWER
    cases h₂ with
    | red_seq_done => cases hstep
    | red_seq_step _ _ _ c2' s2' hstep' =>
      have e := ih hstep'
      cases e
      rfl
    -- END ANSWER
  | red_ifthenelse b c1 c2 s =>
    cases h₂ with
    | red_ifthenelse => rfl
  | red_while_done b c s hfalse =>
    cases h₂ with
    | red_while_done => rfl
    | red_while_loop _ _ _ htrue => simp_all
  | red_while_loop b c s htrue =>
    cases h₂ with
    | red_while_done _ _ _ hfalse => simp_all
    | red_while_loop => rfl

/-- 4. Infinite path for `omega` (Example 4.16, §4.4). Construct a `Nat`-indexed infinite
execution of `while true do skip` that alternates between `(omega, s)` and `(.SEQ .SKIP omega, s)`.
Hint: inspect `enter` and `repeatStep`, then split on `by_cases even : i % 2 = 0`. -/
theorem omegaInfinite (s : store) :
    infseq_with_function red (omega, s) := by
  let head : com × store := (omega, s)
  let body : com × store := (.SEQ .SKIP omega, s)
  have enter : red head body := .red_while_loop .TRUE .SKIP s rfl
  have repeatStep : red body head := .red_seq_done omega s
  refine ⟨fun i => if i % 2 = 0 then head else body, rfl, ?_⟩
  intro i
  -- BEGIN ANSWER
  by_cases even : i % 2 = 0
  · have odd : (1 + i) % 2 ≠ 0 := by omega
    simpa only [ite_eq_left even, ite_eq_right odd] using enter
  · have nextEven : (1 + i) % 2 = 0 := by omega
    simpa only [ite_eq_left nextEven, ite_eq_right even] using repeatStep
  -- END ANSWER

/-- 5. Non-termination of `omega` (Corollary 4.17, §4.4). Show that `while true do skip`
never reaches `skip`.
Hint: use `stepDeterminacy` inside the invariant showing that every configuration reachable
from `(omega, s)` is either `(omega, s)` or `(.SEQ .SKIP omega, s)`. -/
theorem omegaNoTerminate (s t : store) :
    ¬ star red (omega, s) (.SKIP, t) := by
  have reachable : ∀ {p q : com × store}, star red p q →
      (p = (omega, s) ∨ p = (.SEQ .SKIP omega, s)) →
      (q = (omega, s) ∨ q = (.SEQ .SKIP omega, s)) := by
    intro p q path
    induction path with
    | star_refl => intro hp; exact hp
    | star_step edge _ ih =>
      intro hp
      -- BEGIN ANSWER
      rcases hp with rfl | rfl
      · have h := stepDeterminacy edge (.red_while_loop .TRUE .SKIP s rfl)
        exact ih (.inr h)
      · have h := stepDeterminacy edge (.red_seq_done omega s)
        exact ih (.inl h)
      -- END ANSWER
  intro path
  -- BEGIN ANSWER
  rcases reachable path (.inl rfl) with h | h <;> cases h
  -- END ANSWER

-- Discuss: why can big-step semantics (Chapter 2) express `¬ cexec s omega t`, yet
-- still need small-step semantics to distinguish non-termination from a stuck state?
end Lab04
