(set-logic QF_LIA)
(declare-fun x () Int)
(assert (not (= (+ (* 4 (div x 4)) (mod x 4)) x)))
(check-sat)
