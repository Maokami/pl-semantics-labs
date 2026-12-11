import Labs.Equivalence

/-! # Lab 06 · Program equivalence and congruence

Read §§6.1–6.4 (6.1–6.4절 · 두 프로그램은 언제 같은가?, 루프 펼침, 뒤에 오는 명령 앞에서의 교체, 합동성):
- https://maokami.github.io/programming-languages/chapter-06/#ch06-s1
- https://maokami.github.io/programming-languages/chapter-06/#ch06-s2
- https://maokami.github.io/programming-languages/chapter-06/#ch06-s3
- https://maokami.github.io/programming-languages/chapter-06/#ch06-s4
(Korean edition: https://maokami.github.io/programming-languages/ko/chapter-06/#ch06-s4)

Covers Definition 6.2, Theorem 6.7, Lemma 6.9, Definition 6.10, Lemmas 6.13–6.14, and Theorems 6.15–6.16.
Place your cursor after each `cases` or `induction` tactic to inspect how big-step
derivations are rebuilt on both sides of `Equivalent`.
-/
namespace Lab06
open PLBook.IMP

#check Equivalent
#check ccontext.plug

-- Worked example: program equivalence is reflexive because `↔` is reflexive (§6.1).
example (c : com) : Equivalent c c := fun _ _ => Iff.rfl

/-- 1. Warm-up (Definition 6.2, §6.1). Program equivalence is an equivalence relation:
reflexive, symmetric, and transitive.
Hint: unfold `Equivalent` by introducing states `s` and `t`, then use `Iff.rfl`, `.symm`, and `.trans`. -/
theorem equivalentProperties :
    (∀ c, Equivalent c c) ∧
    (∀ c d, Equivalent c d → Equivalent d c) ∧
    (∀ c d e, Equivalent c d → Equivalent d e → Equivalent c e) := by
  -- BEGIN ANSWER
  refine ⟨fun _ _ _ => Iff.rfl, ?_, ?_⟩
  · intro c d h s t
    exact (h s t).symm
  · intro c d e h1 h2 s t
    exact (h1 s t).trans (h2 s t)
  -- END ANSWER

/-- 2. Concrete equivalence (§6.1). Prepending `skip` does not change terminating executions:
`skip; c ≡ c`.
Hint: in the forward direction, invert `cexec_seq` and then invert `cexec_skip`. -/
theorem skipSeqLeft (c : com) : Equivalent (.SEQ .SKIP c) c := by
  intro s t
  constructor
  ·
    -- BEGIN ANSWER
    intro h
    cases h with
    | cexec_seq hskip hc =>
      cases hskip
      exact hc
    -- END ANSWER
  ·
    -- BEGIN ANSWER
    intro hc
    exact .cexec_seq .cexec_skip hc
    -- END ANSWER

/-- 3. Loop unfolding (Theorem 6.7, §6.2). A `while` loop has the same terminating executions
as a one-step conditional unfolding `if b then (c; while b do c) else skip`.
Hint: split on the boolean guard with `cases guard : beval s b` in the backward direction. -/
theorem loopUnfolding (b : bexp) (c : com) :
    Equivalent (.WHILE b c) (.IFTHENELSE b (.SEQ c (.WHILE b c)) .SKIP) := by
  intro s t
  constructor
  · intro run
    -- BEGIN ANSWER
    cases run with
    | cexec_while_done guard =>
      exact .cexec_ifthenelse (by simpa [guard] using cexec.cexec_skip)
    | cexec_while_loop guard body rest =>
      exact .cexec_ifthenelse (by simpa [guard] using cexec.cexec_seq body rest)
    -- END ANSWER
  · intro run
    -- BEGIN ANSWER
    cases run with
    | cexec_ifthenelse branch =>
      cases guard : beval s b with
      | false =>
        simp [guard] at branch
        cases branch
        exact .cexec_while_done guard
      | true =>
        simp [guard] at branch
        cases branch with
        | cexec_seq body rest => exact .cexec_while_loop guard body rest
    -- END ANSWER

/-- 4. Replacement in the `then` branch (Lemma 6.14, §6.4). Replacing the `then` branch of a
conditional by an equivalent command preserves equivalence.
Hint: invert `cexec_ifthenelse`, then case-split on `g : beval s b` to apply `eq` only in the `true` branch. -/
theorem equivalentInThen (b : bexp) (c c' d : com) (eq : Equivalent c c') :
    Equivalent (.IFTHENELSE b c d) (.IFTHENELSE b c' d) := by
  intro s t
  constructor
  ·
    -- BEGIN ANSWER
    intro h
    cases h with
    | cexec_ifthenelse branch =>
      apply cexec.cexec_ifthenelse
      cases g : beval s b <;> simp [g] at branch ⊢
      · exact branch
      · exact (eq s t).mp branch
    -- END ANSWER
  ·
    -- BEGIN ANSWER
    intro h
    cases h with
    | cexec_ifthenelse branch =>
      apply cexec.cexec_ifthenelse
      cases g : beval s b <;> simp [g] at branch ⊢
      · exact branch
      · exact (eq s t).mpr branch
    -- END ANSWER

-- Remaining one-layer congruence clauses (Lemmas 6.13, 6.14 else-branch, and Theorem 6.15).
private theorem equivalentAfterPrefix (a c d : com) (eq : Equivalent c d) :
    Equivalent (.SEQ a c) (.SEQ a d) := by
  intro s t
  constructor
  · intro h
    cases h with
    | cexec_seq h1 h2 => exact .cexec_seq h1 ((eq _ _).mp h2)
  · intro h
    cases h with
    | cexec_seq h1 h2 => exact .cexec_seq h1 ((eq _ _).mpr h2)

private theorem equivalentInElse (b : bexp) (c d d' : com) (eq : Equivalent d d') :
    Equivalent (.IFTHENELSE b c d) (.IFTHENELSE b c d') := by
  intro s t
  constructor
  · intro h
    cases h with
    | cexec_ifthenelse branch =>
      apply cexec.cexec_ifthenelse
      cases g : beval s b <;> simp [g] at branch ⊢
      · exact (eq s t).mp branch
      · exact branch
  · intro h
    cases h with
    | cexec_ifthenelse branch =>
      apply cexec.cexec_ifthenelse
      cases g : beval s b <;> simp [g] at branch ⊢
      · exact (eq s t).mpr branch
      · exact branch

private theorem whileBodySubset {b : bexp} {c c' : com} (eq : Equivalent c c') :
    ∀ {s t w}, cexec s w t → w = .WHILE b c → cexec s (.WHILE b c') t := by
  intro s t w h
  induction h with
  | cexec_while_done g =>
    intro e
    cases e
    exact .cexec_while_done g
  | cexec_while_loop g hc _ _ ih2 =>
    intro e
    cases e
    exact .cexec_while_loop g ((eq _ _).mp hc) (ih2 rfl)
  | _ =>
    intro e
    cases e

private theorem equivalentWhileBody (b : bexp) (c c' : com) (eq : Equivalent c c') :
    Equivalent (.WHILE b c) (.WHILE b c') := fun _ _ =>
  ⟨fun h => whileBodySubset eq h rfl,
   fun h => whileBodySubset (fun s' t' => (eq s' t').symm) h rfl⟩

/-- 5. Congruence across all command contexts (Lemma 6.9, Theorem 6.16, §6.3–6.4).
Complete the `seqL` (replacement before a suffix, Lemma 6.9) and `ifThen` cases of the
structural induction on `C : ccontext`. -/
theorem equivalentCongruence (C : ccontext) {c c' : com} (eq : Equivalent c c') :
    Equivalent (C.plug c) (C.plug c') := by
  induction C with
  | hole => exact eq
  | seqL C d ih =>
    -- BEGIN ANSWER
    intro s t
    constructor
    · intro h
      cases h with
      | cexec_seq h1 h2 => exact .cexec_seq ((ih _ _).mp h1) h2
    · intro h
      cases h with
      | cexec_seq h1 h2 => exact .cexec_seq ((ih _ _).mpr h1) h2
    -- END ANSWER
  | seqR d C ih => exact equivalentAfterPrefix d _ _ ih
  | ifThen b C d ih =>
    -- BEGIN ANSWER
    exact equivalentInThen b _ _ d ih
    -- END ANSWER
  | ifElse b d C ih => exact equivalentInElse b d _ _ ih
  | whileBody b C ih => exact equivalentWhileBody b _ _ ih

-- Discuss: why can `loopUnfolding` be proved by case analysis alone, whereas
-- `equivalentWhileBody` (Theorem 6.15) requires induction on derivations?
end Lab06
