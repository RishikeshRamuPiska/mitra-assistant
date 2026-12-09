# /stash

Manage git stashes — save, list, restore, or drop stashed changes.

**Usage:** `/stash` or `/stash <action> [name or index]`  
**Examples:**
- `/stash` — stash current changes with an auto-generated name
- `/stash save working on payment service` — stash with a custom message
- `/stash list` — show all saved stashes
- `/stash pop` — restore the most recent stash
- `/stash pop 1` — restore stash at index 1
- `/stash drop` — discard the most recent stash
- `/stash drop 2` — discard stash at index 2

---

## Steps to perform

### When `$ARGUMENTS` is empty or "save"

1. Run `git status` to check there are actually changes to stash. If the working tree is clean, tell the user and stop.
2. Generate a short descriptive stash message based on the changed files (e.g. `"WIP: UserEntity cleanup"` or `"WIP: payment service auth fix"`). If the user provided a message in `$ARGUMENTS`, use that instead.
3. Run:
   ```bash
   git stash push -m "<message>"
   ```
4. Confirm by running `git stash list` and showing the top entry so the user knows what was saved.

---

### When `$ARGUMENTS` starts with "list"

Run:
```bash
git stash list
```
Print the output clearly. If there are no stashes, say so.

---

### When `$ARGUMENTS` starts with "pop" or "apply"

- If an index is provided (e.g. `pop 2`), run:
  ```bash
  git stash pop stash@{2}
  ```
- Otherwise run:
  ```bash
  git stash pop
  ```
After restoring, run `git status` and show the user what was restored.

---

### When `$ARGUMENTS` starts with "drop"

- If an index is provided (e.g. `drop 1`), confirm with the user before dropping, then run:
  ```bash
  git stash drop stash@{1}
  ```
- Otherwise confirm with the user before dropping the most recent stash, then run:
  ```bash
  git stash drop
  ```
Confirm the stash was removed by running `git stash list`.

---

## Rules
- Never drop a stash without confirming with the user first.
- Never run `git stash clear` — only drop individual stashes one at a time.
- If the working tree is clean and the user tries to save, stop and tell them there is nothing to stash.
- If a pop/apply causes a merge conflict, report the conflicting files clearly and do not attempt to resolve them automatically.
