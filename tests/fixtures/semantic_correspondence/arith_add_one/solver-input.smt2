(set-logic QF_BV)
(declare-fun input_0 () (_ BitVec 64))
(assert (and true (not (not (= (bvadd input_0 #x0000000000000001) input_0)))))
(check-sat)
