# Records on popular repositories

How often trust-path reports a path in the workflows of ordinary, well-maintained repositories,
and how many of those paths an outsider can use as written. Measured on 27 November 2026 with
trust-path 0.8.1.

## Sample

`benchmark/popular.json`: the 100 most-starred non-archived repositories with workflows, each at
a pinned commit (26 November 2026). The run reads only `.github/workflows`:

```sh
python3 benchmark/run.py --corpus benchmark/popular.json --expected popular-expected.json --update
```

## Results

23 of the 100 repositories have at least one record (exit status 1), with 179 records in all.
Each record was read by hand against its workflow file and put in one of five groups:

| Group | Records | Meaning |
| --- | --- | --- |
| Open | 22 | Outsider input reaches the credential as written. All 22 are AI agent actions that anyone can start from an issue or comment (`gate=anyone`); most limit the agent's tools or run it in a read-only sandbox, which trust-path reports in `detail`. |
| Open, not verified | 15 | Pull request code runs, or can run, where it reaches the credential, but deciding needs more than the workflow files: cache keys set by the project's own files (13), or a `workflow_run` `branches:` filter as the only check, which a fork branch of the same name passes (2). |
| Guarded | 82 | A check trust-path does not evaluate keeps outsiders out: the agent action's own write-access check (`gate=write-access`, 62), an `if:` on `author_association`, the head repository or the branch, or a job that runs only after a maintainer check. |
| Data only | 52 | Outsider content reaches the job only as data: `toJSON` into a request body, text in a comment, an artifact read with `jq` and checked against the API, a pull request fetched as git objects and diffed but never run. |
| Wrong | 8 | The path does not exist: an artifact downloaded without `run-id` comes from the same run, not the upstream one (3), and a cache writer whose only checkout of the pull request is a sparse checkout of `README.md` (5). |

37 of the 179 records (21%) are open or open but not verified, in 4 of the 23 repositories. In
the other 19 repositories every record is guarded, data only or wrong. As an absolute check
(fail on any record), trust-path would fail 23 of these 100 repositories, 19 of them on records an
outsider cannot use as written.

Two changes made after this measurement remove 12 of these records: a `download-artifact` step
without `run-id` is no longer an upstream artifact (5 records), and a head checkout of only
documents is no longer pull request code (7). The 12 are the 8 wrong records, 2 data-only records
and 2 records of a job that also downloads the upstream run's build with a script, which
trust-path does not read.

A correction to the table: the 13 records counted as open, not verified, because they depend on
cache keys are not open. GitHub has given untrusted runs read-only access to the default branch's
cache since 26 June 2026, before this measurement. 0.12.0 follows that rule and no longer reports
them (see [The Actions cache](model.md#the-actions-cache)). That leaves 24 of the 179 records (13%)
open or open but not verified.

Reading composite actions (0.16.0) was measured on 26 December 2026, on the workflows and local
actions of 99 popular repositories. The records went from 156 to 165. The 9 new ones are in one
repository, whose own action downloads the artifact of the upstream run. With `--fetch-actions`
there are 177: 12 more in one other repository, whose spelling action fetches the pull request's
code. No record was lost. Three actions could not be fetched and were named, which makes the exit
status 2 for those three repositories.

Per-repository results are not published here: they describe live workflows of other projects.

From the next release, `--audit-json` gives a path that starts at an agent only users with write
access can start `medium` instead of `high` (see [Audit result output](commands.md#audit-result-output)).
Measured on 31 December 2026 on the same 100 commits, without `--fetch-actions`: 52 of the 171
records go from `high` to `medium`, which leaves 113 `high` records, and the repositories with a
`high` record go from 23 to 20. Of the 62 records with `gate=write-access`, 10 stay `high` because
they start from a `workflow_run`. No record is added or removed.

## What this means for a required check

trust-path reports paths, not exploits, and does not evaluate `if:` conditions (see
[Limitations](limitations-and-security.md)). Most records on a well-run repository are paths its
maintainers already closed in a way trust-path does not read.

- Run it on changes, not on the whole repository. The workflow in [Running it in CI](ci.md) fails
  only on records a pull request adds, so the records already on the base branch do not fail it.
- Keep reviewed records in a baseline file. `--baseline FILE` leaves out the records listed in
  FILE, a JSON array written by `--json`. A record is left out only when all six fields match, so a
  change to its source, sink or `detail` (an agent's gate, for example) reports it again:

  ```sh
  trust-path --json . > .github/trust-path-baseline.json   # after reviewing each record
  trust-path --baseline .github/trust-path-baseline.json .
  ```

  The baseline is a file in the repository, so accepting a path is a change a reviewer sees.

## An earlier sample, read again

A sample of 30 paths was drawn on 23 November 2026 from what trust-path 0.6.0 reported on the 100
most-starred repositories: every cache path, 13 in all, and 17 others at random. On 22 December
2026 trust-path 0.11.0 was run on the same commits. It still reports 27 of the 30; the 3 it no
longer reports are cache paths.

An AI agent read the 27 against the workflow files and, where a path depended on it, the code of
the action or script involved. A maintainer reviewed the readings; one artifact path first read
as real was corrected to text only after reading the upstream workflow that produces its data. No
second person labelled the paths independently. The result:

| Entry | Paths | Real | Text only | Unsure | Not real |
| --- | --- | --- | --- | --- | --- |
| Cache | 10 | 0 | 0 | 0 | 10 |
| AI agent | 7 | 3 | 0 | 2 | 2 |
| Expression, head code or artifact | 10 | 0 | 6 | 0 | 4 |
| All | 27 | 3 | 6 | 2 | 16 |

- **Real**: outsider input can steer what the credential does, or reaches an AI agent that holds it.
  For one agent path, someone with write access has to call the agent first.
- **Text only**: outsider text reaches the step, but the step does one fixed thing with it, such as
  posting a comment.
- **Unsure**: the workflow files do not settle it.
- **Not real**: a check in the workflow, the action or GitHub itself stops the path.

The 10 cache paths fail for one reason: since 26 June 2026 an untrusted run can only read the
default branch's cache unless its workflow opts out
([announcement](https://github.blog/changelog/2026-06-26-read-only-actions-cache-for-untrusted-triggers/)),
and 0.11.0 does not take that into account. All 10 are in one repository. The sample takes every
cache path, so the totals are not an estimate for all records.
