# /commit

Analyze the current uncommitted changes, generate a meaningful commit message matching this project's style, stage the files, and commit.

**Usage:** `/commit` or `/commit <optional hint about what changed>`  
**Examples:**
- `/commit`
- `/commit added event slot entity and service`
- `/commit fixed null pointer on checkout when cart is empty`

---

## Steps to perform

### 1. Inspect the current state
Run these commands and read all output carefully:
```bash
git status
git diff
git diff --cached
git log --oneline -5
```

### 2. Identify what changed
From the diff, determine:
- Which domain was changed (events, customers, payments, users, notifications, sales, etc.)
- What type of change: new feature, update, bug fix, refactor, test, config
- Which layers were touched (controller, service, repository, entity, mapper, dto, config, etc.)

### 3. Generate a commit message matching this project's style

**Observed commit message patterns in this repo:**
```
feat(booking): add venueName field to BookingDetailsResponseDTO and update EventRegistrationMapper
fix(checkout): set platform fee to 300 when base amount >= 1,00,000
feat(email): enhance SmtpEmailProvider to include sender name in email configuration
feat(booking): add eventSlug to BookingDetailsResponseDTO and enhance slot ticket tier entity
```

**Rules for the message:**
- Keep the first line under 72 characters.
- Format: `<type>(<domain>): <short description>`
- If the change is a new feature: `feat(<domain>): add ...`
- If the change is a bug fix: `fix(<domain>): ...`
- If the change is a refactor: `refactor(<domain>): ...`
- If the change is tests only: `test(<domain>): add ...`
- If the change is config/build: `chore: ...`
- For mixed changes across domains, describe the most significant change; add a body if needed.
- If the user provided a hint in `$ARGUMENTS`, use it to guide the message but verify against the actual diff.

### 4. Stage the files
Stage only files that are part of the current change — do NOT use `git add .`:
```bash
git add <specific files from the diff>
```
If there are untracked files clearly part of the change (new entity, new service, etc.), include them.  
If there are unrelated files (IDE config, temp files, `.env`, generated files), do NOT stage them — flag them to the user instead.

### 5. Commit
```bash
git commit -m "$(cat <<'EOF'
<generated message>

Co-Authored-By: Claude Sonnet 4.6 <noreply@anthropic.com>
EOF
)"
```

### 6. Push
After a successful commit, push the branch to origin:
```bash
git push origin <current-branch-name>
```
If the branch has no upstream yet, use `--set-upstream`:
```bash
git push --set-upstream origin <current-branch-name>
```

### 7. Confirm
Print the commit hash and message (`git log --oneline -1`) and confirm the push succeeded.

---

## Rules
- Never stage `.env`, `*-prod.properties`, or any file containing secrets.
- Never use `git add .` or `git add -A` — always stage specific files.
- Never amend a previous commit — always create a new one.
- If there are no changes to commit, say so clearly and stop.
- If unrelated changes are mixed in alongside feature changes, list them separately and ask the user which to include before staging.
