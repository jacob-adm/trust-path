"""Composite actions, and head commits passed between jobs."""

import http.server
import io
import json
import os
import shutil
import socketserver
import subprocess
import tempfile
import textwrap
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from trust_path import analyze, cli
from trust_path.analyze import AnalysisError, Repo

WORKFLOW = """
    on: pull_request_target
    permissions: {}
    jobs:
      j:
        runs-on: ubuntu-latest
        steps:
          - name: Format
            uses: %s
            with:
              token: ${{ secrets.BOT }}
"""
PASTES_BRANCH = """
    name: format
    inputs:
      token:
        required: true
    runs:
      using: composite
      steps:
        - name: Commit
          shell: bash
          env:
            GH_TOKEN: ${{ inputs.token }}
          run: git pull origin ${{ github.head_ref }}
"""
FILE = ".github/actions/format/action.yml"


class ActionCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        # git marks its objects read-only, which Windows does not delete.
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def write(self, files):
        for rel, text in files.items():
            path = os.path.join(self.dir, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(textwrap.dedent(text))

    def repo(self, workflow, files=None, **options):
        self.write(dict(files or {}, **{".github/workflows/w.yml": workflow}))
        return Repo(self.dir, **options)

    def records(self, workflow, files=None, **options):
        """(entry, step, sink, detail) of each record."""
        return [(r.source.rsplit(":", 1)[1], r.step, r.sink, r.detail)
                for r in self.repo(workflow, files, **options).analyse()]


class LocalActionTests(ActionCase):
    local = WORKFLOW % "./.github/actions/format"

    def test_context_pasted_inside_an_action_reaches_the_token_passed_to_it(self):
        self.assertEqual(
            self.records(self.local, {FILE: PASTES_BRANCH}),
            [("github.head_ref", "Format > Commit", "secrets.BOT", "in action " + FILE)])

    def test_action_yaml_and_a_trailing_slash(self):
        got = self.records(WORKFLOW % "./.github/actions/format/",
                           {FILE.replace(".yml", ".yaml"): PASTES_BRANCH})
        self.assertEqual([r[3] for r in got], ["in action " + FILE.replace(".yml", ".yaml")])

    def test_action_at_the_root_of_the_repository(self):
        got = self.records(WORKFLOW % "./", {"action.yml": PASTES_BRANCH})
        self.assertEqual([r[3] for r in got], ["in action action.yml"])

    def test_read_from_git_at_a_ref(self):
        self.write({FILE: PASTES_BRANCH, ".github/workflows/w.yml": self.local})
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
               "-c", "commit.gpgsign=false"]
        for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
            subprocess.run(git + args, cwd=self.dir, check=True)
        os.remove(os.path.join(self.dir, *FILE.split("/")))
        self.assertEqual(Repo(self.dir).analyse(), [])
        self.assertEqual([r.detail for r in Repo(self.dir, "HEAD").analyse()],
                         ["in action " + FILE])

    def test_safe_use_through_env_is_not_reported(self):
        safe = PASTES_BRANCH.replace("${{ github.head_ref }}", '"$BRANCH"').replace(
            "GH_TOKEN:", "BRANCH: ${{ github.head_ref }}\n            GH_TOKEN:")
        self.assertEqual(self.records(self.local, {FILE: safe}), [])

    def test_missing_javascript_and_docker_actions_are_passed_over(self):
        for text in (None, "runs:\n  using: node20\n  main: x.js\n",
                     "runs:\n  using: docker\n  image: Dockerfile\n"):
            repo = self.repo(self.local, {FILE: text} if text else {})
            self.assertEqual((repo.analyse(), repo.refused), ([], []))

    def test_input_reported_at_the_calling_step_is_not_repeated(self):
        workflow = WORKFLOW % "./.github/actions/format" + \
            "              title: ${{ github.event.pull_request.title }}\n"
        action = PASTES_BRANCH.replace("${{ github.head_ref }}", "${{ inputs.title }}")
        self.assertEqual(self.records(workflow, {FILE: action}),
                         [("github.event.pull_request.title", "Format", "secrets.BOT", "-")])

    def test_checkout_ref_passed_as_an_input(self):
        workflow = WORKFLOW % "./.github/actions/format" + \
            "              ref: ${{ github.event.pull_request.head.sha }}\n"
        action = """
            inputs:
              ref: {default: main}
              token: {default: ''}
            runs:
              using: composite
              steps:
                - uses: actions/checkout@v4
                  with:
                    ref: ${{ inputs.ref }}
                - run: make
                  shell: bash
                  env:
                    T: ${{ inputs.token }}
        """
        self.assertEqual(self.records(workflow, {FILE: action}),
                         [("checkout of pull request head", "Format > step 2", "secrets.BOT",
                           "in action " + FILE)])
        # With the default, the base branch is checked out.
        self.assertEqual(self.records(self.local, {FILE: action}), [])

    def test_agent_inside_an_action(self):
        action = """
            inputs:
              token: {required: true}
            runs:
              using: composite
              steps:
                - name: Review
                  uses: anthropics/claude-code-action@v1
                  with:
                    anthropic_api_key: ${{ inputs.token }}
                    allowed_non_write_users: '*'
        """
        got = [r for r in self.records(self.local, {FILE: action}) if r[2].startswith("agent:")]
        self.assertEqual(got, [(
            "event text read by agent", "Format > Review", "agent:anthropics/claude-code-action",
            "gate=anyone; tools=action-default; in action " + FILE)])

    def test_step_ids_of_the_action_and_of_the_job_are_kept_apart(self):
        workflow = """
            on: pull_request_target
            permissions: {}
            jobs:
              j:
                runs-on: ubuntu-latest
                steps:
                  - id: pick
                    run: echo "ref=main" >> "$GITHUB_OUTPUT"
                  - uses: ./.github/actions/format
                  - uses: actions/checkout@v4
                    with:
                      ref: ${{ steps.pick.outputs.ref }}
                      token: ${{ secrets.BOT }}
        """
        action = """
            runs:
              using: composite
              steps:
                - id: pick
                  shell: bash
                  run: echo "ref=${{ github.event.pull_request.head.sha }}" >> "$GITHUB_OUTPUT"
        """
        self.assertEqual(self.records(workflow, {FILE: action}), [])

    def test_job_output_set_from_an_action_carries_what_entered_in_it(self):
        workflow = """
            on: pull_request_target
            permissions: {}
            jobs:
              a:
                runs-on: ubuntu-latest
                outputs:
                  x: ${{ steps.f.outputs.x }}
                steps:
                  - id: f
                    uses: ./.github/actions/format
              b:
                needs: a
                runs-on: ubuntu-latest
                steps:
                  - name: Use
                    run: echo ${{ needs.a.outputs.x }} ${{ secrets.BOT }}
        """
        self.assertEqual(self.records(workflow, {FILE: PASTES_BRANCH}),
                         [("github.head_ref", "Use", "secrets.BOT", "-")])

    RETURNS = """
        inputs: {sha: {default: ''}}
        outputs:
          commit:
            value: ${{ steps.s.outputs.commit }}
          other:
            value: main
        runs:
          using: composite
          steps:
            - id: s
              shell: bash
              run: echo "commit=${{ github.event.pull_request.head.sha }}" >> "$GITHUB_OUTPUT"
    """
    USES_OUTPUT = """
        on: pull_request_target
        permissions: {}
        jobs:
          j:
            runs-on: ubuntu-latest
            steps:
              - id: pr
                uses: ./.github/actions/%s
              - uses: actions/checkout@v4
                with:
                  ref: ${{ steps.pr.outputs.%s }}
              - name: Build
                run: make
                env: {K: '${{ secrets.K }}'}
    """

    def test_commit_returned_by_an_action_is_followed_to_the_checkout(self):
        want = [("checkout of pull request head", "Build", "secrets.K", "-")]
        outer = """
            outputs: {commit: {value: "${{ steps['in'].outputs['commit'] }}"}}
            runs:
              using: composite
              steps:
                - id: in
                  uses: ./.github/actions/format
        """
        files = {FILE: self.RETURNS, ".github/actions/outer/action.yml": outer}
        self.assertEqual(self.records(self.USES_OUTPUT % ("format", "commit"), files), want)
        self.assertEqual(self.records(self.USES_OUTPUT % ("outer", "commit"), files), want)
        self.assertEqual(self.records(self.USES_OUTPUT % ("format", "other"), files), [])

    def test_commit_returned_by_an_action_and_put_out_by_a_job(self):
        workflow = """
            on: pull_request_target
            permissions: {}
            jobs:
              a:
                runs-on: ubuntu-latest
                outputs: {sha: '${{ steps.pr.outputs.commit }}'}
                steps:
                  - id: pr
                    uses: ./.github/actions/format
              b:
                needs: a
                runs-on: ubuntu-latest
                steps:
                  - uses: actions/checkout@v4
                    with: {ref: '${{ needs.a.outputs.sha }}'}
                  - name: Build
                    run: make ${{ secrets.K }}
        """
        self.assertEqual(self.records(workflow, {FILE: self.RETURNS}),
                         [("checkout of pull request head", "Build", "secrets.K", "-")])

    def test_step_numbers_are_those_of_the_workflow_file(self):
        workflow = """
            on: issue_comment
            permissions: {}
            jobs:
              j:
                runs-on: ubuntu-latest
                steps:
                  - uses: ./.github/actions/format
                  - run: echo ${{ github.event.comment.body }} ${{ secrets.K }}
        """
        action = "runs:\n  using: composite\n  steps:\n" + "    - run: x\n      shell: sh\n" * 3
        self.assertEqual([r[1] for r in self.records(workflow, {FILE: action})], ["step 2"])

    def test_only_the_inputs_context_is_replaced(self):
        action = PASTES_BRANCH.replace(
            "github.head_ref", "github.event.inputs.version || format('inputs.token {0}', 1)")
        self.assertEqual(self.records(self.local, {FILE: action}), [])

    def test_step_named_in_brackets(self):
        action = """
            inputs: {token: {required: true}}
            runs:
              using: composite
              steps:
                - uses: actions/checkout@v4
                - id: c
                  uses: tj-actions/changed-files@v1
                - name: List
                  shell: bash
                  run: echo ${{ steps['c'].outputs.all_changed_files }} ${{ inputs.token }}
        """
        self.assertEqual(self.records(self.local, {FILE: action}),
                         [("changed file names", "Format > List", "secrets.BOT",
                           "in action " + FILE)])

    def test_nested_and_recursive_actions(self):
        outer = """
            inputs: {token: {required: true}}
            runs:
              using: composite
              steps:
                - name: Again
                  uses: ./.github/actions/outer
                - name: Inner
                  uses: ./.github/actions/format
                  with: {token: '${{ inputs.token }}'}
        """
        got = self.records(WORKFLOW % "./.github/actions/outer",
                           {".github/actions/outer/action.yml": outer, FILE: PASTES_BRANCH})
        self.assertEqual(got, [("github.head_ref", "Format > Inner > Commit", "secrets.BOT",
                                "in action " + FILE)])

    def test_actions_that_multiply_are_stopped_and_named(self):
        files = {}
        for n in range(12):
            files[".github/actions/a%d/action.yml" % n] = \
                "runs:\n  using: composite\n  steps:\n" + \
                "    - uses: ./.github/actions/a%d\n" % (n + 1) * 10
        repo = self.repo(WORKFLOW % "./.github/actions/a0", files)
        self.assertEqual(repo.analyse(), [])
        self.assertTrue(repo.refused)
        self.assertIn("too many actions", repo.refused[0][1])

    def test_inputs_that_multiply_are_stopped_and_named(self):
        files = {}
        for n in range(9):
            files[".github/actions/a%d/action.yml" % n] = (
                "inputs: {x: {default: 0123456789}}\nruns:\n  using: composite\n  steps:\n"
                "    - uses: ./.github/actions/a%d\n      with:\n        x: \"%s\"\n"
                % (n + 1, "${{ inputs.x }}-" * 100))
        repo = self.repo(WORKFLOW % "./.github/actions/a0", files)
        self.assertEqual(repo.analyse(), [])
        self.assertIn("larger than", repo.refused[0][1])

    def test_unreadable_action_is_named_and_the_rest_is_reported(self):
        workflow = self.local + "          - name: Echo\n" \
            "            run: echo ${{ github.head_ref }} ${{ secrets.OTHER }}\n"
        repo = self.repo(workflow, {FILE: "runs:\n  using: composite\n  steps: [&a b]\n"})
        self.assertEqual([r.sink for r in repo.analyse()], ["secrets.OTHER"])
        self.assertEqual([r[0] for r in repo.refused], [FILE])

    def test_path_may_not_leave_the_repository(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside)
        with open(os.path.join(outside, "action.yml"), "w") as f:
            f.write(textwrap.dedent(PASTES_BRANCH))
        up = os.path.relpath(outside, self.dir).replace(os.sep, "/")
        self.assertEqual(self.records(WORKFLOW % ("./" + up)), [])

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_symbolic_link_is_refused(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside)
        with open(os.path.join(outside, "action.yml"), "w") as f:
            f.write(textwrap.dedent(PASTES_BRANCH))
        os.makedirs(os.path.join(self.dir, ".github", "actions"))
        os.symlink(outside, os.path.join(self.dir, ".github", "actions", "format"))
        repo = self.repo(self.local)
        self.assertEqual(repo.analyse(), [])
        self.assertEqual(repo.refused, [(FILE, "a symbolic link, not read")])
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
               "-c", "commit.gpgsign=false"]
        for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
            subprocess.run(git + args, cwd=self.dir, check=True)
        repo = Repo(self.dir, "HEAD")
        repo.analyse()
        self.assertEqual(repo.refused, [(FILE, "a symbolic link, not read")])


class HeadBetweenJobsTests(ActionCase):
    # The shape of the gemini-cli workflow attacked in December 2026.
    workflow = """
        on:
          workflow_run:
            workflows: [CI]
        permissions: {}
        jobs:
          context:
            runs-on: ubuntu-latest
            outputs:
              sha: ${{ steps.set.outputs.SHA }}
              base: ${{ steps.set.outputs.BASE }}
            steps:
              - id: set
                env:
                  SHA: ${{ github.event.workflow_run.head_sha || github.sha }}
                run: echo "SHA=$SHA" >> "$GITHUB_OUTPUT"
          test:
            needs: context
            runs-on: ubuntu-latest
            steps:
              - uses: actions/checkout@v4
                with:
                  ref: ${{ needs.%s }}
                  persist-credentials: false
              - name: E2E
                run: npm test
                env:
                  KEY: ${{ secrets.KEY }}
    """
    upstream = {".github/workflows/ci.yml":
                "name: CI\non: pull_request\njobs: {j: {runs-on: x, steps: [{run: make}]}}\n"}

    def test_checkout_of_a_commit_another_job_put_out(self):
        self.assertEqual(self.records(self.workflow % "context.outputs.sha", self.upstream),
                         [("checkout of pull request head", "E2E", "secrets.KEY", "-")])

    def test_output_that_carries_no_head_is_not_an_entry(self):
        # A step's outputs are not told apart, so use an output of no step.
        workflow = self.workflow.replace("steps.set.outputs.BASE", "github.sha")
        self.assertEqual(self.records(workflow % "context.outputs.base", self.upstream), [])


class FetchTests(ActionCase):
    remote = WORKFLOW % "octo/tools/format@v1"

    def test_other_repositories_are_not_contacted_without_the_option(self):
        self.write({".github/workflows/w.yml": self.remote})
        with mock.patch.object(analyze.urllib.request, "build_opener",
                               side_effect=AssertionError("network used")), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main([self.dir]), 0)
        self.assertEqual(out.getvalue(), "")

    def test_modelled_agent_actions_and_odd_names_are_not_fetched(self):
        def fetch(*args):
            raise AssertionError(args)
        for uses in ("anthropics/claude-code-action@v1", "octo/tools", "octo/../x@v1",
                     "octo/tools@../../x", "docker://alpine", "octo/tools/a?b@v1"):
            repo = self.repo(WORKFLOW % uses, fetch=fetch)
            repo.analyse()
            self.assertEqual(repo.refused, [], uses)

    def test_fetch_is_for_github_only(self):
        with self.assertRaises(AnalysisError):
            self.repo(self.remote, forge="gitea", fetch=analyze.fetch_action)

    def serve(self, files):
        """A real server in place of raw.githubusercontent.com."""
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append((self.path, self.headers.get("Authorization")))
                status, body = files.get(self.path, (404, ""))
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", body)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args):
                pass
        asked = []
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        host = mock.patch.object(analyze, "ACTION_HOST",
                                 "http://127.0.0.1:%d/" % server.server_port)
        host.start()
        self.addCleanup(host.stop)
        return asked

    def run_cli(self, *args):
        self.write({".github/workflows/w.yml": self.remote})
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--fetch-actions", "--json", self.dir])
        return code, json.loads(out.getvalue()), err.getvalue()

    def test_action_of_another_repository(self):
        asked = self.serve({"/octo/tools/v1/format/action.yml":
                            (200, textwrap.dedent(PASTES_BRANCH))})
        code, records, err = self.run_cli()
        self.assertEqual((code, err), (1, ""))
        self.assertEqual([(r["source"], r["step"], r["sink"], r["detail"]) for r in records], [
            ("pull_request_target:github.head_ref", "Format > Commit", "secrets.BOT",
             "in action octo/tools/format@v1")])
        self.assertEqual(asked, [("/octo/tools/v1/format/action.yml", None)])

    def test_action_that_cannot_be_fetched_is_named(self):
        for files, reason in (
                ({}, "serves no action.yml"),
                ({"/octo/tools/v1/format/action.yml": (500, "")}, "HTTP 500"),
                ({"/octo/tools/v1/format/action.yml": (302, "/elsewhere")}, "HTTP 302"),
                ({"/octo/tools/v1/format/action.yml":
                  (200, "#" * (analyze.MAX_ACTION_BYTES + 1))}, "larger than")):
            asked = self.serve(files)
            code, records, err = self.run_cli()
            self.assertEqual((code, records), (2, []))
            self.assertIn("octo/tools/format@v1: ", err)
            self.assertIn(reason, err)
            self.assertNotIn("/elsewhere", [path for path, _ in asked])

    def test_broken_answers_are_named(self):
        """Raw bytes from a real socket: cut short, chunked and cut short, not HTTP."""
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                while self.rfile.readline().strip():
                    pass
                self.wfile.write(answer)
        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with mock.patch.object(analyze, "ACTION_HOST",
                               "http://127.0.0.1:%d/" % server.server_address[1]):
            for answer in (b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\nname: x\n",
                           b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n50\r\nname",
                           b"nonsense\r\n\r\n"):
                code, records, err = self.run_cli()
                self.assertEqual((code, records), (2, []), answer)
                self.assertIn("octo/tools/format@v1: cannot fetch the action", err)


if __name__ == "__main__":
    unittest.main()
