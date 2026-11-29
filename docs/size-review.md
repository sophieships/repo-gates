# Size review

When `repo-gates size` holds a branch over the block (more than 1,200 new production lines, with no `size-ok` label on the pull request and no `size-ok` with a `Size estimate: N` of at least half its size on the issue it closes), the branch gets one reduction pass. A reviewer who did not write the branch, a person or a coding agent, reads this page, the ticket, the output of `repo-gates size --base origin/main` and the diff. The reviewer changes nothing and returns changes for the implementer to make. The implementer applies them and measures again. There is only one pass: what the reviewer misses goes to the repository owner, who decides whether to approve the size.

New production lines are added lines that are not moved. Moved and deleted lines, tests, docs, fixtures and generated files are shown in the size line and never counted.

## Allowed moves

Each one makes the code better, and that is why it also makes it smaller.

1. **Land a standalone part first**: a shared model, a preparatory refactor, or a vertical slice that works and is tested on its own. Name the files and commits that form it and write the slice's acceptance criteria, since it becomes its own ticket and pull request, merges first, and the rest rebases onto it.
2. **Reuse what exists**: new code that duplicates an existing function, hook or component is replaced by a call to it. Give both locations.
3. **Cut what the ticket did not ask for**: speculative options, unused parameters, abstractions with one caller, extras beyond the acceptance criteria. Quote the criterion each kept part serves. An extra worth having becomes its own issue; say so.
4. **Separate mechanical change from behavior change**: renames, moves and codemods go in their own pull request.

## Forbidden moves

These make the code shorter without making it better. Do not propose them:

- compacting code or tests;
- merging tests or adding helpers to save lines;
- stripping docs or comments;
- dropping an acceptance criterion;
- a split whose first pull request does not work alone: a layer, code with no caller until the next pull request, or two live APIs without a tracker issue for removing the old one;
- reclassifying paths (a `size-class` or generated mark that makes counted lines free).

## Output

One section per allowed move, in the order above:

```
### <n>. <move>
Applies: yes | no
Changes: <each change with file:line evidence and the new production lines it removes from this branch, estimated>
Why not: <when it does not apply, the evidence from the diff or the codebase>
```

Then one line: `Estimated after the pass: new <N>`, the sum of the changes subtracted from the current size line, and whether that is under 1,200.
