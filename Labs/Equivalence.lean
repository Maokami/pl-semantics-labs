import PLBook.IMP.Language

namespace PLBook.IMP

/-- Program equivalence: two commands have the same terminating executions (Definition 6.2). -/
def Equivalent (c d : com) : Prop := ∀ s t, cexec s c t ↔ cexec s d t

/-- Single-hole command contexts for IMP (Definition 6.10). -/
inductive ccontext : Type where
  | hole
  | seqL (C : ccontext) (d : com)
  | seqR (d : com) (C : ccontext)
  | ifThen (b : bexp) (C : ccontext) (d : com)
  | ifElse (b : bexp) (d : com) (C : ccontext)
  | whileBody (b : bexp) (C : ccontext)

/-- Plugging a command into a single-hole command context (Definition 6.10). -/
def ccontext.plug : ccontext → com → com
  | .hole, c => c
  | .seqL C d, c => .SEQ (C.plug c) d
  | .seqR d C, c => .SEQ d (C.plug c)
  | .ifThen b C d, c => .IFTHENELSE b (C.plug c) d
  | .ifElse b d C, c => .IFTHENELSE b d (C.plug c)
  | .whileBody b C, c => .WHILE b (C.plug c)

end PLBook.IMP
