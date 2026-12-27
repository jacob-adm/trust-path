# Limitations and security

## What trust-path reads and does

- It reads the files directly in `DIR/.github/workflows` and the `action.yml` (or `action.yaml`)
  of the repository's own actions that the reported workflows call (`uses: ./path`), and nothing
  else. It never follows a symbolic link or a path out of `DIR`. It does not run workflows or
  actions, and writes nothing but its output.
- It contacts nothing unless `--fetch-actions` is given. It then requests the `action.yml` of
  each action those workflows call in another repository from `raw.githubusercontent.com`, over
  HTTPS and without credentials. The requests name the actions, so GitHub can see which ones are
  asked for. Redirects are not followed, and nothing fetched is stored or run.
- It runs git only with `--ref REF`: `git rev-parse` to check that `DIR` is a repository and `REF`
  names a commit, `git ls-tree` to list `.github/workflows` at that commit and `git cat-file` to
  read each file. git is started without a shell, with `LC_ALL=C`, in `DIR`; nothing is checked
  out and the working tree is not read or changed. git's own configuration for that repository
  still applies to these commands, but git may not fetch, because that can run commands the
  configuration names. In a partial clone (`git clone --filter`) with a workflow file missing,
  `--ref` exits 2; run `git fetch --refetch --no-filter` there first.
- It reports. It does not change workflows, block merges or decide whether a path is exploitable.
  A record means untrusted input can reach the sink under the rules in
  [How trust-path finds paths](model.md); whether that is a problem depends on what the steps do.

## What it does not see

- **Settings outside the files.** The repository's default token permissions, which secrets
  exist and where (repository, organisation, environment), environment protection rules, and the
  setting that sends secrets to fork pull request workflows in private repositories. Also the
  Actions event policy: since 2 December 2026 GitHub blocks `pull_request_target` in public
  repositories unless a policy allows it
  ([announcement](https://github.blog/changelog/2026-11-02-pull_request_target-blocked-by-default-december-2)).
  trust-path reports a `pull_request_target` path whether or not the workflow is allowed to run.
- **The code of actions.** The steps of composite actions are read (see
  [Composite actions](model.md#composite-actions)), those of other repositories only with
  `--fetch-actions`. JavaScript and Docker actions, and the scripts a composite action runs, are
  not, so an action that reads the event payload itself is only modelled for the AI agent actions
  listed in [How trust-path finds paths](model.md). A local action that is not in the repository,
  because an earlier step puts it there, is passed over without a message. The cache rules look at
  the workflow's own steps only, not at those inside an action.
- **Moving refs.** `--fetch-actions` reads an action as it is now. If a step names a branch or a
  tag, the action can be different when the workflow runs.
- **Scripts that read the event themselves.** An `actions/github-script` step that holds a secret and
  reads the title or body from the event payload in its own code is not reported, unless an
  untrusted expression is pasted into it or it sets a step output from that text (see
  [How trust-path finds paths](model.md)). Reporting every such step that holds a secret was
  measured on the 100 repositories of `benchmark/popular.json` with 0.11.0: it would add 342
  records to the 175 there now. 148 of the 188 steps are in generated workflow files. The scripts of
  the other 40 were read: none visibly runs the outsider's text as code, and 14 load a script file
  from the repository, which trust-path does not read.
- **Reusable workflows in other repositories.** It reports what a call passes to them, but does
  not follow the call.
- **Data passed between jobs other than job outputs.** Job outputs are followed (see
  [Job outputs](model.md#job-outputs)), except the outputs of a call to a reusable workflow.
  Artifacts within a run are not followed. Caches are followed from a job that runs pull request
  code to a default-branch job that uses the same cache step (see
  [The Actions cache](model.md#the-actions-cache)); cache keys are not compared, and pull request
  code that writes the cache without a cache step in its job, for example through the runner's
  cache token, is not modelled.
  A runner provider that replaces GitHub's cache with its own may not make it read-only for untrusted
  runs; for such a repository use `--cache-mode-default write`.
- **Unsafe use of an environment variable.** Untrusted text assigned to a variable in `env:` is
  reported only where a `run:` line names the variable together with `eval`, `sh -c` (or `bash`,
  `dash`, `ksh`, `zsh`) or `GITHUB_ENV`. The check reads lines, not shell syntax: it misses a
  variable copied to another variable first, or passed to a script or another interpreter that
  evaluates it, and it reports a variable on such a line even when it is a safe positional argument
  (`sh -c 'echo "$1"' _ "$TITLE"`).
- **Indirect flows inside a job.** Values written to `GITHUB_ENV`, `GITHUB_OUTPUT` or files are not
  tracked one by one. Instead, every step after the entry step in the same job counts as reached.
- **Conditions.** `if:` conditions, branch filters and `types:` filters are not evaluated, so a
  path guarded by a condition is still reported.
- **The checkout default.** `actions/checkout` v7 refuses fork pull request code under
  `pull_request_target` and `workflow_run` unless `allow-unsafe-pr-checkout: true` is set. trust-path
  reports a head checkout whatever the version and setting.
- **`workflow_run` names.** The `workflows:` list is matched exactly against workflow names; glob
  patterns are not expanded. A name with no match is reported as `unknown@NAME`.
- **Context list.** Untrusted contexts and AI agent actions come from fixed lists in
  `trust_path/analyze.py`. A context or agent action not in a list is not reported.

## YAML

The reader covers the YAML that workflows use and refuses the rest with exit status 2; see
[YAML](model.md#yaml). Anchors and aliases are read on block values and sequence items; an anchor on a mapping key or inside a flow collection is refused.
