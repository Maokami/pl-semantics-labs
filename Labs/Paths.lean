import PLBook.IMP.Language

namespace PLBook.IMP

/-- A finite sequence represented by its first edge and its tail (Definition 4.5). -/
inductive PathOfLength (R : α → α → Prop) : Nat → α → α → Prop where
  | stop : PathOfLength R 0 p p
  | next : R p q → PathOfLength R n q r → PathOfLength R (n+1) p r

/-- Attaching a sequence suffix `k` to a configuration (Definition 5.1). -/
def withSuffix (k : com) (p : com × store) := (com.SEQ p.1 k, p.2)

/-- Evaluation contexts for IMP commands (Definition 5.2). -/
inductive ectx : Type where
  | hole
  | seqL (E : ectx) (k : com)

/-- Plugging a command into an IMP evaluation context (Definition 5.2). -/
def ectx.plug : ectx → com → com
  | .hole, c => c
  | .seqL E k, c => .SEQ (E.plug c) k

end PLBook.IMP
