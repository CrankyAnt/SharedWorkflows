# Shared Workflows

Shared Workflows is the set of workflows, steps and tools that this repository offers to other repositories at the tag `v1`, and the repositories that call them. This glossary defines its language; the maintenance procedure is [docs/maintaining.md](docs/maintaining.md).

## Language

### Callers

**Consumer**:
A repository that calls the shared workflows and shared steps at `v1`.
_Avoid_: Calling repository, client

**Shared workflow**:
A reusable workflow of this repository that a caller calls at `v1`, or that this repository's own CI calls by local path.
_Avoid_: Central workflow, reusable workflow

**Shared step**:
A step of this repository that a consumer's job uses at `v1`, or that this repository's own CI uses by local path.
_Avoid_: Central step, shared action

**Caller**:
A workflow that calls one shared workflow and runs no step of its own: in a consumer at `v1`, or in this repository by local path.
_Avoid_: Wrapper, caller repository

**Fixed caller**:
A caller that every consumer holds equal byte for byte to its template at `v1`, one for each trigger class.
_Avoid_: Stub workflow, kit workflow

**Trigger class**:
A set of events, with the permissions and secrets that runs on them get, on which one fixed caller starts: reading on pull requests and pushes, writing on automation events, or releasing on tags.
_Avoid_: Caller type, event group

**Configuration file**:
The one file of a consumer that names the shared parts it switches on with their values, its Dependabot ecosystems, its local workflow register and its registered workarounds.
_Avoid_: Settings file, CI config, ci-config.yml

**Local workflow register**:
The list in a configuration file of the workflows that stay in the consumer: each temporary, naming its request and the shared part, or the setting of a shared part, it waits for, or permanent, naming a request that was declined.
_Avoid_: Allowlist, exception list

**CI guide**:
A consumer's document for agents about its CI. Its fixed part holds the pointer to the catalogue, the CI goal and the CI principles, equal in every consumer, followed by the repository's own choices.
_Avoid_: Pointer document, ci.md

**Decision rule**:
The ordered steps in the catalogue by which an agent decides whether CI work switches a shared part on, uses the free job, files a request, registers a temporary local workflow or registers a workaround.
_Avoid_: Candidate rule, sharing policy

**Switch-over check**:
The hygiene check for temporary CI work that can be removed once the shared part or setting it waits for exists at `v1`.
_Avoid_: Adoption check, migration check

**Temporary workaround**:
A consumer's project or script that an existing shared part runs to compensate for a setting it lacks. Its registration names the open request and the setting it waits for.

**Validation caller**:
The caller of a consumer that has not adopted the pipeline: it runs the suite selection, calls the consumer's validation workflow with its shards, and gives the verdict. In the pipeline, the part `suite-selection` and the suite jobs take its place.
_Avoid_: Validate caller, validation.yml

**Validation workflow**:
A consumer's own workflow, of a consumer that has not adopted the pipeline, that runs its selected entry files, started only by the validation caller: in shard jobs, those of each platform on one runner label.
_Avoid_: Test workflow, called workflow

**Suite jobs**:
The shared workflow that runs a repository's selected entry files, in shard jobs on Linux and Windows, with the runner labels and setups that its suite list gives, for the suite selection in the pipeline and for the full recording.
_Avoid_: Validation workflow, test jobs

**Repository workflow**:
A workflow of this repository that is no shared workflow and no caller and that runs only for this repository, such as the pins updater, `promote-v1.yml` or the full recording of this repository's own suites.
_Avoid_: Shared workflow, internal workflow, maintenance workflow

### Shared parts

**Shared part**:
A part of Shared Workflows that a consumer can adopt, such as repository hygiene, Dependabot auto-merge or the suite selection, with its shared workflows and shared steps.
_Avoid_: Central part, shared component, offering

**Shared CI**:
All shared parts of Shared Workflows taken as one CI, which consumers call at `v1`.
_Avoid_: Central CI

**Part folder**:
The subfolder of `actions/` that holds one shared step: its composite action and the scripts and files it loads, and the consumer kit of its shared part where that kit lies.
_Avoid_: Part (for the folder), tool folder, Tool

**Catalogue**:
The one entry, read at `v1`, through which an agent in a consumer learns the decision rule, which shared parts exist with their configuration, the local workflow register and how to file a request.
_Avoid_: Registry, index, shared surface

**Shared surface**:
Everything a consumer can reach at `v1`: the shared workflows, the shared steps with the files they load, the catalogue and the consumer kits, which a move of `v1` compares.
_Avoid_: Central surface, public API

**Consumer kit**:
What an agent in a consumer needs to adopt one shared part, its templates and their explanation, kept with that part and apart from the documentation for maintaining the shared parts.
_Avoid_: Consumer documentation, setup template

**Pin source**:
The workflow of this repository at `v1` whose action pins a consumer copies into a consumer kit template, one named per template; it holds action pins, where the pins file holds tool pins.
_Avoid_: Pin file, pin reference

**Python tests**:
The shared part `python-test`, which runs the Python test suite of each configured project of a consumer with its standard test runner, pytest or unittest, one job per project, for a repository whose tests are too short for the suite selection to pay.
_Avoid_: Test workflow, Python CI, test job

**Pipeline**:
The shared workflow that the reading fixed caller calls: it reads the configuration file, runs the shared parts that apply and gives the verdict.
_Avoid_: CI workflow, main workflow

**Automation workflow**:
The shared workflow that the writing fixed caller calls: it runs the shared parts that write, such as Dependabot auto-merge, issue-title normalisation, the additions workflow and the full recording, each on its own event.
_Avoid_: Write pipeline, bot workflow

**Plan**:
The first job of the pipeline. It validates the configuration file, runs the **push lookup**, the shared lookup, hygiene change detection, suite selection and the light hygiene checks, runs the other hygiene checks too when no other job starts, and decides per pipeline part and per unit whether it runs and why: a check runs when a change or a moved digest since the commit that the run compares with can affect it and no passed result with the same inputs stands for it.
_Avoid_: Planner, setup job

**Schema fragment**:
The part of the configuration file's schema that one shared part contributes: its description and its values, that it always runs, or both.
_Avoid_: Part schema, sub-schema

**Free job**:
The shared part that runs a script of the consumer after a setup that Shared Workflows knows, with read permission only, for CI that no other shared part covers.
_Avoid_: Custom job, escape hatch, script job

**Hook**:
A setting of a shared part that names a script of the consumer that the part runs.
_Avoid_: Extension point, callback

**Request**:
An issue in a consumer, labelled `shared-ci`, that asks for a shared part or for inputs that an existing shared part lacks, or reports a fault of a shared part.
_Avoid_: Candidate report, shared-CI ticket

### The v1 channel

**v1 channel**:
The tag `v1` through which every consumer receives the shared surface: a change under its paths reaches a caller only when `v1` moves, and every move changes the later runs of every caller.
_Avoid_: Release, release channel, v1 branch

**Promotion**:
A move of `v1` forward to a descendant commit whose CI on `main` passed: by hand after the user's yes, or automatically, by `promote-v1.yml`, for a commit whose changes stay in the read class and for the updater App's pins pull request once the repository owner merged it. A move back to an earlier commit is a rollback.
_Avoid_: Release, publish, tag bump

**Promotion class**:
The class of a path of the shared surface that decides how a change to it is promoted: the read class automatically after the CI on `main`, the write class and the template class only by hand.
_Avoid_: Risk class, surface class

**Sweep**:
The search by hand, in the maintainer's terminal, through the owner's repositories, archived ones left out, for the consumers: each repository whose default-branch workflow files call a shared workflow at `v1`. No workflow or script of Shared Workflows runs it, and a move of `v1` sends no event to any repository.
_Avoid_: Scan, consumer search

**Pins file**:
The file `actions/repository-hygiene/pins.json`, which holds every exact version and sha256 of the tools that the shared workflows and shared steps install.
_Avoid_: Lock file, versions file, pins.json

**Updater App**:
The GitHub App whose installation token the workflows that propose or push changes use, so that their pull request or push starts CI: the pins updater, the specification updater, the full recording, the additions workflow and the rebuild workflow of the ETW consumer. Only its pins pull request lets `promote-v1.yml` move `v1`.
_Avoid_: Bot account, publication-checks App

**Platform digest**:
The SHA-256 (`platform:linux` or `platform:windows`) over what runs or checks every entry file on one operating system: the files of the recording step and the modules it loads there, of the ETW consumer only the committed build, and that system's job in `.github/workflows/suite-jobs.yml` without the steps that belong to one tool or language step. A change to a platform digest reruns only the units of that operating system and changes only their reuse keys.
_Avoid_: Shared digest, recording hash

**Tool digest**:
The SHA-256 (`tool:<name>`) over one tool that a suite job installs: its install steps in the suite jobs and, for a pinned tool with a verified download, the version and the SHA-256 sums of what is installed, never the installer's code. A change to a tool digest reruns only the units with a setup that names that tool and changes only their reuse keys.
_Avoid_: Shared digest, pin hash

**Pin digest**:
The SHA-256 (`pin:node`) over the version of the pinned Node.js in the pins file, which has no verified download. A change to it reruns only the units that state that **pinned tool**, not those whose setup installs a Node.js version of its own.
_Avoid_: Tool digest, version hash

**Language-step digest**:
The SHA-256 (`language:<name>`) over what one shared language step runs: its folder without the consumer kit, the installer scripts it imports, and its pinned tool entries in the pins file (such as `ruff` and `mypy` for `language:python`). A change to a language-step digest reruns that language step and the pipeline parts that run it, and changes no test unit's digest.
_Avoid_: Shared digest, linter hash

**Part digest**:
The SHA-256 (`part:<name>`) over what one pipeline part's job runs: its shared folder without the consumer kit, its plan-set time limit (`actions/pipeline/timeouts.json`), `actions/pipeline/schema/v1/setups.json` for `part:custom`, and its job in the pipeline workflow with the workflow's lines before its jobs. A change to a part digest reruns only that part.
_Avoid_: Shared digest, pipeline hash

**Hygiene-check digest**:
The SHA-256 (`hygiene:<name>`) over what one hygiene check of the pipeline runs: its scripts, the pin entries of its tools in the pins file (ShellCheck included for actionlint), the shared steps of the checks that install a tool, and the job or step that runs it in the pipeline workflow with the workflow's lines before its jobs, plus `hygiene:zizmor-policy` over the shared zizmor policy for a consumer without its own zizmor configuration. A change to a hygiene-check digest reruns only that hygiene check.
_Avoid_: Shared digest, hygiene hash

### Sync

**Sync**:
The comparison of every reachable consumer's fixed callers, CI guide, generated Dependabot configuration, workflows and settings with the templates at `v1`, which proposes the files that differ and reports settings differences and unwanted workflows.
_Avoid_: Drift fix, rollout, propagation

**Sync pull request**:
The pull request that the sync opens in a consumer with the templates' content of the files that differ, set to merge itself once its checks pass.
_Avoid_: Drift pull request, update pull request

**Local mode**:
The sync run with the owner's own login on the maintainer's machine, which also corrects settings that differ and makes a consumer's adoption pull request.
_Avoid_: Manual sync, admin mode

**Sync App**:
The GitHub App whose installation token the sync uses in the management repository, installed on the consumers it keeps equal and never on Shared Workflows.
_Avoid_: Updater App, bot

**Management repository**:
The private repository that only runs the sync and the measurement on a schedule and holds the keys of their Apps.
_Avoid_: Admin repository, control repository, sync repository

### Measurement

**Measurement**:
The scheduled run in the management repository that incrementally records every consumer's runs, reports per repository how far CI meets the goal, and opens one issue at a time for each missed target, missing workflow and red default branch.
_Avoid_: Metrics run, CI statistics

**Measurement App**:
The GitHub App whose installation token the measurement uses, which may only read the consumers' runs.
_Avoid_: Sync App, metrics bot

### Checks

**Shared check**:
A check that applies to every repository with a given property, such as all repositories, one language or one file kind, and that only Shared Workflows holds; a check that applies to one repository's product stays in that repository.
_Avoid_: Central check, common check, generic check

**Language step**:
The shared step that runs the shared checks of one language in a job that has installed that language's toolchain: the job of the shared part `python-verify` in the pipeline, or a consumer's own job.
_Avoid_: Lint job, language job, language workflow

**Floor**:
The checks that every pull request runs, whatever it touches: the convention checks of its branch name, commit subjects and title, in a public repository the check of its references to the owner's repositories that are not public, and the credential scan, which also runs on every other event.
_Avoid_: Baseline checks, always-on checks

**Check name**:
The name `<caller job> / <shared job>` that the check of a job in a shared workflow carries in a caller and by which a ruleset requires that check.
_Avoid_: Status check name, job name

**Verdict**:
The one check that a repository requires, given by the pipeline as `ci / verdict`: it passes only when the plan succeeded with a valid plan output and every planned check passed or took over a pass. A planned check that fails, ends skipped, times out or never starts makes it red, an unplanned check counts as not run, and a cancelled run gives no verdict.
_Avoid_: Status check, gate job

**Gating check**:
A check the verdict stands for, on a proposed change and on the default branch alike: a green verdict means that it passed, took over a pass, or would pass if it ran.
_Avoid_: Blocking check, required check

**Departure**:
A use of shared CI that does not meet a principle the shared code can check, such as a check whose inputs are not declared; reported while the check still runs.
_Avoid_: Violation

### Runs

**Tested tree**:
The tree that a pull-request run checked out: the head merged with the base at the moment of the run.
_Avoid_: PR tree, head tree

**Tested state**:
What a pull-request run keeps of what it tested: its head, the base it was merged with and the tested tree, which the push lookup reads for that pull request's merge.
_Avoid_: PR record, checkout log

**Default-branch record**:
What runs on the default branch keep of their passed units and parts and the digests they ran under, with the **last passed commit** and its tree; pull requests may take over passes from it and never write it.
_Avoid_: Main cache, base record

**Dispatch run**:
A run on the default branch that a `repository_dispatch` event starts and that selects and checks as a push of one commit would: a `dependabot-merged` run on the commit of a Dependabot merge, which Dependabot auto-merge starts in its own repository.
_Avoid_: Repository dispatch, triggered run

**Push lookup**:
The step of a push run or a dispatch run that reads the structured tested-state record of the pull-request run that tested the commit it runs on, finds the **last passed commit**, counts any fallback by reason, and names its case, `identical`, `behind`, `pull-request` or `own`. No case alone makes a run skip a check.
_Avoid_: PR lookup, merge lookup

**Landing**:
A change that reaches the default branch, by a push or by a merge that a **dispatch run** checks, together with the run that checks it there.
_Avoid_: Default-branch push, merge run

**Landing base**:
The commit that a push lands on: the push's previous head, or the commit's first parent when the push has no previous head or the run is a dispatch run.
_Avoid_: Push base, before commit

**Last passed commit**:
The newest commit on the default branch, at or before the **landing base** of a run, whose own run gave a green **verdict**; the run selects its checks over every change since it.
_Avoid_: Last green commit, passed base

**Suite selection**:
The shared step that decides, from a change and the suite list, which units run and which reuse a passed result.
_Avoid_: Test impact analysis, path filter, derivation

**Unit**:
What the suite selection runs, skips or reuses as one: a suite, or an entry file of a suite selected per entry file.
_Avoid_: Job, test case

**Reuse**:
Taking the passed result of a unit or a pipeline part instead of running it again, when everything that result depends on equals the run that passed.
_Avoid_: Cache hit, skip

**Declared input**:
A file on which the result of a pipeline part depends and that the part's configuration names, by a pattern or through the project, folder, script or dependency file it states.
_Avoid_: Explicit input, stated input

**Implied input**:
A configuration file on which the result of a pipeline part depends because its tools look for that name by themselves, in a project's folder or a parent of it, without the configuration naming it. It counts whether or not the file exists, since adding it changes the result.
_Avoid_: Automatic input, default input

**Fallback**:
Selecting more than a change needs because selection lacks what it needs to decide, such as running a check with unknown inputs on every change; each fallback is counted by its reason.
_Avoid_: Run-all, safety net

**Avoidable work**:
A run of a unit or a pipeline part that a passed result with the same inputs of its own could have replaced, or that started only through causes that each are avoidable on their own: shared CI digests that moved since the last passed commit, digests that could not be compared, unknown inputs, or a second run of the same event. A **full recording** and a manual re-run are none.
_Avoid_: Waste, redundant run, unnecessary run

**Accepted risk**:
A named case in which a green verdict can be wrong, accepted because preventing it costs more than it guards against. The accepted risks are the only exceptions to a trustworthy verdict.
_Avoid_: Known gap, waiver

### Suites

**Suite**:
A named set of entry files with one subject and one command, which the suite selection runs as a whole or, for a suite selected per entry file, per entry file.
_Avoid_: Test group, job

**Suite list**:
The file of a repository that names every suite with its entry files, its command, the setups it needs, the duration estimate of each entry file and what it is selected on.
_Avoid_: Suite file, suites.json

**Setup**:
A named step that a job runs before its entry files or its script, such as installing a toolchain or dependencies or building, which a suite, one of its entry files or the free job needs.
_Avoid_: Install step, prepare step

**Pinned tool**:
A tool whose exact version the pins file holds. The suite jobs give Node.js and Gitleaks as a setup at that version when the configuration file names them under `pinned-tools` of the suite selection.
_Avoid_: Shared tool, built-in setup

**Entry time**:
The time one run of an entry file takes under the recording step, which the run measures. Applied additions and the full recording turn it into a duration estimate.
_Avoid_: Duration, test time

**Duration estimate**:
The entry time stored in the suite list for an entry file. Applied additions (raw entry time, without speed correction) and the full recording (speed-corrected over clean entry files, or raw without speed correction when upgrading the scale version) renew it for each entry file that exited with 0 when absent or differing by more than 25%.
_Avoid_: Duration, test timing

**Fixed cost**:
The time from trigger to verdict of a run outside the planned estimate of the shard job that finishes last, excluding the Python language step (whose allowance is reserved separately).
_Avoid_: Overhead, runner overhead

**Shard**:
A share of the selected entry files of one platform, with the setups they need, sized so that its estimated time stays under that platform's bound; one shard job runs it.
_Avoid_: Partition, batch, chunk

**Shard job**:
The job that runs the entry files of one **shard**, in a validation run or a full recording.
_Avoid_: Runner, worker, test job

**Speed factor**:
How much slower or faster one shard job ran in a full recording than the duration estimates expect: the median ratio of its clean entry files' entry times to their stored estimates, or 1 when it has no such entry file.
_Avoid_: Machine speed, runner speed

**Corrected value**:
An entry file's entry time in a full recording divided by the speed factor of its shard job, which is what the full recording compares with the stored duration estimate.
_Avoid_: Adjusted duration, normalised time

**Entry file**:
A file that a suite starts directly, such as a test module, a script or a test project, whose reads a recording keeps apart from those of the suite's other entry files.
_Avoid_: Entry

**Suite selected per entry file**:
A suite whose entry files are each selected on their own reads, so that a run starts only the entry files a change reaches.
_Avoid_: Partial suite, split suite

### Tests

**Real-command test**:
A test that starts the code under test as its own process, the way a user or CI starts it.
_Avoid_: End-to-end test, integration test, slow test

**In-process test**:
A test that calls the code under test inside the test's own process.
_Avoid_: Unit test, fast test

**Shared-host test**:
A test that hands the code under test to a long-lived process that many tests share, instead of starting it as its own process.
_Avoid_: In-process test, batch test, warm test

**ETW access setup**:
The one-time setting, made from an elevated shell and undone by its own restore, that lets one local account start the recording step's live ETW session without elevation: membership of Performance Log Users and access to the kernel file, kernel process and system trace providers.
_Avoid_: ETW permissions, admin setup, elevation setup

### Reads

**Recording**:
The files, directory listings and existence probes that a suite's entry files and the setup steps of the job that runs it make during one run, as the operating system reports them, together with the module lookups that an interpreter reports for them.
_Avoid_: Trace, recorded derivation, dynamic derivation

**Recording step**:
The shared step that records what a job's entry files and setups read, and compares that recording with the stored lists.
_Avoid_: Tracer, recorder

**Full recording**:
The periodic run that records every entry file of a repository, replaces the stored lists of each clean entry file, and renews the duration estimate of each entry file that exited with 0, while every other entry file keeps its stored lists or estimate; its close fails visibly and opens no pull request when a shard result is missing, applies complete suites, and reports partly recorded suites whose lists stay.
_Avoid_: Re-seed, seeding, full trace

**Incomplete recording**:
A Windows recording of a setup or an entry file that shows that reads are missing from it or leaves open whether a read is its own, or one of an entry file whose stated setup has such a recording; it is no evidence about the entry file.
_Avoid_: Partial recording, lossy recording

**Clean entry file**:
An entry file that exited with 0 and whose test report in an accepted format (unittest, framed or quiet pytest, or complete TAP) shows no skipped or deselected test, and which has no incomplete recording; only a clean entry file can replace its stored lists or enter a shard job's speed factor.
_Avoid_: Passing entry file, green entry file

**Stored lists**:
The path list, directory memberships, existence reads and lookup directories that the suite list holds for a suite or an entry file, written from recordings; applying a complete pull-request run replaces them for each clean entry file (and for a pooled suite when every entry file ran clean), while an incomplete run only adds to them, and the full recording refreshes every suite periodically.
_Avoid_: Read lists, path lists (for all of them)

**Addition**:
A read in a recording that the stored lists do not hold; the recording step reports it, and the change adds it to the lists.
_Avoid_: New read, missing path

**Additions workflow**:
The shared part of the automation workflow, switched on in a consumer's configuration file and in Shared Workflows itself, that applies the additions of a validation run to the suite list. After a failed pull-request run it commits the change as the Updater App onto the reporting branch, once per push; when it cannot, it comments with the manual route, a start by hand with the run id, which proposes the change as a pull request onto that branch.
_Avoid_: Apply workflow, apply-additions.yml

**Rebuild workflow**:
The workflow of Shared Workflows that rebuilds the ETW consumer for a Dependabot pull request that changes the consumer's source. After a failed pull-request run it commits the rebuilt consumer and that run's additions as the Updater App onto the pull request's branch, once per push; when it acts and commits nothing, it comments with the additions workflow's manual route.
_Avoid_: ETW rebuild, rebuild-etw-consumer.yml

**Setup read**:
A read that a step before the suites of a job makes, such as installing dependencies or building, and that belongs to the path list of every suite and entry file that needs the step.
_Avoid_: Global input, build read

**Path list**:
The patterns of the files whose content a suite reads, stored in the suite list and produced from recordings.
_Avoid_: Paths, read list

**Directory membership**:
The names that a directory, or a pattern over names, holds, as a suite reads them: adding, removing or renaming a matching name selects the suite, and a content change does not.
_Avoid_: Directory listing, glob read

**Existence read**:
Whether one path exists as a file or a directory, as a suite reads it: only its appearing or disappearing selects the suite.
_Avoid_: Existence predicate, existence check

**Module lookup**:
A module name that an interpreter looked for in a directory of its module search path without finding a module or package of that name there, a namespace portion counting as not found, as a suite reads it: adding a file or directory there that can carry that module name selects every suite that looks up modules in that directory.
_Avoid_: Import probe, shadow read

**Lookup directory**:
A checkout directory in which a suite, or an entry file of a suite selected per entry file, looks up modules, as its lookup reports name it.
_Avoid_: Search directory, import directory

**Lookup report**:
What an interpreter reports for each of its processes: the directories that its module resolution lists and the module names that it looks up in each, found or not. A recording takes its module lookups from it.
_Avoid_: Import trace, import log

**Extra read**:
A read that no recording sees, stated in the suite list by the change that adds the read, beside the recorded reads, as content patterns, directory memberships or existence reads.
_Avoid_: Extra paths, manual path
