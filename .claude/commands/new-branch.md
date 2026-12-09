# /new-branch

Create a new Git branch from the latest `main` following the Communitie branch naming convention.

**Usage:** `/new-branch <type> <yourName> <ticketId> <ShortDescription>`  
**Examples:**
- `/new-branch feature yourname CR2524 AddPaymentModule`
- `/new-branch feature alex CR2525 EventSlotBooking`
- `/new-branch fix yourname CR2600 NullPointerOnCheckout`

---

## Branch naming convention (from existing branches)

```
feature/<name>_<description>              ← for new features
fix/<name>_<description>                  ← for bug fixes
hotfix/<description>                      ← for urgent production fixes
```

Examples from this repo:
- `feature/yourname_event_multi_slot_booking`
- `hotfix/platform-fees`

---

## Steps to perform

Given `$ARGUMENTS` (type, name, ticketId, description):

1. **Parse the arguments** — extract: type (`feature`/`fix`/`hotfix`), developer name, ticket ID, description.

2. **Construct the branch name** following the convention:
   - `feature/<name>_<description>` — use snake_case for the description.
   - `fix/<name>_<description>` — same pattern.
   - `hotfix/<description>` — no name prefix for hotfixes.

3. **Run these git commands in order:**

```bash
# Ensure we are on main and it is up to date
git checkout main
git pull origin main

# Create and switch to the new branch
git checkout -b <constructed-branch-name>
```

4. **Confirm success** — print the exact branch name created and confirm the user is now on it.

5. **Remind the user** to push with tracking when ready:
```bash
git push -u origin <branch-name>
```

## Rules
- Always pull latest main before branching — never branch from a stale local main.
- Never create a branch directly from another feature branch.
- If `git pull` fails (e.g. conflicts or auth issue), stop and report the error — do not proceed.
- If a branch with the same name already exists, report it and ask the user to confirm before proceeding.
