---
name: no-personal-data
description: Keep people's names and other personal data out of everything that leaves the conversation - issues, user stories, acceptance criteria, decision records, commit messages, PR titles, branch names, code comments, docs and release notes. Use before writing or editing any of those, when filing or updating an issue, when committing, and when quoting a decision someone made.
license: MIT
metadata:
  version: "1.0.0"
---

# No personal data in the record

Issues, commits and pull requests are public, permanent and copied everywhere:
forks, mirrors, search indexes, notification emails, AI training sets. A name
written into a commit message cannot be taken back without rewriting history,
which these repositories never do. So it is never written in the first place.

The record is about the **work**, not about who asked for it. Who decided
something matters to the conversation; the issue only needs *what* was decided
and *when*.

## Where the rule applies

| Surface | Covered |
|---|---|
| Issue titles, bodies and comments (user stories, FRs, ACs, decisions, status sections) | yes |
| Commit subjects, bodies and trailers | yes |
| PR titles and descriptions, review comments | yes, except attribution lines a tool requires verbatim |
| Branch names, tag names, release notes | yes |
| Code comments, test names, fixtures, docs, generated site content | yes |
| Screenshots attached to any of the above | yes: crop or blur names, emails, avatars, account pages |
| Private project memory and the chat with the person | no: names are fine there |

## What never goes in

- **A real person's name**: the owner, a contributor, a tester, a third party, a
  club member. First names count. So do nicknames and initials that identify.
- **Contact and account details**: email addresses (other than the tool's own
  `noreply` address), phone numbers, social handles, athlete or account ids,
  API keys, tokens, OAuth client secrets.
- **Machine and location details that identify someone**: a home directory
  path (`C:\Users\<name>\...`, `/home/<name>/...`), a device host name, a home
  town or address, GPS traces from a real person's session.
- **Health and activity data of a real person**: heart rate, weight, age, FTP,
  session history. Use synthetic data (catalogue `synthetic-test-data`).
- **`@login` mentions in prose.** GitHub notifies the account. Set assignee and
  reviewer through the API fields, not by naming the person in text.

## What to write instead

| Instead of | Write |
|---|---|
| "As Sam, I want..." | "As a rower, I want..." / "As the maintainer, I want..." |
| "Sam chose option B for D3" | "D3 decided (2026-12-21): option B" |
| "Per Sam's request, drop the GPL licence" | "Licence is MIT (maintainer decision, 2026-12-28)" |
| "Verified on Jo's laptop" | "Verified on a Windows laptop (Intel Gen-9 + NVIDIA, Chrome 131)" |
| `C:\Users\jo\Code\repo\src\x.ts` | `src/x.ts` (repo-relative) or `%USERPROFILE%\...` |
| "Ask Alex before merging" | "Needs maintainer approval before merging" |
| "Thanks to Pat for the report" | "Reported in #123" |

Role words: **the maintainer**, **the product owner**, **the reporter**, **a
user**, **a rower**, **a tester**. User-story personas are roles, never names.
If a story really needs a named persona, use an obviously fictional one and
say it is fictional.

Hardware is described by what matters to the result (OS, GPU, browser,
version), never by whose it is or its host name.

## Before you post or commit

Read the text once more with one question: *could this identify a real
person?* Then run a mechanical pass over the draft:

```bash
PII='[A-Z][a-z]+ (chose|said|asked|wants|wanted|agreed|picked|decided|prefers|approved)|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}|[A-Z]:\\Users\\|/home/[a-z]|/Users/[a-z]|(^|[^A-Za-z0-9`])@[A-Za-z0-9-]{2,}'

# commit messages about to be pushed (on a branch with no upstream yet: origin/<base>..HEAD)
git log @{upstream}..HEAD --format='%H%n%B' 2>/dev/null | grep -nE "$PII" | grep -v 'noreply@'

# an issue or PR body drafted to a file
grep -nE "$PII" body.md
```

A hit is not automatically wrong (`@types/node`, a quoted
API field), but each one gets a look. Add the names of the people on the
project to a private, untracked pattern file if you want the check to catch
them by name; never commit that list.

## If it already went out

- **Issue, PR or comment text**: edit it through the API now. Say in the chat
  that you did; do not add a comment drawing attention to it.
- **A pushed commit message**: do not rewrite history to fix it. Tell the
  person what was written and where, and let them decide.
- **Something sensitive (a token, an email, health data)**: tell the person at
  once; a secret must be rotated, not just deleted.
