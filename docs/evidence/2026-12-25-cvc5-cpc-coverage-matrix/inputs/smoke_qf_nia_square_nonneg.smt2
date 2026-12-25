(set-logic QF_NIA)
(declare-fun x () Int)
(assert (< (* x x) 0))
(check-sat)
