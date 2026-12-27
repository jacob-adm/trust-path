# Benchmark

`benchmark/run.py` runs trust-path on pinned commits of public repositories, and on a set of AI
agent workflows kept in this repository, and checks that its counts have not changed. When [zizmor](https://github.com/zizmorcore/zizmor) is installed, it also
shows, per workflow file, where the two tools report injection.

```sh
python3 benchmark/run.py
```

It needs git and network access to fetch the workflow files, and Python 3.9 or later. It never runs
workflow code. zizmor is optional; without it the comparison is skipped.

## What it runs on

`benchmark/corpus.json` lists each repository and the commit it is read at. Two are training
repositories whose workflows are vulnerable on purpose:
[messypoutine/gravy-overflow](https://github.com/messypoutine/gravy-overflow) and
[step-security/github-actions-goat](https://github.com/step-security/github-actions-goat). The
third is [TanStack/router](https://github.com/TanStack/router) at `b1c061a`, the commit on `main`
before the May 2026 worm, whose path ran through the Actions cache (see
[The Actions cache](model.md#the-actions-cache)). Twenty more are repositories at the
commit before a documented incident, listed in [Incidents](#incidents). An entry's `args` are
options passed to trust-path: TanStack/router and cline/cline, whose attacks went through the
cache before GitHub made it read-only for untrusted runs, run with `--cache-mode-default write`.
`--corpus FILE` runs another list in the same format.

`benchmark/popular.json` is a separate, held-out list: the 100 most-starred non-archived
repositories with workflows, pinned on 26 November 2026. It is not part of the default run and is
used to check that a change to the rules does not add records on ordinary repositories. With
0.6.1 it gives 179 records; following head refs through step outputs (0.7.0) adds none and
removes none. Following pull request text through script outputs (0.11.0) adds 8 records,
all in one workflow that passes a pull request title into a dispatch payload with `toJSON`, and
removes none. Linking a token stored by `actions/checkout` to later steps (0.11.0), and treating
an agent that anyone can start and that may run shell commands as a cache writer (0.11.0), each
add none and remove none. All three were measured on 99 of the 100 repositories; one has since
been deleted. Following GitHub's read-only cache default (0.12.0) adds none and removes 13, all
cache paths, which leaves 162.

```sh
python3 benchmark/run.py --corpus benchmark/popular.json --expected popular-expected.json --update
```

The last entry, `fixtures/agents`, is a directory in this repository with eight workflows written
for the benchmark. Each runs an AI agent action set up a different way: open to any user with no
tool limits, open with tool limits, left at the action's default gate, in a read-only sandbox, an
action with no gate of its own (once bare, once behind an `if:` that tests the author), and one that
holds no credential and so has nothing
to report. They sit under `benchmark/`, not in the repository's own `.github/workflows`, so GitHub
never runs them. `benchmark/agents-only.json` runs just this entry and needs no network.

## Incidents

Each repository below is read at a commit whose workflow files hold the path an attacker used,
as the project or a named investigator described it. trust-path was not changed for these
entries; a miss is recorded as a miss. Measured with trust-path 0.6.1 on 26 November 2026. A rule
added later for a miss is checked on the held-out list above, and the row says from which version
the path is reported.

| Repository and commit | Incident and source | Workflow used | trust-path |
| --- | --- | --- | --- |
| [TanStack/router](https://github.com/TanStack/router) `b1c061a` | May 2026 worm ([postmortem](https://tanstack.com/blog/npm-supply-chain-compromise-postmortem)) | `bundle-size.yml` poisons the Actions cache that `release.yml` restores | Reported (`cache`); from 0.12.0 with `--cache-mode-default write`, since GitHub now blocks this step by default |
| [nrwl/nx](https://github.com/nrwl/nx) `c916349` | August 2025, malicious Nx releases on npm ([postmortem](https://nx.dev/blog/s1ngularity-postmortem), [GHSL-2025-111](https://securitylab.github.com/advisories/GHSL-2025-111_nrwl_nx/)) | `pr-title-validation.yml`: `pull_request_target`, the pull request title and body pasted into `run:` | Reported (`expression`, `permissions:default`) |
| [Kong/kubernetes-ingress-controller](https://github.com/Kong/kubernetes-ingress-controller) `792ce60` | December 2024, unauthorized 3.4.0 image ([Kong](https://konghq.com/blog/product-releases/december-2024-unauthorized-kong-ingress-controller-3-4-0-build)) | `checks.yaml`: `pull_request_target` on every branch, calling reusable workflows that check out the pull request head with secrets | Reported (`head-code`, through `workflow_call`, to the called workflows' secrets) |
| [spotbugs/sonar-findbugs](https://github.com/spotbugs/sonar-findbugs) `e240bc1` | December 2024, maintainer token stolen, first step towards the tj-actions/changed-files compromise ([Unit 42](https://unit42.paloaltonetworks.com/github-actions-supply-chain-attack/)) | `sonarqube.yml`: `pull_request_target`, checks out `refs/pull/N/merge` and runs `./mvnw` with `PAT_TO_FORK` | Missed by 0.6.1: the checkout `ref:` is the output of a third-party action (`haya14busa/action-cond`) whose input holds the pull request ref. Reported from 0.7.0, which follows a head ref through step outputs (`head-code`, to `PAT_TO_FORK` and `SONAR_TOKEN`) |
| [ultralytics/ultralytics](https://github.com/ultralytics/ultralytics) `21162bd` | December 2024, malicious ultralytics 8.3.41 and 8.3.42 on PyPI ([Snyk](https://snyk.io/blog/ultralytics-ai-pwn-request-supply-chain-attack)) | `format.yml`: `pull_request_target` runs `ultralytics/actions@main`, whose own code expanded the branch name in a shell | **Missed** by the benchmark run, which contacts nothing: the injection is in the action. Reported from 0.16.0 with `--fetch-actions` (`expression` and `head-code`) when `uses:` names the action's commit from before the attack, `ultralytics/actions@eb1201b`; `@main` is a different action now |

Kong's `checks.yaml` first runs a permission check that lets `dependabot[bot]` and
`renovate[bot]` through by `github.triggering_actor`; Kong names that exception as the way in.
trust-path does not read checks done in other jobs, so it reports the path whatever the check
says.

Added on 7 December 2026 and measured with trust-path 0.10.1. The list, and the path each source
describes, were written down before trust-path ran. An incident counts as reported only when a
record names the same workflow, the same kind of path and a credential the source names. Each
commit is the last on the default branch before the attack. With 0.10.1, 9 of the 12 paths
are reported, one in part, and 3 are missed; the rows say which are reported by a later version.

| Repository and commit | Incident and source | Workflow used | trust-path |
| --- | --- | --- | --- |
| [avelino/awesome-go](https://github.com/avelino/awesome-go) `f74f180` | February 2026, hackerbot-claw ([StepSecurity](https://www.stepsecurity.io/blog/hackerbot-claw-github-actions-exploitation)) | `pr-quality-check.yaml`: `pull_request_target` checks out the pull request head and runs `go run` on a script from it | Reported (`head-code`, to `GITHUB_TOKEN` and `contents: write`) |
| [project-akri/akri](https://github.com/project-akri/akri) `4fe2f18` | February 2026, hackerbot-claw (same source) | `update-versions.yml`: a `/version` comment checks out the pull request head and runs `version.sh` from it | Reported (`head-code`, to the default token permissions) |
| [microsoft/ai-discovery-agent](https://github.com/microsoft/ai-discovery-agent) `6887fb5` | February 2026, hackerbot-claw (same source) | `50-format-request.yml`: a `/format` comment; the branch name, read by `actions/github-script` and set as a step output, is pasted into `run:` | Missed by 0.10.1: A step output set by a script is not treated as untrusted. Reported from 0.11.0 (`expression`, to the job's write permissions) |
| [DataDog/datadog-iac-scanner](https://github.com/DataDog/datadog-iac-scanner) `0009174` | February 2026, hackerbot-claw (same source) | `sync-copywriter-changes.yaml`: a `/sync-metadata` comment; the names of the files the pull request changes, written to a step output, are pasted into `run:` | Missed by 0.10.1: The job is reported for its fetch of the pull request (`head-code`), not for the file names. Reported from 0.11.0 (`expression`, to the job's write permissions) |
| [ambient-code/platform](https://github.com/ambient-code/platform) `406ee34` | February 2026, hackerbot-claw (same source); the agent refused the injected instructions | `amber-auto-review.yml`: `pull_request_target` checks out the pull request head and runs an AI agent that reads its `CLAUDE.md` | Reported (`agent`, `gate=anyone`, to `CLAUDE_CODE_OAUTH_TOKEN`) |
| [aquasecurity/trivy](https://github.com/aquasecurity/trivy) `2a140f1` | February 2026, hackerbot-claw (same source) | `apidiff.yaml`: `pull_request_target` checks out `refs/pull/N/merge` and runs a local action from it | Reported (`head-code`, to `ORG_REPO_TOKEN`) |
| [RustPython/RustPython](https://github.com/RustPython/RustPython) `d981765` | March 2026, hackerbot-claw (same source); the payload failed to decode | `pr-auto-commit.yaml`: the branch name is pasted into `git push` in `run:`, in a job whose checkout stored `AUTO_COMMIT_PAT` | Partly by 0.10.1: the injection is reported with the job's write permissions, and the head checkout with `AUTO_COMMIT_PAT`, but the injection is not linked to the stored token. Reported from 0.11.0 (`expression`, to `AUTO_COMMIT_PAT`) |
| [PostHog/posthog](https://github.com/PostHog/posthog) `ce4ca53` | November 2025, Shai-Hulud 2.0 ([postmortem](https://posthog.com/blog/nov-24-shai-hulud-attack-post-mortem)) | `auto-assign-reviewers.yml`: `pull_request_target` checks out the pull request head and runs a script from it | Reported (`head-code`, to `POSTHOG_BOT_PAT`) |
| [asyncapi/generator](https://github.com/asyncapi/generator) `ff010ef` | July 2026 ([Wiz](https://www.wiz.io/blog/m-red-team-asyncapi-supply-chain-compromise-via-github-actions)) | `manual-netlify-preview.yml`: `pull_request_target` checks out the pull request head and builds from it | Reported (`head-code`, to `NETLIFY_AUTH_TOKEN` and `GH_TOKEN`) |
| [cline/cline](https://github.com/cline/cline) `6278382` | February 2026 ([Snyk](https://snyk.io/blog/cline-supply-chain-attack-prompt-injection-github-actions)) | `claude-issue-triage.yml`: an AI agent with `Bash`, open to any user, reads the issue | Reported (`agent`, `gate=anyone`) |
| cline/cline, second step | same | The agent's job poisons the Actions cache that the nightly publish jobs restore, which hold `VSCE_PAT`, `OVSX_PAT` and `NPM_RELEASE_TOKEN` | Missed by 0.10.1: only a job that runs pull request code was treated as a cache writer. Reported from 0.11.0 (`cache`, from the triage agent to the publish jobs' tokens); from 0.12.0 with `--cache-mode-default write` |
| [elementary-data/elementary](https://github.com/elementary-data/elementary) `e5af7e7` | April 2026, malicious 0.23.3 ([StepSecurity](https://www.stepsecurity.io/blog/elementary-data-compromised-on-pypi-and-ghcr-forged-release-pushed-via-github-actions-script-injection)) | `update_pylon_issue.yml`: `issue_comment` pastes the comment body into `run:` | Reported (`expression`, to `GITHUB_TOKEN` and `PYLON_API_KEY`) |

Added on 22 December 2026 and measured with trust-path 0.11.0, under the same rules: five
repositories that received fork pull requests from two accounts between 18 and 20 December 2026.
Of the 5 paths, 4 are reported and one is reported in part.

| Repository and commit | Incident and source | Workflow used | trust-path |
| --- | --- | --- | --- |
| [google-gemini/gemini-cli](https://github.com/google-gemini/gemini-cli) `a962e1e` | 18 December 2026 ([StepSecurity](https://www.stepsecurity.io/blog/massimotest2028-pull-request-ci-attack), [SafeDep](https://safedep.io/blog/fork-pull-request-secret-theft-gemini-cli-supabase)); the fork's code ran | `chained_e2e.yml`: `workflow_run` checks out the fork's repository and commit, whose names pass through an artifact and job outputs, and runs its scripts | In part by 0.15.0: the job and `GEMINI_API_KEY` were reported, but the entry was given as the upstream run's artifact (`artifact`). Reported from 0.16.0 (`head-code` and `artifact`): the commit is followed through the job outputs to the checkout |
| [Genesis-Embodied-AI/genesis-world](https://github.com/Genesis-Embodied-AI/genesis-world) `1b0fa63` | 19 December 2026 (same sources), and again on 20 December ([SafeDep](https://safedep.io/blog/fork-pull-request-attack-returns-trpc-chakra-ui-genesis)); the fork's code ran | `nyx_plugin.yml`: `workflow_run` checks out the pull request head and installs it, in a job that uses a token for a private repository | Reported (`head-code`, to `GENESIS_REPO_CONTENTS_READ_ONLY_ACCESS_TOKEN`) |
| [cybersemics/em](https://github.com/cybersemics/em) `9d25cb5` | 20 December 2026 ([SafeDep](https://safedep.io/blog/fork-pull-request-attack-returns-trpc-chakra-ui-genesis)); the script stopped on a syntax error | `vercel-preview.yml`, `android.yml` and `ios.yml`: `pull_request_target` checks out the pull request head and runs a local action from it. The source names the first; the other two are the ones in the repository that match its description | Reported in all three (`head-code`, to `VERCEL_TOKEN`, or to `BROWSERSTACK_USERNAME` and `BROWSERSTACK_ACCESS_KEY`) |
| [njayp/ophis](https://github.com/njayp/ophis) `3d233b9` | 19 December 2026 ([StepSecurity](https://www.stepsecurity.io/blog/massimotest2028-pull-request-ci-attack)); the workflow did not start, according to [SafeDep](https://safedep.io/blog/fork-pull-request-secret-theft-gemini-cli-supabase) | `pull-request.yaml`: `pull_request_target` checks out the pull request head and runs an AI agent on it | Reported (`agent`, `gate=anyone`, to `ANTHROPIC_API_KEY`) |
| [imjasonh/gcp-metrics-action](https://github.com/imjasonh/gcp-metrics-action) `56baa7e` | 19 December 2026 (same sources); the workflow did not start | `use-action.yaml`: `pull_request_target` checks out the pull request head and runs `uses: ./` from it | Reported (`head-code`, to `SERVICE_ACCOUNT_KEY`) |

Not replayed:

- campaigns that entered through stolen accounts or tokens, not through a workflow
  (tj-actions/changed-files, GhostAction, keyv), and zotero-mcp-server, where stolen credentials
  are suspected and no workflow is named as the way in;
- the prt-scan campaign, whose sources do not name the repositories;
- in the December 2026 campaign, the repositories attacked through Vercel, Netlify or WP Engine
  preview builds, which are not workflow files, and hazelcast/hazelcast and
  unknownsideofme/server-health-restoration-agent, for which the source names no workflow or
  credential.

## Output

For each repository:

```
gravy-overflow @ cbff1a67a804 (6 workflow files)
  trust-path: 71 records, 1 files refused, {'expression': 52, 'head-code': 19}
  trust-path: 0 files with an agent path, by gate {}
  injection, by workflow file: {'both': 3, 'trust-path only': 0, 'zizmor only': 0}
```

- **records** are trust-path records, grouped by how the input enters: `expression` (a context
  pasted into `run:` or `with:`), `head-code` (the pull request's head checked out or fetched),
  `artifact` and `agent`.
- **files with an agent path, by gate** counts the workflow files with an `agent` record under each
  gate value from the record's `detail` field, for example
  `{'anyone': 3, 'none': 2, 'write-access': 2}` for `fixtures/agents`.
- **injection, by workflow file** counts the files where trust-path reports an `expression` or
  `head-code` record and the files where zizmor reports `template-injection`, run as
  `zizmor --offline --no-config --persona auditor`.

The two tools answer different questions, so a file in one column only is not by itself an error
in the other tool. zizmor reports an expression pasted into a script whatever the job holds.
trust-path reports it only when the run can be started by an outsider and the job holds a secret,
a write permission, an environment or an agent.

## Exit status

| Status | Meaning |
| --- | --- |
| 0 | trust-path's counts match `benchmark/expected.json`. |
| 1 | They differ; the differing repositories are printed. |
| 2 | A tool failed, or the counts match but a repository could not be fetched. |

A repository that cannot be fetched is skipped: the others are still measured and compared, and the
skipped ones are named with the reason at the end.

After a deliberate change to what trust-path reports, `--update` rewrites the expected file. It
keeps the earlier counts of a repository it had to skip, and then exits with status 2.
`--cache DIR` keeps the fetched workflows between runs.
