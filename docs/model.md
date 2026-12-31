# How trust-path finds paths

trust-path reads every `*.yml` and `*.yaml` file directly in `DIR/.github/workflows`, or with
`--ref REF` the same files as they are in git at `REF`. It does not run anything (except git, with
`--ref`), contact GitHub or read files outside that directory. Local reusable workflows are read
from the same place: with `--ref`, at `REF`.

## Runs that carry untrusted input

A workflow is analysed once for each way it can run with untrusted input. This is the first part
of the record's source field, before the last `:`.

| Source prefix | Meaning |
| --- | --- |
| `pull_request_target`, `issues`, `issue_comment`, `pull_request_review`, `pull_request_review_comment`, `discussion`, `discussion_comment` | The workflow has this trigger. These runs get the base repository's secrets and token, and anyone who can open an issue, comment or pull request controls part of the event. |
| `T@A>workflow_run` | The workflow has a `workflow_run` trigger naming workflow `A` (matched by its `name:`, or its path when it has none), and `A` has trigger `T`. `T` is one of the triggers above, or `pull_request`: a `workflow_run` run gets secrets and a write token even when the run that triggered it did not. |
| `…@A>workflow_run@B>workflow_run` | A chain: `B` is itself run by `workflow_run` from an untrusted run of `A`. Chains of any length are followed, although GitHub runs at most three levels; a workflow already in the chain is not entered again. |
| `unknown@NAME>workflow_run` | The `workflow_run` trigger names a workflow that no file in the directory has. It is reported as untrusted rather than skipped. |
| `…@C>workflow_call` | The workflow is a local reusable workflow, called by `uses: ./.github/workflows/...` from workflow `C` running with untrusted input. The called workflow sees the caller's event. |

Other triggers, such as `push`, `pull_request`, `workflow_dispatch`, `repository_dispatch` and
`schedule`, are not sources on their own: their event data comes from people with write access or
from GitHub, and `pull_request` runs for fork pull requests get no secrets and a read-only token.

## Where untrusted input enters a job

Within each run, trust-path finds the steps where untrusted input enters a job. This is the part
of the source field after the last `:`.

| Source suffix | Meaning |
| --- | --- |
| a context name, such as `github.event.issue.title` | The step's `run:` or `with:` uses this context in a `${{ }}` expression, and the trigger lets an outsider set it. A context assigned to an environment variable in `env:` is not an entry by itself, because the script receives the text as data; it is an entry at a step whose `run:` or `with:` expands that variable with `${{ env.NAME }}`, or whose `run:` passes the variable to `eval` or `sh -c`, or writes it to `GITHUB_ENV`, on the same line. The list is in `UNTRUSTED_CONTEXTS` in `trust_path/analyze.py`. A context in the workflow's or job's `env:` enters at the job's first step. |
| `inputs.NAME` | In a called workflow, an input the caller set from untrusted input. |
| `with.NAME` | A call to a reusable workflow in another repository with an input set from untrusted input. |
| `checkout of pull request head` | `actions/checkout` with a `ref:` or `repository:` that names the pull request's head (`head.sha`, `head.ref`, `head_ref`, `head_sha`, `head_branch`, `head.repo`, `head_repository`, `merge_commit_sha`, `refs/pull/`), written out or as the output (`steps.ID.outputs.NAME`) of an earlier step of the job that carries one: an action given such a value in `with:`, or a `run:` line that writes one to `GITHUB_OUTPUT`, directly or through a variable from the step's `env:`. Outputs pass through any number of such steps, and through the outputs of jobs that the job needs (`needs.JOB.outputs.NAME`). Not an entry when the checkout writes only documents: `sparse-checkout-cone-mode: false` and every `sparse-checkout` pattern names one `.md`, `.txt` or `.rst` file (in cone mode, the default, every top-level file is checked out too). |
| `fetch of pull request head` | A `run:` with `gh pr checkout`, `refs/pull/` or `pull/${{`. |
| `artifact from upstream run` | In a `workflow_run` run, `actions/download-artifact` with a `run-id` input, or `dawidd6/action-download-artifact`. Without `run-id`, `actions/download-artifact` reads the current run's own artifacts. |
| `changed file names` | The step's `run:` or `with:` expands an output of an earlier step that lists the files a pull request changes (`tj-actions/changed-files`, `Ana06/get-changed-files`, `jitterbit/get-changed-files`), or of an earlier `run:` that writes to `GITHUB_OUTPUT` a list from `git diff --name-only` or `--name-status`, or `gh pr diff --name-only`, after the job has checked out or fetched the pull request's code. The pull request's author chooses those names. Outputs that are counts or true/false values are not entries, and neither is an output assigned to an environment variable. |
| `step output of pull request head.ref` (or `head.label`, `title`, `body`) | In a run started by an untrusted trigger, the step's `run:` or `with:` expands an output that an earlier `actions/github-script` step set with `core.setOutput` from that field of a pull request, issue or comment, directly or through a variable the script assigns it to. |
| `event text read by agent` | An AI agent action (list below). These actions can read the triggering issue, comment or pull request themselves, through the event or their tools, so trust-path treats them as receiving untrusted text in any untrusted run. |

Names in `${{ }}` expressions are matched in any letter case, as `github.event.Comment.Body` and
`github.event.comment.body` are the same context. Records give `github` names in lower case.
An expression reads a context as GitHub does: it ends at the first `}}` outside a `'...'` string
literal, and spaces may stand around a `.`. An object that holds an untrusted field, as in
`toJSON(github.event.issue)`, and a key computed at run time, as in `github.event.issue[matrix.key]`
(given as `github.event.issue.*`), count as that field. The same holds for `inputs` and `inputs[...]`
when an input is untrusted.

Under `pull_request_review` and `pull_request_review_comment`, only the review and comment text
count: pull request fields and head checkouts are written by the pull request's author, and runs
for fork pull requests get no secrets and a read-only token.

## What untrusted input reaches

Once untrusted input enters a job at a step, trust-path treats that step and every later step of
the same job as reached: they share one runner, one workspace and one token. Other jobs are
reached only through job outputs, described below. The sink field names what is reached:

| Sink | Reported at |
| --- | --- |
| `secrets.NAME` | Each reached step whose `run:`, `with:` or `env:` uses it. A secret in the workflow's or job's `env:` is reported at the entry step. A secret given to `actions/checkout` as `token:` is kept in the checkout's git configuration unless `persist-credentials: false` is set, so it is reported at the first step after the checkout that untrusted input reaches. `secrets.*` means the whole context (`toJSON(secrets)` or a computed key). In a called workflow, only the secrets the caller passes (or all, with `secrets: inherit`), plus `GITHUB_TOKEN`. |
| `permissions.SCOPE:write` | The entry step, for `actions`, `checks`, `contents`, `discussions`, `id-token`, `issues`, `packages`, `pull-requests`, `security-events` and `statuses` set to `write` (or `write-all`) on the job, or on the workflow when the job sets none. A called workflow without permissions uses the calling job's. `issues` and `discussions` count because injected text written there (a comment, a label, a new issue) is read by other workflows and AI agents that run on issue and discussion events, so it can travel on from there. `checks` and `statuses` count because they can post a passing result for a required check on any commit, so a pull request can be merged without its checks passing. `security-events` counts because it can dismiss code scanning alerts. |
| `permissions:default` | The entry step, when neither the job nor the workflow (nor the caller) sets `permissions:`. The token then has the repository's default permissions, which the workflow files do not show and which can include write access. |
| `environment:NAME` | The entry step, when the job has `environment:`. |
| `agent:OWNER/REPO` | A reached AI agent action that holds a credential: a secret in its `with:` or `env:` or the job's `env:`, or `id-token: write`. |
| `secrets:inherit` | `secrets: inherit` on a call to a reusable workflow in another repository. |

### Job outputs

A job output (`outputs:` on a job) carries untrusted input to the jobs that need it when its value
is set from an untrusted context, from the output of a job it needs that carries untrusted input,
or from a step output (`steps.ID.outputs.NAME`). A step output carries every source that entered
the job at or before that step, because the step is reached, and every untrusted environment
variable the step's `run:` writes to `GITHUB_OUTPUT` on the same line. In a later job,
`${{ needs.JOB.outputs.NAME }}` is then an entry like the context it carries, with the original
context as the source: at a step whose `run:` or `with:` expands it, or, through `env:`, at a step
that expands, evaluates or writes the variable to `GITHUB_ENV`. Outputs pass through any number of
jobs. The outputs of a call to a reusable workflow are not followed.

For a call to a reusable workflow in another repository, which trust-path cannot read, the step
field is the `uses:` value, and the records list the secrets and permissions the call passes when
one of its inputs is set from untrusted input.

### Composite actions

When a step calls a composite action, the steps of the action are read after it as part of the
job, with the action's inputs replaced by what the caller passes, or by their defaults. The rules
above and below then apply to them: a context pasted into a `run:` inside the action is an entry,
and a secret passed to the action is a sink at the step inside that receives it. In a record for
such a step, the step field is `CALLING STEP > STEP`, and when the input enters inside an action,
the detail ends in `in action FILE`. What the calling step itself passes in is reported once, at
that step.

The repository's own actions (`uses: ./path`) are always read, from the directory or, with
`--ref`, from git. Actions of other repositories are read with `--fetch-actions`, and the file is
then given as the `uses:` value. AI agent actions in the list below are not opened, as they are
modelled. What an action returns in its
`outputs:` is followed to the steps and job outputs that read it. Actions may call other actions, up to 10 deep and 1,000 steps in a job. An action that
cannot be read is named like a refused workflow file, and the exit status is 2.

This is the flaw behind the malicious ultralytics releases of December 2024: the workflow called
`ultralytics/actions`, which pasted the name of the pull request's branch into `git pull`.

### The Actions cache

A run of a `pull_request_target`, `issue_comment`, `workflow_run` or other untrusted trigger
belongs to the default branch, so the caches its jobs save can be restored by later runs on that
branch. Since 26 June 2026 GitHub lets such a run only read that cache
([announcement](https://github.blog/changelog/2026-06-26-read-only-actions-cache-for-untrusted-triggers/)),
unless the workflow or the job sets
[`cache-mode`](https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching)
to `write` or `write-only`. trust-path therefore reports a cache path only from a job that sets
one of these, a job's value overriding the workflow's. A value it cannot read, such as an
expression, counts as able to save. A job whose own `cache-mode` is `none` or `write-only` cannot
restore a cache and is not reached. `--cache-mode-default write` applies the rule from before that
date, when a run without `cache-mode` could save. With `--forge gitea` or `--forge forgejo` every
run can save, and `cache-mode` is not read.

When a job that can save checks out or fetches pull request code (the head-code entries above),
the cache steps that follow the entry can save whatever that code leaves behind. trust-path then
follows the cache to every job, in a workflow triggered by `push`, `schedule`,
`workflow_dispatch`, `release`, `merge_group` or `repository_dispatch`, that uses the same cache
step. That job's credentials are the sinks: its permissions, environment and secrets, and the
secrets of the cache step and every later step. The step field is the cache step, the source is
`TRIGGER@WRITER>cache:ENTRY`, and the detail is `cache step NAME`.

A cache step is `actions/cache` (save, restore or both), a setup action with a `cache` input
(`actions/setup-node`, `setup-python`, `setup-go`, `setup-java`, `setup-dotnet`,
`ruby/setup-ruby`), or any other action except `actions/checkout`, the artifact and Pages
actions, `actions/github-script` and `actions/labeler`. trust-path does not read an action's
code, and a shared setup action is where projects usually keep their caches. Two steps share a
cache when they use the same action (owner, repository and path, ignoring `@ref`); the cache
keys are not compared.

An AI agent action is also a writer when anyone can start it (`gate=anyone` or `gate=none`), no
`if:` tests who started the run, and it may run shell commands: `Bash` without a command pattern
in `allowedTools`, `--dangerously-skip-permissions`, or a Codex `sandbox` of `workspace-write` or
`danger-full-access`. Code it runs can save any cache entry with the job's cache token, so it
reaches every job above with an `actions/cache` step, a setup action with a `cache` input, or an
action from the repository itself (`./`). The source ends in `cache:event text read by agent`.
This is the second step of the Cline compromise of February 2026: the issue triage agent poisoned
the cache that the nightly publish workflow restored.

This is the path of the TanStack worm of May 2026: `bundle-size.yml` ran fork code under
`pull_request_target`, the shared setup action saved the poisoned cache, and `release.yml`
restored it on a push to `main` with `id-token: write`. The benchmark runs trust-path on
TanStack/router at the commit before the attack, with `--cache-mode-default write`, as GitHub
worked then.

## AI agent actions

The actions trust-path treats as AI agents, each checked to exist on GitHub on 19 November 2026:

- `actions/ai-inference`
- `anthropics/claude-code-action`
- `anthropics/claude-code-base-action`
- `google-github-actions/run-gemini-cli`
- `openai/codex-action`
- `warpdotdev/oz-agent-action`

Matching is on `owner/repo`, case-insensitive, at any version.

### Agent detail

A record whose source is `event text read by agent`, or whose sink is `agent:OWNER/REPO`, carries
in its `detail` field what the workflow sets on that agent action. The values are the workflow's
own settings, copied as written. They are not a judgement of whether the path can be exploited.

| Part | Meaning |
| --- | --- |
| `gate=write-access` | `anthropics/claude-code-action` and `openai/codex-action` run only for users with write access unless an input opens them. That input (`allowed_non_write_users`, `allow-users`) is not set. A user with write access can still start the agent on text someone else wrote. |
| `gate=anyone` | The input is `*`: any user can start the agent. |
| `gate=listed-users` | The input names users. |
| `gate=expression` | The input is a `${{ }}` expression, which trust-path does not evaluate. |
| `gate=none` | `actions/ai-inference`, `anthropics/claude-code-base-action` (also as `anthropics/claude-code-action/base-action`) and `google-github-actions/run-gemini-cli` have no input or check of their own for who starts them: whoever can trigger the workflow starts the agent. |
| `gate=not-modelled` | Another agent action; trust-path does not know how it decides who may start it. |
| `allowed_bots=`, `allow-bots=`, `allow-bot-users=` | The inputs that let bots start the agent without write access, when set to anything but empty or `false`. |
| `if=author_association`, `if=actor`, `if=actor+author_association` | The job's or the step's `if:` condition tests the author's association with the repository (`author_association`) or a user name (`github.actor`, `github.triggering_actor`, `sender.login`, `user.login`). The condition is not evaluated: it may restrict who starts the agent, or another part of it may still let everyone through. |
| `allowedTools=`, `disallowedTools=`, `permission-mode=`, `dangerously-skip-permissions` | The matching flags in `claude_args` of an Anthropic action. `tools=action-default` when none is set. `settings=set` when the `settings` input is used, which can also change permissions. |
| `sandbox=`, `permission-profile=`, `safety-strategy=` | The matching inputs of `openai/codex-action`. `sandbox=action-default` when unset; `safety-strategy=drop-sudo` is the action's default. |

The input names and defaults were read from each action's `action.yml` on 20 November 2026, the
inputs for bots and the code of the write-access check on 31 December 2026. The
actions listed under `gate=none` were checked on 20 November 2026: no gating input in `action.yml` and no
author or permission check found in their code. Checks done by earlier steps are not read.

## YAML

trust-path reads workflows with its own reader for the YAML that workflows use: block mappings and
sequences, plain and quoted scalars (also over several lines, with escaped line breaks in
double-quoted scalars), `|` and `>` block scalars with `-` or `+` and an indentation indicator such
as `|2` or `>1-`, flow collections such as `[a, b]` and `{a: b}`, anchors (`&name`) with aliases (`*name`) on block
values and sequence items, comments and a leading `---`.
Every value is read as text.

It refuses a file, naming it and the line (exit status 2; the other files are still read), that
has tags (`!`), merge keys (`<<`), complex keys (`?`), an anchor or alias on a mapping key or inside a
flow collection, an alias with no anchor before it, aliases that expand to more than 100,000 values, directives
(`%`), several documents in one file, the characters U+0085, U+2028 and U+2029 (some YAML readers
end a line at them and others do not, so a comment can hide a trigger from one of the two), tabs in indentation, duplicate keys, a block scalar line less
indented than its block, unknown escapes in double-quoted scalars, nesting too deep to read (about
a thousand levels) and flow mapping keys without a `:`. It never guesses at a construct it does not
read.
