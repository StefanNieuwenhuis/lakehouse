---
description: Implement an issue in its own worktree with the owning agent, verify it, and open a PR
argument-hint: <issue-number>
---

Issue: #$ARGUMENTS

1. **Load the issue.** Run `gh issue view $ARGUMENTS --json number,title,body,labels`. If it has no acceptance criteria, stop and tell me to run `/plan` first. Otherwise run `tools/board.sh move $ARGUMENTS "In progress"`.
2. **Pick the implementer.** Use the `agent:*` label: platform-engineer, data-engineer, test-engineer or orchestrator. If the issue has no such label, or more than one, ask me which to use. For `agent:orchestrator` issues, the orchestrator edits the files in the worktree, and the main session commits, pushes and opens the PR.
3. **Create a worktree and branch.** The issue title has the form `type(scope): summary` ([ADR-0007](../../docs/adr/0007-conventional-commits-and-branches.md)). Look up the title's type in the type → branch-prefix map in `docs/conventions.yaml` to get `<prefix>`. If the title doesn't follow the format, or its type isn't in the list file, stop and ask me to fix the title. Make the slug from the summary: `<n>-<short-kebab-summary>`, lowercase and hyphen-separated, for example `7-seaweedfs-wrapper-chart`. The mapped prefix already includes its trailing slash, so the branch is `<prefix><slug>`, for example `feat/7-seaweedfs-wrapper-chart`. Create the worktree with `git worktree add ../lakehouse-wt/<slug> -b <prefix><slug> main`, then do all the work inside it.
4. **Delegate.** Start the implementer agent and give it the full issue text and the worktree path. Tell it to work only inside that worktree, to meet every acceptance criterion, and to write every commit message in the format `type(scope): summary` with types and scopes from `docs/conventions.yaml`, referencing the issue (`#<n>`).
5. **Verify.** In the worktree, run `make lint` and `make test`, plus `make smoke-phaseN` when the issue has a `phase:N` label and the cluster is running. If anything fails, send the failure back to the same agent to fix. If it still fails after two attempts, run the stuck step below, then stop and report to me.
6. **Open the PR.** Before every push, run `git fetch && git rebase origin/main` in the worktree. Resolve any conflicts, and rerun step 5 if the rebase changed anything. Then run `git push -u origin HEAD:<branch>` and `gh pr create`. If the branch is already pushed, push with `git push --force-with-lease origin HEAD:<branch>`. Always name the remote and the destination (ADR-0010); once #114 lands, the guard blocks a push without them. The PR title is the issue title, unchanged; it becomes the squash commit on `main`. In the body, include the line `Closes #<n>`, a checklist of the acceptance criteria and how each one was met, and the output of the verify commands. Once the PR is open, run `tools/board.sh move $ARGUMENTS "In review"`.
7. **Report.** Give me the PR URL and suggest running `/review <pr>`.

**When stuck** (at any step, for example verify still fails after two attempts, or a blocker outside the issue's scope): run `tools/board.sh move $ARGUMENTS "Blocked"`, add an issue comment with `gh issue comment $ARGUMENTS` that says why, and report to me.

Never merge the PR, and never push to `main`. Never set `Done` on the board; the project workflows set it.
