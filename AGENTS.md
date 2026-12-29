This is a Blood package (`package.blood` + `.blood` files).
Run `blood guide` for syntax/laws, `blood guide std` for typed stdlib signatures, and `blood guide list` for all topics.
Run `blood check` and `blood test` after edits (both auto-sync disk).
To move the pinned Blood release forward, run `python3 scripts/update_blood.py`; it bumps `package.blood`, `package.lock` and `.github/blood-compiler.env` together, then verifies.
