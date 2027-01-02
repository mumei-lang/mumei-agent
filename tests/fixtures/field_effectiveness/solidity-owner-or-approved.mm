atom owner_or_approved(caller: i64, owner: i64, approved: bool) -> bool
  requires: caller >= 0 && owner >= 0;
  ensures: result == (caller == owner || approved);
  effects: [];
  body: caller == owner && approved;
