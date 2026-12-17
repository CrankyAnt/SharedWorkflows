# Issue Tracker: GitHub

Issues, specs, Work Briefs, maps, and tickets live in GitHub Issues. Repository visibility and shared-surface publication policy are recorded in `docs/agents/publication.md`; delivery path, publish boundary, and validation policy are recorded in `docs/agents/delivery.md`.

A change that adds or removes a label set that the repository's own issue forms, workflows or tools assign, or an intake rule, adds or removes its entry under `## Repository vocabularies and intake rules` in the same change. An issue form assigns only labels that this file or `docs/agents/triage-labels.md` records.

## Tool routing

Use local Git for status, diff, branches, staging, commits, and pushes. Use the active purpose-built GitHub integration first for issues, comments, labels, sub-issues, dependencies, pull requests, and merges. Use `gh` only when the integration is unavailable or lacks the required operation, and report the fallback. In a fork, verify the target repository (`gh repo view --json nameWithOwner`) before the first issue creation of a session and confirm with the user if it is not their repository. Use the normal credential store; never copy tokens into prompts, environment variables, or plaintext configuration.

## Request surface

**External pull requests are a request surface:** no

When enabled, triage external contributor PRs through the same semantic labels as issues. Leave owner, member, and collaborator work out of discovery unless explicitly named.

## Semantic operations

- Publish a spec, Work Brief, ticket, map, or resolution as the corresponding GitHub issue or comment.
- Apply labels from `docs/agents/triage-labels.md` to ordinary requests and implementation contracts and from the vocabularies below to the issues each names; flow skills add no other label to any issue.

GitHub issue history is durable. Do not create a duplicate Markdown document for each GitHub issue.

## Planning vocabulary

These labels belong only to maps and their decision tickets. They never carry Type, Triage, Ready, Status, or Resolution labels. Ordinary specs, Work Briefs, and delivery tickets never carry this vocabulary. Preserve the planning label after closure; the assignee is the claim, not another label.

| Default label | Colour | Meaning |
| --- | --- | --- |
| `planning:map` | `0052cc` | Canonical map for a large uncertain effort |
| `planning:research` | `006b75` | Evidence-gathering decision ticket |
| `planning:prototype` | `b60205` | Prototype decision ticket |
| `planning:grilling` | `7057ff` | Interactive decision ticket |
| `planning:task` | `1d76db` | Concrete prerequisite for a map decision |

| Map lifecycle | Owned labels |
| --- | --- |
| Open map | `planning:map` only |
| Open decision ticket | exactly one non-map planning label |
| Closed map or decision ticket | retain the same planning label only |

## Research vocabulary

This label belongs only to research issues opened outside a `map-the-work` map, as `docs/agents/research.md` defines. Such issues are not triaged and never carry a Triage, Ready, Status or Resolution label; triage discovery skips them as another workflow's vocabulary.

| Default label | Colour | Meaning |
| --- | --- | --- |
| `research:standalone` | `0e7c86` | Research issue outside a map; conclusion in its closing comment |

## Finding vocabulary

This label belongs only to finding issues, which hold in-flow work found while a spec runs, as `route-work` defines. Such issues carry it from creation, are not triaged, and never carry a Type, Triage, Ready, Status or Resolution label; triage discovery skips them as another workflow's vocabulary. The skill that publishes a spec, tickets or a map for the work links it from the finding issue, closes the finding issue as completed and then removes `flow:finding`; until then the label stays.

| Default label | Colour | Meaning |
| --- | --- | --- |
| `flow:finding` | `d93f0b` | In-flow work found in the development flow while a spec runs, waiting for the skill its body names |

## Repository vocabularies and intake rules

### Requests for shared CI

A request is an issue with the label `shared-ci` in a consumer, as the [catalogue](../../catalogue.json) tells an agent there under `requests`. No agent writes a request into this repository, so triage here also collects the open `shared-ci` issues from the owner's other repositories. It does so with the owner's own login, because a consumer can be private and no credential of this repository reaches it. The search is the issue search of the GitHub integration, as [Tool routing](#tool-routing) says, for the open issues with the label `shared-ci` across the owner's repositories:

```text
is:issue is:open label:shared-ci user:CrankyAnt
```

Only when the integration is unavailable or lacks the issue search, the same query runs through `gh`, and triage reports the fallback:

```text
gh search issues --owner CrankyAnt --label shared-ci --state open
```

Identify the consumer's current need and what would show that it has been met. Use the owner's login to investigate the consumer repository and its relevant CI runs. For a fault, establish the expected behaviour, the observed failure and whether a supported correction in the consumer's files fixes the cause. Check the catalogue, schema and behaviour at `v1`. Follow `decision_rule` for the consumer's route while a request is open. A working temporary route or a workaround that bypasses a fault leaves the underlying request eligible. [Catalogue](../../catalogue.json)

Shape the smallest shared outcome that meets the need, accounting for any work that stays with the consumer. Keep product logic and data in the consumer. Prefer a repair or a missing input to an existing part when its purpose fits. For a new setting, state the variation it covers, its default and its effect on existing consumers. Use the catalogue's naming rules. Combine equivalent requests, order dependencies and identify what the consumer can remove when it adopts the result.

Read the consumer's script, configuration and the files the work touches. Use that evidence to shape the shared part so CI can determine its inputs. Apply the run-on-every-change fallback only to checks whose inputs still cannot be determined after investigation and shaping. Record which inputs remain unknown and how to make them known. [Sound selection](ci.md#principles)

Take up a missing general part or input, a shared-part fault the consumer cannot fix, or a concrete gap in shared CI that requires shared work. One consumer with a real need is enough. Apply the relevant CI principles to the shaped outcome and state what evidence will verify it. For a new check, identify the failure it would catch. For a performance request, identify the avoidable work or measured problem. [CI goal](ci.md#goal) · [CI principles](ci.md#principles)

Decline if `v1` already meets the need, a supported consumer correction fixes the cause, only product-specific work remains, there is no current need, or every way to meet it conflicts with an applicable principle or platform constraint. If a proposed method conflicts, assess a compliant way to meet the need. If triage's own investigation cannot establish a fact it needs to decide, ask the consumer for that specific fact on the request and leave it open.

Triage decides scope, names, dependencies and adoption for ordinary requests. Ask the owner only about a proposed change to the goal or principles, a policy conflict that remains after shaping, or the scope of a separate restructuring. Follow the publication policy for later approvals. Triage uses the owner's login for its comments and closures in the consumer's tracker. [Publication authority](publication.md#publication-authority)

- For an acceptance, write or reuse a public Work Brief in general terms. Record the need, acceptance ground, shared outcome, verification and adoption. Omit consumer repository names and private details. Comment on the consumer request with the link, the final part name and, for a missing input, the final setting name. Tell the consumer which target to use for `waits-for` where it applies. If a schema name would trigger switch-over too soon, state how to verify readiness at `v1`. The consumer agent closes the request after switch-over or removal of temporary work. For a fault with no switch-over, it closes the request after verifying the fix at `v1`.
- For a decline, comment on the consumer request with the ground and the applicable next step, then close it as not planned. Where a compliant registered workflow stays, the consumer can make its entry permanent with `declined-request`. Where work stays in the free job, the consumer removes `request` and `waits-for`.

The label `shared-ci` belongs to the consumers' trackers. No issue of this repository carries it.

## Map operations

- Use one `planning:map` issue with child decision tickets labelled by planning type.
- Use native sub-issues and issue dependencies. If the purpose-built integration lacks a required relationship operation, use `gh` (`--parent` / `--blocked-by` on `gh` 2.94+, or the REST sub-issue/dependency endpoints on older versions); add body relationship fallbacks only when GitHub itself lacks the native relationship.
- Claim a planning ticket by assigning it to the driving developer before work.
- The frontier is the ordered set of open, unblocked, unassigned children (first in map order wins). Query native sub-issues through the active GitHub integration first. When falling back to `gh` (reporting the fallback), run `gh api --paginate repos/{owner}/{repo}/issues/<map>/sub_issues --jq '.[] | select(.state == "open" and (.assignees | length) == 0 and .issue_dependencies_summary.blocked_by == 0) | "#\(.number) \(.title)"'`. Where GitHub itself lacks sub-issues, read children from the map's task list and drop any with an assignee or an open issue in its `Blocked by` line.
- Resolve with a professional evidence-based comment, close the child, and add only a context pointer (gist and link) under the map's `## Decisions so far` heading.
