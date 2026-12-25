# A landing is compared with the last passed commit

A run on the default branch selects its checks over every change since the last passed commit: the newest commit at or before its landing base whose own run gave a green verdict. This holds for the suites, the pipeline's parts and repository hygiene with its credential scan. A landing therefore stays red until the failure of an earlier landing is gone, even when its own tree passed on its pull request, because that pull request may not have run the check that failed on the default branch. A landing base whose run has not finished counts as not passed, so a landing in quick succession runs the checks of the landing before it again.

A pull request on a red default branch keeps its own verdict and names the failure in a notice.

## Considered Options

- Comparing a landing with its landing base, whatever that base's verdict (previous approach), runs the least, but a landing that touches nothing the failed check reads turns the default branch green while the failure is still there.
- A red verdict for every pull request on a red default branch shows the failure everywhere, but it blocks all work, the repair included.
- Waiting for the landing base's run to finish avoids the repeated checks, but it delays the verdict by up to a whole run.

## Consequences

A full recording gives no verdict, so it makes no commit the last passed commit. A landing with no last passed commit runs every check.
