(set-logic QF_LIA)
(define-fun-rec f ((n Int)) Int (ite (<= n 0) 0 (+ 1 (f (- n 1)))))
(assert (< (f 1) 0))
(check-sat)
