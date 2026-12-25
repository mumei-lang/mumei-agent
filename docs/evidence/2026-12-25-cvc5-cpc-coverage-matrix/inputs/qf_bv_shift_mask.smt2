(set-logic QF_BV)
(declare-fun x () (_ BitVec 64))
(assert (not (= (bvand x (_ bv0 64)) (_ bv0 64))))
(check-sat)
