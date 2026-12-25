# The suite jobs run entry files in timed shards on both platforms

The suite jobs, the shared workflow `suite-jobs.yml`, run the selected entry files for the suite selection in the pipeline and for the full recording, in one shard job per shard. A Linux shard runs its entry files two at a time and a Windows shard one at a time, because several Windows entry files read the live process list or measure waiting time, which a second entry file on the same machine disturbs. `select` sizes the shards of each platform from the stored duration estimates so that each shard's estimated time stays under that platform's bound, so a run that selects most entry files takes about as long as its largest shard instead of its slowest job. In a consumer, a pull-request run that selected every suite took 5 min 19 s, with its jobs between 170 s and 285 s, while each job ran its entry files one after another.

Every shard job runs on the one runner label that the suite list gives for its platform. A shard holds entry files of any suite, so a shard job runs only the setups its entry files state, each setup one script that the suite list names, and no step of the suite jobs is gated on a suite. A change to a step of the suite jobs that applies before or while its entry files run therefore runs every suite of its platform, unless the step serves one tool: a step whose condition requires a tool, such as one that installs Python, reruns only the entry files that use the tool. A change to a setup's script runs the entry files that state its setup.

A consumer's own validation workflow in an earlier form, the sharded copy of the consumer kit or one job per suite group with a gate per suite, keeps working at `v1`, because `select` still reads its gates.

## Considered Options

- One Windows job for every selected Windows entry file (previous approach) starts one Windows runner per run, but its time grows with every Windows test, and it can finish after every Linux shard and so hold up the verdict.
- One job per suite group, each with its own runner label and gates per suite, lets a change to one suite's step run only that suite, but a run that selects most suites takes as long as the slowest group, and each consumer balances its groups by hand.
- Several runner labels per platform would let suites choose their own image, but the runner label is part of the reuse key, and no consumer of the suite selection uses more than one label per platform, service containers, a job container or a matrix of its own.
