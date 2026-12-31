"""Find paths from untrusted input to secrets and credentials in workflows.

A path is reported as a Record(source, workflow, job, step, sink, detail). See
docs/model.md for the rules this module implements.
"""

import collections
import http.client
import os
import posixpath
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request

from . import yamlsubset

Record = collections.namedtuple("Record", "source workflow job step sink detail")


class AnalysisError(Exception):
    pass


# Triggers whose runs hold the base repository's secrets and token while the
# triggering text (titles, bodies, comments, branch names) comes from anyone
# who can open an issue, comment or pull request.
UNTRUSTED_TRIGGERS = (
    "discussion", "discussion_comment", "issue_comment", "issues",
    "pull_request_review", "pull_request_review_comment", "pull_request_target",
)

# Upstream triggers that make a downstream `workflow_run` untrusted: the
# ones above, plus pull_request (fork code and branch names, without secrets
# upstream, but the downstream run has them).
UPSTREAM_UNTRUSTED = UNTRUSTED_TRIGGERS + ("pull_request",)

# Pull request fields are written by the pull request's author. Under
# pull_request_review(_comment), runs for fork pull requests get no secrets
# and a read-only token, so those fields count only under pull_request_target.
_PR = ("pull_request_target",)
_REVIEW = ("pull_request_review", "pull_request_review_comment")
_ISSUE = ("issues", "issue_comment")
_DISCUSSION = ("discussion", "discussion_comment")

# Attacker-controlled contexts, as context names in lower case (an array index written
# as *), and the triggers whose event payload carries them. An expression that reads an
# object holding one of them (toJSON(github.event.issue)), or a key computed at run time
# (github.event.issue[expr], written *), reads it too.
UNTRUSTED_CONTEXTS = [
    ("github.head_ref", _PR),
    ("github.event.pull_request.title", _PR),
    ("github.event.pull_request.body", _PR),
    ("github.event.pull_request.head.ref", _PR),
    ("github.event.pull_request.head.label", _PR),
    ("github.event.pull_request.head.repo.default_branch", _PR),
    ("github.event.issue.title", _ISSUE),
    ("github.event.issue.body", _ISSUE),
    ("github.event.comment.body",
     ("issue_comment", "pull_request_review_comment", "discussion_comment")),
    ("github.event.review.body", ("pull_request_review",)),
    ("github.event.discussion.title", _DISCUSSION),
    ("github.event.discussion.body", _DISCUSSION),
    ("github.event.workflow_run.head_branch", ("workflow_run",)),
    ("github.event.workflow_run.display_title", ("workflow_run",)),
    ("github.event.workflow_run.head_commit.message", ("workflow_run",)),
    ("github.event.workflow_run.head_commit.author.email", ("workflow_run",)),
    ("github.event.workflow_run.head_commit.author.name", ("workflow_run",)),
    ("github.event.workflow_run.head_repository.description", ("workflow_run",)),
    ("github.event.workflow_run.pull_requests.*.head.ref", ("workflow_run",)),
    # The whole event payload, for example toJSON(github.event).
    ("github.event", UNTRUSTED_TRIGGERS + ("workflow_run",)),
    ("github", UNTRUSTED_TRIGGERS + ("workflow_run",)),
]


def _reads(name, field):
    """True if the context `name` is `field` or an object that holds it; a * in
    either stands for any key."""
    a, b = name.split("."), field.split(".")
    return len(a) <= len(b) and all(x == y or "*" in (x, y) for x, y in zip(a, b))


# Values of actions/checkout `ref:` or `repository:` that select the pull
# request's head (fork) code rather than the base branch.
HEAD_REFS = re.compile(
    r"head\.sha|head\.ref|head_ref|head_sha|head_branch|head\.repo|head_repository"
    r"|merge_commit_sha|refs/pull/")
# Shell commands that fetch pull request code.
HEAD_FETCH = re.compile(r"\bgh\s+pr\s+checkout\b|\bpull/\$\{\{|\brefs/pull/")

# Script lines that run the text of a variable as code (eval, sh -c) or write
# it to GITHUB_ENV, which sets variables for later steps.
SHELL_SINK = re.compile(
    r"(?:^|[\s;&|(`])eval\s"
    r"|(?:^|[\s;&|(`/])(?:ba|da|k|z)?sh\s+(?:-[a-z]+\s+)*-[a-z]*c\b"
    r"|\$\{?GITHUB_ENV\b")
_SHELL_VAR = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)")


def shell_sink_variables(script, sink=None):
    """Names (upper-cased) of the variables a script evaluates or writes to
    GITHUB_ENV; with `sink`, of those on lines that `sink` matches."""
    names = set()
    if not isinstance(script, str):
        return names
    for line in script.replace("\\\n", " ").split("\n"):
        if (sink or SHELL_SINK).search(line):
            names.update(m.upper() for m in _SHELL_VAR.findall(line))
    return names


# A script line that writes to GITHUB_OUTPUT, which sets the step's outputs.
OUTPUT_SINK = re.compile(r"\$\{?GITHUB_OUTPUT\b")

# Commands that list the files a change touches; on pull request code the
# names are chosen by its author.
NAME_LIST = re.compile(r"\bgit\s+diff\b[^|;\n]*--name-(?:only|status)"
                       r"|\bgh\s+pr\s+diff\b[^|;\n]*--name-only")
_ASSIGN = re.compile(r"^\s*(?:export\s+|local\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def name_list_variables(script):
    """Names (upper-cased) of the variables a script sets from a list of
    changed file names, and whether it writes such a list to GITHUB_OUTPUT."""
    names, direct = set(), False
    if not isinstance(script, str):
        return names, direct
    for line in script.replace("\\\n", " ").split("\n"):
        m = _ASSIGN.match(line)
        if m and NAME_LIST.search(m.group(2)):
            names.add(m.group(1).upper())
        if NAME_LIST.search(line) and OUTPUT_SINK.search(line):
            direct = True
    return names, direct


# actions/github-script: core.setOutput('key', value), where the value (or the
# variable it names) reads a pull request's branch name, title or body.
_SET_OUTPUT = re.compile(r"""core\.setOutput\(\s*['"]([\w-]+)['"]\s*,\s*([^)]*)\)""")
_PR_TEXT = re.compile(r"\bhead\.(?:ref|label)\b|\.(?:title|body)\b")


def script_outputs(script):
    """Output key (lower-cased) -> the pull request text a github-script
    script sets it from."""
    out = {}
    if not isinstance(script, str):
        return out
    for key, value in _SET_OUTPUT.findall(script):
        text = value
        if re.match(r"\s*[A-Za-z_$][\w$]*\s*$", value):
            assigned = r"\b(?:const|let|var)\s+%s\s*=\s*([^;\n]*)" % re.escape(value.strip())
            text += " " + " ".join(re.findall(assigned, script))
        found = set("step output of pull request " + m.group(0).lstrip(".")
                    for m in _PR_TEXT.finditer(text))
        if found:
            out[key.lower()] = found
    return out

# AI agent actions: given text, they act with the credentials they hold.
AGENT_ACTIONS = (
    "actions/ai-inference",
    "anthropics/claude-code-action",
    "anthropics/claude-code-base-action",
    "google-github-actions/run-gemini-cli",
    "openai/codex-action",
    "warpdotdev/oz-agent-action",
)

# The input by which an agent action lets users without write access start
# it. Left empty, these actions run only for users with write access.
AGENT_GATES = {
    "anthropics/claude-code-action": "allowed_non_write_users",
    "openai/codex-action": "allow-users",
}
# The inputs by which a gated agent action lets bots start it.
AGENT_BOTS = {
    "anthropics/claude-code-action": ("allowed_bots",),
    "openai/codex-action": ("allow-bots", "allow-bot-users"),
}
# Agent actions with no input or check of their own for who starts them:
# whoever can trigger the workflow starts the agent.
AGENT_UNGATED = (
    "actions/ai-inference",
    "anthropics/claude-code-base-action",
    "google-github-actions/run-gemini-cli",
)
# What an `if:` condition tests when it restricts who started the run.
_IF_TESTS = (
    ("actor", re.compile(r"github\.(triggering_)?actor\b|\b(sender|user)\.login\b", re.I)),
    ("author_association", re.compile(r"\bauthor_association\b", re.I)),
)
_CLAUDE_FLAGS = re.compile(
    r"--(allowed-?tools|disallowed-?tools|permission-mode|dangerously-skip-permissions)"
    r"(?:(?:\s+|=)(\"[^\"]*\"|'[^']*'|[^\s-]\S*))?", re.I)
_CLAUDE_NAMES = {"allowedtools": "allowedTools", "disallowedtools": "disallowedTools"}

# Actions whose outputs list the names of the files a pull request changes.
# The author of the pull request chooses those names.
FILENAME_ACTIONS = (
    "ana06/get-changed-files",
    "jitterbit/get-changed-files",
    "tj-actions/changed-files",
)

# Actions that download artifacts from another workflow run.
ARTIFACT_ACTIONS = ("actions/download-artifact", "dawidd6/action-download-artifact")

# Token scopes whose write access is a sink. issues and discussions count
# because text written there is read by other workflows and AI agents that
# run on issue and discussion events: injected text can travel on. checks and
# statuses count because a passing result can be posted for a required check
# on any commit; security-events because code scanning alerts can be dismissed.
WRITE_SCOPES = ("actions", "checks", "contents", "discussions", "id-token", "issues",
                "packages", "pull-requests", "security-events", "statuses")

# An expression ends at the first }} outside a '...' string literal, as GitHub reads it.
_EXPR = re.compile(r"\$\{\{((?:[^']|'[^']*')*?)\}\}")
_CONTEXT = re.compile(
    r"(?<![\w.-])(github|gitea|forgejo|forge|inputs|secrets|env|steps|needs)"
    r"((?:\.[A-Za-z_*][\w*-]*|\[[^\]]*\])*)", re.I)
# Gitea defines gitea as the github context, Forgejo forgejo and forge; neither name means
# anything on GitHub, so they are read as github everywhere.
_CONTEXT_ALIASES = {"gitea": "github", "forgejo": "github", "forge": "github"}

# Where each forge reads workflows: the first directory that exists is used, and the others
# are ignored. Gitea and Forgejo also read subdirectories; GitHub reads the directory only.
# (Gitea's server setting WORKFLOW_DIRS can change its list; the default is shown.)
FORGE_DIRS = {
    "github": (".github/workflows",),
    "gitea": (".gitea/workflows", ".github/workflows"),
    "forgejo": (".forgejo/workflows", ".gitea/workflows", ".github/workflows"),
}
FORGES = tuple(sorted(FORGE_DIRS))
# The automatic token under each name it is given in the secrets context.
TOKEN_SECRETS = ("secrets.GITHUB_TOKEN", "secrets.GITEA_TOKEN", "secrets.FORGEJO_TOKEN")


def _norm(name):
    """github.event.commits[0].message -> github.event.commits.*.message"""
    return re.sub(r"\[[^\]]*\]", ".*", name)


def contexts(value):
    """Context names (github..., inputs..., secrets...) used inside the
    ${{ }} expressions of a string, a list or a mapping. Expressions ignore
    letter case: a github name is given in lower case, any other as written
    after its first part."""
    found = set()
    for text in _strings(value):
        for expr in _EXPR.findall(text):
            # Spaces may stand around a '.', '[' or ']': github . event is github.event.
            expr = re.sub(r"\s*([.\[\]])\s*", r"\1", expr)
            # ['name'] indexes become .name; other string literals are dropped.
            expr = re.sub(r"\[\s*'([\w-]+)'\s*\]", r".\1", expr)
            expr = re.sub(r"'[^']*'", "''", expr)
            for m in _CONTEXT.finditer(expr):
                root = m.group(1).lower()
                root = _CONTEXT_ALIASES.get(root, root)
                rest = m.group(2).lower() if root == "github" else m.group(2)
                found.add(_norm(root + rest))
    return found


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k in sorted(value):
            for s in _strings(value[k]):
                yield s
    elif isinstance(value, list):
        for v in value:
            for s in _strings(v):
                yield s


def untrusted(names, trigger, tainted_inputs):
    """The untrusted contexts among `names` for a run started by `trigger`;
    tainted_inputs are in lower case."""
    out = set()
    for name in names:
        if name.split(".")[0] == "inputs":
            # inputs alone, as in toJSON(inputs), or inputs[expr] can be any input.
            key = (name.split(".") + ["*"])[1].lower()
            if key in tainted_inputs or (key == "*" and tainted_inputs):
                out.add(name)
            continue
        for field, triggers in UNTRUSTED_CONTEXTS:
            if trigger in triggers and _reads(name, field):
                out.add(name)
                break
    return out


def secret_names(value):
    """secrets.NAME references; the whole context (toJSON(secrets) or
    secrets[expr]) is written secrets.*"""
    names = set()
    for name in contexts(value):
        parts = name.split(".")
        if parts[0] == "secrets":
            names.add("secrets." + (parts[1] if len(parts) > 1 else "*"))
    return names


# The Actions cache. A job that runs pull request code where the run belongs to the
# default branch (pull_request_target, issue_comment, workflow_run, ...) can save
# caches that a later push or release run restores. Caches are matched by the step
# that saves and restores them, not by key: the same `uses:` in both jobs.
CACHE_SETUP_ACTIONS = ("actions/setup-node", "actions/setup-python", "actions/setup-go",
                       "actions/setup-java", "actions/setup-dotnet", "ruby/setup-ruby")
NO_CACHE_ACTIONS = ("actions/checkout", "actions/upload-artifact", "actions/download-artifact",
                    "actions/github-script", "actions/labeler", "actions/upload-pages-artifact",
                    "actions/deploy-pages", "actions/configure-pages")
CACHE_READER_TRIGGERS = ("push", "schedule", "workflow_dispatch", "release", "merge_group",
                         "repository_dispatch")
CACHE_MODE_DEFAULTS = ("read", "write")


def cache_mode(wf, job):
    """The cache-mode in force in a job (its own, else the workflow's), or None."""
    mode = job.get("cache-mode")
    return wf.get("cache-mode") if mode is None else mode


def cache_step(step):
    """The `uses:` (lower case, without @ref) of a step that can save or restore the
    Actions cache, or None. That is actions/cache, a setup action with a `cache`
    input, or any other action except a few that do not use the cache: trust-path
    does not read an action's code, and a shared setup action is where caches
    usually are."""
    uses = step.get("uses")
    if not isinstance(uses, str) or uses.startswith("docker://"):
        return None
    name = uses.split("@")[0].lower()
    action = _action(uses)
    if action in NO_CACHE_ACTIONS:
        return None
    if action in CACHE_SETUP_ACTIONS:
        with_ = step.get("with") if isinstance(step.get("with"), dict) else {}
        return name if with_.get("cache") else None
    return "actions/cache" if action == "actions/cache" else name


def _action(uses):
    """owner/repo of a `uses:` value, lower-cased; '' for docker:// and ./"""
    if not isinstance(uses, str) or uses.startswith(("docker://", "./")):
        return ""
    parts = uses.split("@")[0].lower().split("/")
    if parts[:3] == ["anthropics", "claude-code-action", "base-action"]:
        # The base action, kept in that repository; it has no check of who starts it.
        return "anthropics/claude-code-base-action"
    return "/".join(parts[:2])


_STEP_OUTPUT = re.compile(r"\bsteps\.([A-Za-z_][\w-]*)\.outputs\.", re.I)


def upstream_artifact(action, with_):
    """Whether a step downloads an artifact of another run. actions/download-artifact
    reads the current run's artifacts unless `run-id` is given; the other action
    always reads another run."""
    if action == "actions/download-artifact":
        return "run-id" in with_
    return action in ARTIFACT_ACTIONS


_DOCUMENT = re.compile(r"^[\w.-]+(/[\w.-]+)*\.(md|txt|rst)$", re.I)


def documents_only(with_):
    """Whether an actions/checkout step writes only documents to the workspace: a
    sparse checkout with cone mode off whose every pattern names one .md, .txt or
    .rst file. Cone mode (the default) also checks out every file at the top level."""
    patterns = with_.get("sparse-checkout")
    if str(with_.get("sparse-checkout-cone-mode")).lower() != "false" or \
            not isinstance(patterns, str):
        return False
    lines = [l.strip() for l in patterns.splitlines() if l.strip()]
    return bool(lines) and all(_DOCUMENT.match(l) and ".." not in l for l in lines)


def head_checkouts(steps, needed=frozenset()):
    """Indexes of the checkout steps that select the pull request's head (see _heads)."""
    return _heads(steps, needed)[0]


def _heads(steps, needed=frozenset()):
    """(checkouts, head): the indexes of the actions/checkout steps whose `ref:` or `repository:` selects
    the pull request's head, written out or carried by the output of an earlier
    step: an action other than actions/checkout given a head value in `with:`,
    or a script line that writes one, directly or through a variable from the
    step's `env:`, to GITHUB_OUTPUT. `needed` names the job outputs
    (needs.JOB.outputs.NAME, lower case) that carry one. head(text) is whether a
    value read after these steps selects the head."""
    carriers, out = set(), set()

    def head(text):
        # Letter case is ignored in expressions only: $HEAD_SHA is a shell variable.
        return isinstance(text, str) and (HEAD_REFS.search(text) is not None or any(
            HEAD_REFS.search(n) for n in contexts(text) if n.startswith("github.")) or any(
            m.lower() in carriers for m in _STEP_OUTPUT.findall(text)) or any(
            n.lower() in needed for n in contexts(text)))

    for i, step in enumerate(steps):
        with_ = step.get("with") if isinstance(step.get("with"), dict) else {}
        if _action(step.get("uses")) == "actions/checkout":
            if any(head(with_.get(k)) for k in ("ref", "repository")) and \
                    not documents_only(with_):
                out.add(i)
            continue
        if not isinstance(step.get("id"), str):
            continue
        env = step.get("env") if isinstance(step.get("env"), dict) else {}
        head_vars = set(k.upper() for k, v in env.items() if head(v))
        run = step.get("run") if isinstance(step.get("run"), str) else ""
        lines = [l for l in run.replace("\\\n", " ").split("\n") if OUTPUT_SINK.search(l)]
        if any(head(v) for v in with_.values()) or any(
                head(l) or head_vars & set(m.upper() for m in _SHELL_VAR.findall(l))
                for l in lines):
            carriers.add(step["id"].lower())
    return out, head


def agent_detail(action, with_, conditions=()):
    """What the workflow sets on an agent action: who may start it (gate),
    what the job's and step's `if:` conditions test about the person who
    started the run, and what the agent may do. Values are the workflow's
    own, not a judgement; conditions are not evaluated."""
    # GitHub reads input names without regard to case.
    inputs = dict((k.lower(), v.strip()) for k, v in with_.items()
                  if isinstance(k, str) and isinstance(v, str))

    def text(key):
        return inputs.get(key, "")

    parts = []
    if action in AGENT_GATES:
        gate = text(AGENT_GATES[action])
        parts.append("gate=" + ("write-access" if not gate else "anyone" if gate == "*"
                                else "expression" if "${{" in gate else "listed-users"))
    else:
        parts.append("gate=none" if action in AGENT_UNGATED else "gate=not-modelled")
    for key in AGENT_BOTS.get(action, ()):
        if text(key).lower() not in ("", "false"):
            parts.append("%s=%s" % (key, text(key)))
    text_if = " ".join(c for c in conditions if isinstance(c, str))
    tests = [name for name, pattern in _IF_TESTS if pattern.search(text_if)]
    if tests:
        parts.append("if=" + "+".join(tests))
    if action.startswith("anthropics/"):
        flags = []
        for m in _CLAUDE_FLAGS.finditer(text("claude_args")):
            name = m.group(1).lower().replace("-tools", "tools")
            name = _CLAUDE_NAMES.get(name, name)
            if name == "dangerously-skip-permissions":
                flags.append(name)
            elif m.group(2):
                flags.append("%s=%s" % (name, m.group(2).strip("\"'")))
        parts.extend(sorted(set(flags)) or ["tools=action-default"])
        if text("settings"):
            parts.append("settings=set")
    elif action == "openai/codex-action":
        parts.append("sandbox=" + (text("sandbox") or "action-default"))
        if text("permission-profile"):
            parts.append("permission-profile=" + text("permission-profile"))
        parts.append("safety-strategy=" + (text("safety-strategy") or "drop-sudo"))
    return "; ".join(parts)


def agent_runs_code(detail):
    """Whether an agent described by agent_detail() can be started by anyone,
    with no `if:` on who started the run, and may run shell commands: Bash
    without a command pattern, skipped permissions, or a Codex sandbox that is
    not read-only."""
    parts = dict(p.split("=", 1) if "=" in p else (p, "") for p in detail.split("; "))
    if parts.get("gate") not in ("anyone", "none") or "if" in parts:
        return False
    tools = [t.strip() for t in parts.get("allowedTools", "").split(",")]
    return any(t in ("Bash", "Bash(*)") for t in tools) or \
        "dangerously-skip-permissions" in parts or \
        parts.get("sandbox") in ("workspace-write", "danger-full-access")


def _drop_trigger(wf, name):
    """Remove one event from a workflow's on: (a string, a list or a mapping)."""
    on = wf.get("on")
    if on == name:
        wf["on"] = {}
    elif isinstance(on, list):
        wf["on"] = [t for t in on if t != name]
    elif isinstance(on, dict):
        on.pop(name, None)


def triggers_of(wf):
    on = wf.get("on")
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return dict((t, None) for t in on if isinstance(t, str))
    if isinstance(on, dict):
        return on
    return {}


def _permissions(perms):
    """Write-scope sinks of a permissions value. None (no permissions key)
    means the repository's default token permissions, which the workflow
    files do not show."""
    if perms is None:
        return {"permissions:default"}
    if perms == "write-all":
        return set("permissions.%s:write" % s for s in WRITE_SCOPES)
    if isinstance(perms, dict):
        return set("permissions.%s:write" % s for s in WRITE_SCOPES if perms.get(s) == "write")
    return set()


def _label(step, index):
    for key in ("name", "id", "uses"):
        if isinstance(step.get(key), str) and step[key].strip():
            return step[key]
    return "step %d" % (index + 1)


def _check(doc):
    """Refuse a document that is not a workflow this module can walk."""
    if isinstance(doc, dict) and "jobs" in doc and doc["jobs"] is None:
        # `jobs:` with no value, as when every job is commented out: nothing in the file runs.
        doc["jobs"] = {}
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
        raise AnalysisError("not a workflow (no 'jobs' mapping)")
    for job_id, job in sorted(doc["jobs"].items()):
        if not isinstance(job, dict):
            raise AnalysisError("job %r is not a mapping" % job_id)
        if not isinstance(job.get("steps") or [], list):
            raise AnalysisError("steps of job %r are not a list" % job_id)
    return doc


# Composite actions. The steps of an action are placed after the step that calls it, with
# its inputs replaced by what the caller passes, and then read like any other step.
ACTION_FILES = ("action.yml", "action.yaml")
MAX_ACTION_DEPTH = 10  # as on GitHub
MAX_ACTION_STEPS = 1000  # per job; a chain of actions that call each other twice doubles
MAX_ACTION_BYTES = 1 << 20
ACTION_HOST = "https://raw.githubusercontent.com/"
_LOCAL_ACTION = re.compile(r"[\w.+@ -]+(?:/[\w.+@ -]+)*")
_REMOTE_ACTION = re.compile(r"([\w-][\w.-]*)/([\w.-]+)((?:/[\w.+-]+)*)@([\w.+/-]+)")
# The inputs and steps contexts in an expression; a string literal is matched to be left alone.
_NAMED = r"(?<![\w.-])%s(?:\.([A-Za-z_][\w-]*)|\['([^']*)'\])%s|'[^']*'"
_INPUT = re.compile(_NAMED % ("inputs", "?"), re.I)
_STEPS = re.compile(_NAMED % ("steps", ""), re.I)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch_action(owner, repo, path, ref):
    """The text of a public action's action.yml (or action.yaml) at ref, read from GitHub
    without credentials."""
    for name in ACTION_FILES:
        url = ACTION_HOST + urllib.parse.quote(
            "/".join(filter(None, (owner, repo, ref, path, name))))
        try:
            with urllib.request.build_opener(_NoRedirect).open(url, timeout=15) as r:
                data = r.read(MAX_ACTION_BYTES + 1)
                if len(data) <= MAX_ACTION_BYTES and r.length:
                    raise AnalysisError("cannot fetch the action: the answer was cut short")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise AnalysisError("cannot fetch the action: HTTP %d" % e.code)
        except (OSError, http.client.HTTPException) as e:
            raise AnalysisError("cannot fetch the action: %s" % (
                getattr(e, "reason", None) or e or type(e).__name__))
        if len(data) > MAX_ACTION_BYTES:
            raise AnalysisError("the action file is larger than %d bytes" % MAX_ACTION_BYTES)
        return data.decode("utf-8")
    raise AnalysisError("GitHub serves no action.yml or action.yaml at this ref (private, "
                        "removed, only a Dockerfile, or pinned to an id that is not a commit)")


def _tight(expr):
    """An expression without the spaces that may stand around a '.', '[' or ']'."""
    return re.sub(r"\s*([.\[\]])\s*", r"\1", expr.strip())


def _rewrite(value, change):
    """value with change(expression) -> (expression, texts) applied to every ${{ }} in it.
    The texts, which the expression expands to, are put after it on the same line."""
    if isinstance(value, dict):
        return dict((k, _rewrite(v, change)) for k, v in value.items())
    if isinstance(value, list):
        return [_rewrite(v, change) for v in value]
    if not isinstance(value, str):
        return value
    size = [len(value)]

    def expression(m):
        expr, texts = change(_tight(m.group(1)))
        # Values that repeat themselves at every level would otherwise fill the memory.
        size[0] += sum(len(t) for t in texts)
        if size[0] > MAX_ACTION_BYTES:
            raise AnalysisError("not followed: its inputs make a value larger than %d bytes"
                                % MAX_ACTION_BYTES)
        return "${{ " + expr + " }}" + " ".join(" ".join(texts).split("\n"))
    return _EXPR.sub(expression, value)


def _fill(value, inputs, prefix):
    """A value from an action as the calling workflow makes it: `inputs` names are
    replaced by what the caller passes, and step ids get `prefix`, so that they are
    not taken for the ids of the calling job."""
    if isinstance(value, dict):
        return dict((k, _fill(v, inputs, prefix)) for k, v in value.items())
    if isinstance(value, list):
        return [_fill(v, inputs, prefix) for v in value]
    if isinstance(value, str):
        whole = _EXPR.fullmatch(value.strip())
        only = whole and _INPUT.fullmatch(_tight(whole.group(1)))
        if only and (only.group(1) or only.group(2)):
            return inputs.get((only.group(1) or only.group(2)).lower(), "")

    def change(expr):
        passed = []

        def named(m):
            if m.group().startswith("'"):
                return m.group()
            name = m.group(1) or m.group(2)
            passed.extend(_strings(inputs if name is None else inputs.get(name.lower(), "")))
            return "''"

        def step(m):
            name = m.group(1) or m.group(2)
            return "steps." + prefix + name if name else m.group()
        return _STEPS.sub(step, _INPUT.sub(named, expr)), passed
    return _rewrite(value, change)


def _follow(value, returned):
    """value with what the outputs of composite actions hold after every expression
    that reads one. returned maps a step id to the outputs of the action it calls."""
    def change(expr):
        found = []
        for name in sorted(contexts("${{ " + expr + " }}")):
            part = name.lower().split(".")
            if part[0] == "steps" and len(part) > 2 and part[2] == "outputs":
                outputs = returned.get(part[1], {})
                key = part[3] if len(part) > 3 else "*"
                found.extend(_strings(outputs if key == "*" else outputs.get(key, "")))
        return expr, found
    return _rewrite(value, change) if returned else value


Context = collections.namedtuple(
    "Context", "chain trigger tainted_inputs secrets_allowed caller_permissions")


def _git(root, *args):
    """Run git in root without a shell and return its standard output.

    git may not use any transport: fetching a missing object of a partial
    clone runs commands that the repository's config names."""
    try:
        p = subprocess.run(["git"] + list(args), cwd=root, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE,
                           env=dict(os.environ, LC_ALL="C", GIT_ALLOW_PROTOCOL="none"))
    except OSError as e:
        raise AnalysisError("cannot run git: %s" % e)
    if p.returncode:
        if b"promisor remote" in p.stderr or (
                b"transport '" in p.stderr and b"not allowed" in p.stderr):
            raise AnalysisError('the repository is a partial clone and an object is missing; '
                                'run "git fetch --refetch --no-filter" in it first')
        message = p.stderr.decode("utf-8", "replace").strip().splitlines()
        raise AnalysisError(message[-1] if message else "git %s failed" % args[0])
    return p.stdout


def _git_reader(root, ref, forge="github"):
    """(commit id, path -> function returning the text of each workflow file
    at ref), read from git without a checkout. The files are those of the
    first of the forge's workflow directories that exists at ref."""
    try:
        _git(root, "rev-parse", "--git-dir")
    except AnalysisError:
        raise AnalysisError("%s: not a git repository" % root)
    try:
        if ref.startswith("-"):
            raise AnalysisError(ref)
        commit = _git(root, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
    except AnalysisError:
        raise AnalysisError("unknown ref %s" % ref)
    commit = commit.decode().strip()
    files = {}
    for wdir in FORGE_DIRS[forge]:
        args = ["ls-tree", "-z", "--full-tree"] + (["-r"] if forge != "github" else [])
        listing = _git(root, *(args + [commit, "--", wdir + "/"]))
        if not listing and not _git(root, "ls-tree", "--full-tree", commit, "--", wdir):
            continue  # no such directory: try the next one
        for entry in listing.split(b"\0"):
            if not entry:
                continue
            meta, path = entry.split(b"\t", 1)
            mode, kind, oid = meta.decode().split(" ")
            if kind != "blob":
                continue
            try:
                rel = path.decode("utf-8")
            except UnicodeDecodeError:
                # Named with \x escapes, and never read as or replaced by another file.
                files[path.decode("utf-8", "backslashreplace")] = _refuse(
                    "the file name is not UTF-8")
                continue
            if mode == "120000":
                files.setdefault(rel, None)
            else:
                files.setdefault(
                    rel, lambda oid=oid: _git(root, "cat-file", "blob", oid).decode("utf-8"))
        break
    return commit, files


def _refuse(reason):
    """A reader for a file that is listed but cannot be read."""
    def read():
        raise AnalysisError(reason)
    return read


def _dir_file(root, rel):
    """The text of a file under root, or None if there is none. A symbolic link on
    the way is refused, as for a workflow."""
    full = root
    for part in rel.split("/"):
        full = os.path.join(full, part)
        if os.path.islink(full):
            raise AnalysisError("a symbolic link, not read")
    if not os.path.isfile(full):
        return None
    with open(full, encoding="utf-8") as f:
        return f.read()


def _git_file(root, commit, rel):
    """The text of a file at a commit, or None if there is none."""
    parts = rel.split("/")
    for n in range(1, len(parts) + 1):
        entry = _git(root, "ls-tree", "-z", "--full-tree", commit, "--", "/".join(parts[:n]))
        if not entry:
            return None
        mode, kind, oid = entry.split(b"\t", 1)[0].decode().split(" ")
        if mode == "120000":
            raise AnalysisError("a symbolic link, not read")
    return _git(root, "cat-file", "blob", oid).decode("utf-8") if kind == "blob" else None


def _dir_reader(root, forge="github"):
    """path -> function returning the text of each workflow file under DIR, in
    the first of the forge's workflow directories that exists (a symbolic link
    maps to None)."""
    if not os.path.isdir(root):
        raise AnalysisError("%s: not a directory" % root)

    def read(rel):
        with open(os.path.join(root, *rel.split("/")), encoding="utf-8") as f:
            return f.read()
    for wdir in FORGE_DIRS[forge]:
        full = os.path.join(root, *wdir.split("/"))
        if not os.path.isdir(full):
            continue
        files = {}
        for top, dirs, names in os.walk(full):
            dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(top, d)))
            for name in names:
                rel = os.path.relpath(os.path.join(top, name), root).replace(os.sep, "/")
                files[rel] = None if os.path.islink(os.path.join(top, name)) else \
                    (lambda rel=rel: read(rel))
            if forge == "github":
                break  # GitHub reads the directory only
        return files
    return {}


def _job_order(jobs):
    """Job ids with every job after the jobs it needs; otherwise sorted.
    A needs cycle or a missing job is ignored (GitHub refuses both)."""
    order, done = [], set()

    def visit(job_id, path):
        if job_id in done or job_id in path or job_id not in jobs:
            return
        needs = jobs[job_id].get("needs") if isinstance(jobs[job_id], dict) else None
        for need in [needs] if isinstance(needs, str) else (needs if isinstance(needs, list) else []):
            if isinstance(need, str):
                visit(need, path + (job_id,))
        done.add(job_id)
        order.append(job_id)

    for job_id in sorted(jobs):
        visit(job_id, ())
    return order


class Repo(object):
    """The readable workflows of a repository, from the directory or, with
    `ref`, from git at that ref. Files that cannot be read are listed in
    `refused` as sorted (file, reason) pairs and left out. A job that calls a
    missing local workflow is listed there too, but its file is still read.
    analyse() adds the composite actions that could not be read. fetch, given
    (owner, repo, path, ref), returns the text of an action in another
    repository; without it those actions are not read."""

    def __init__(self, root, ref=None, forge="github", cache_mode_default="read", fetch=None):
        if forge not in FORGE_DIRS:
            raise AnalysisError("unknown forge %s (one of %s)" % (forge, ", ".join(FORGES)))
        if cache_mode_default not in CACHE_MODE_DEFAULTS:
            raise AnalysisError("unknown cache-mode default %s (one of %s)" % (
                cache_mode_default, ", ".join(CACHE_MODE_DEFAULTS)))
        if fetch and forge != "github":
            raise AnalysisError("actions are fetched from GitHub only, not with forge " + forge)
        self.cache_mode_default = cache_mode_default
        self.fetch = fetch
        self._actions = {}  # name of an action -> (its file, the parsed document or None)
        self.root = root
        self.forge = forge
        self.workflows = {}
        self.commit = None  # with ref, the full id of the commit it names
        refused = {}
        if ref is None:
            files = _dir_reader(root, forge)
        else:
            self.commit, files = _git_reader(root, ref, forge)
        for rel in sorted(files):
            if not rel.endswith((".yml", ".yaml")):
                continue
            if files[rel] is None:
                refused[rel] = "a symbolic link, not read"
                continue
            try:
                wf = _check(yamlsubset.load(files[rel]()))
                if forge == "forgejo":
                    _drop_trigger(wf, "workflow_run")  # Forgejo has no workflow_run event
                self.workflows[rel] = wf
            except yamlsubset.YamlError as e:
                refused[rel] = "line %d: %s" % (e.line, e.message)
            except AnalysisError as e:
                refused[rel] = str(e)
            except (OSError, UnicodeDecodeError) as e:
                refused[rel] = str(e)
        for rel in refused:
            self.workflows.pop(rel, None)
        # A call to a local reusable workflow that does not exist is named like
        # a refused file, but only that job is skipped; the caller's other jobs
        # are still analysed. A call to one that was refused is skipped silently.
        missing = []
        for rel in sorted(self.workflows):
            for job_id, job in sorted(self.workflows[rel]["jobs"].items()):
                uses = job.get("uses")
                if isinstance(uses, str) and uses.startswith("./"):
                    target = uses[2:].split("@")[0]
                    if target not in self.workflows and target not in refused:
                        missing.append((rel, "job %r calls %s, which is not in %s" % (
                            job_id, uses, rel.rsplit("/", 1)[0])))
        self.refused = sorted(list(refused.items()) + missing)

    def name_of(self, rel):
        name = self.workflows[rel].get("name")
        return name if isinstance(name, str) else rel

    def contexts_for(self, rel, seen=()):
        """Every untrusted context a workflow can run in, through its own
        triggers or a chain of workflow_run triggers."""
        out = []
        triggers = triggers_of(self.workflows[rel])
        for t in sorted(triggers):
            if t in UNTRUSTED_TRIGGERS:
                out.append(Context(t, t, frozenset(), None, None))
        run = triggers.get("workflow_run")
        if "workflow_run" in triggers:
            wanted = run.get("workflows") if isinstance(run, dict) else None
            wanted = [wanted] if isinstance(wanted, str) else (wanted or [])
            for upstream in sorted(set(w for w in wanted if isinstance(w, str))):
                matches = [r for r in sorted(self.workflows) if self.name_of(r) == upstream]
                if not matches:
                    out.append(Context("unknown@%s>workflow_run" % upstream,
                                       "workflow_run", frozenset(), None, None))
                for up in matches:
                    if up in seen or up == rel:
                        continue
                    for t in sorted(triggers_of(self.workflows[up])):
                        if t in UPSTREAM_UNTRUSTED:
                            out.append(Context("%s@%s>workflow_run" % (t, up), "workflow_run",
                                               frozenset(), None, None))
                    for ctx in self.contexts_for(up, seen + (rel,)):
                        if ctx.trigger == "workflow_run":
                            out.append(Context("%s@%s>workflow_run" % (ctx.chain, up),
                                               "workflow_run", frozenset(), None, None))
        return out

    def _refuse_action(self, name, reason):
        self.refused = sorted(set(self.refused) | {(name, reason)})

    def _action_file(self, uses):
        """(file, document) of the composite action a step calls; the document is None
        if it is not a composite action or cannot be read."""
        if uses.startswith("./"):
            path = posixpath.normpath(uses[2:].strip("/") or ".")
            if path != "." and (not _LOCAL_ACTION.fullmatch(path) or ".." in path.split("/")):
                return uses, None
            names = [n if path == "." else path + "/" + n for n in ACTION_FILES]

            def read():
                for name in names:
                    text = _dir_file(self.root, name) if self.commit is None else \
                        _git_file(self.root, self.commit, name)
                    if text is not None:
                        return name, text
                return names[0], None
        else:
            m = _REMOTE_ACTION.fullmatch(uses)
            if not self.fetch or not m or _action(uses) in AGENT_ACTIONS or \
                    ".." in re.split("/", uses.replace("@", "/")):
                return uses, None
            names = [uses]

            def read():
                return uses, self.fetch(m.group(1), m.group(2), m.group(3).strip("/"), m.group(4))
        key = names[0]
        if key not in self._actions:
            self._actions[key] = (key, None)
            try:
                name, text = read()
                doc = yamlsubset.load(text) if text is not None else None
                runs = doc.get("runs") if isinstance(doc, dict) else None
                if isinstance(runs, dict) and str(runs.get("using")).lower() == "composite" \
                        and isinstance(runs.get("steps"), list):
                    self._actions[key] = (name, doc)
            except yamlsubset.YamlError as e:
                self._refuse_action(key, "line %d: %s" % (e.line, e.message))
            except (AnalysisError, OSError, UnicodeDecodeError) as e:
                self._refuse_action(key, str(e))
        return self._actions[key]

    def _expand(self, steps):
        """(steps, labels, inside, returned): the steps of a job with those of every
        composite action placed after the step that calls it, and their names for a
        record. inside maps the index of a step that came from an action to (index of
        the calling step, the action's file); returned is as in _follow()."""
        out, labels, inside, job_returned = [], [], {}, {}

        def add(step, label, parent, name, stack, returned):
            index = len(out)
            step = _follow(step, returned)
            out.append(step)
            labels.append(label)
            if parent is not None:
                inside[index] = (parent, name)
            uses = step.get("uses")
            if not isinstance(uses, str) or uses.startswith("docker://"):
                return
            file, doc = self._action_file(uses)
            if doc is None or file in stack:
                return
            if len(stack) >= MAX_ACTION_DEPTH or \
                    len(out) + len(doc["runs"]["steps"]) > MAX_ACTION_STEPS:
                self._refuse_action(file, "not followed: too many actions inside actions")
                return
            declared = doc.get("inputs") if isinstance(doc.get("inputs"), dict) else {}
            inputs = dict((k.lower(), v.get("default") or "") for k, v in declared.items()
                          if isinstance(k, str) and isinstance(v, dict))
            with_ = step.get("with") if isinstance(step.get("with"), dict) else {}
            inputs.update((k.lower(), v) for k, v in with_.items() if isinstance(k, str))
            prefix = "action%d-" % index
            own = {}  # what the actions called in this action return
            try:
                for i, inner in enumerate(doc["runs"]["steps"]):
                    if not isinstance(inner, dict):
                        continue
                    inner_label = "%s > %s" % (label, _label(inner, i))
                    inner = _fill(inner, inputs, prefix)
                    if isinstance(inner.get("id"), str):
                        inner["id"] = prefix + inner["id"]
                    if isinstance(step.get("env"), dict):
                        env = inner.get("env") if isinstance(inner.get("env"), dict) else {}
                        inner["env"] = dict(step["env"], **env)
                    inner["if"] = " ".join(c for c in (step.get("if"), inner.get("if"))
                                           if isinstance(c, str))
                    add(inner, inner_label, index, file, stack + (file,), own)
                outputs = doc.get("outputs") if isinstance(doc.get("outputs"), dict) else {}
                if isinstance(step.get("id"), str):
                    returned[step["id"].lower()] = dict(
                        (k.lower(), _follow(_fill(v.get("value") or "", inputs, prefix), own))
                        for k, v in outputs.items() if isinstance(k, str) and isinstance(v, dict))
            except AnalysisError as e:
                self._refuse_action(file, str(e))

        for i, step in enumerate(steps):
            add(step, _label(step, i), None, None, (), job_returned)
        return out, labels, inside, job_returned

    def analyse(self):
        records = set()
        for rel in sorted(self.workflows):
            for ctx in self.contexts_for(rel):
                self._workflow(rel, ctx, records, ())
        self._cache(records)
        return sorted(records)

    def _cache(self, records):
        """Paths through the Actions cache: a job that checks out or fetches pull
        request code in an untrusted run, and a job in a push, release or other
        default-branch run that uses the same cache step afterwards. On GitHub the
        first job must be able to save to the cache and the second to restore it."""
        github = self.forge == "github"  # the other forges have no cache-mode
        writers = []  # (source, workflow, job, cache step names)
        for rel in sorted(self.workflows):
            for ctx in self.contexts_for(rel):
                if ctx.trigger in _REVIEW:
                    continue
                for job_id, job in sorted(self.workflows[rel]["jobs"].items()):
                    mode = cache_mode(self.workflows[rel], job) or self.cache_mode_default
                    if github and mode in ("read", "none"):
                        continue
                    steps = [x if isinstance(x, dict) else {} for x in job.get("steps") or []]
                    checkouts = head_checkouts(steps)
                    for i, step in enumerate(steps):
                        action = _action(step.get("uses"))
                        if action in AGENT_ACTIONS and agent_runs_code(agent_detail(
                                action, step.get("with") if isinstance(step.get("with"), dict)
                                else {}, (job.get("if"), step.get("if")))):
                            # Code it runs can save any cache entry with the
                            # job's cache token, not only through a cache step.
                            writers.append(("%s@%s>cache:event text read by agent"
                                            % (ctx.chain, rel), rel, job_id, None))
                            break
                        what = None
                        if i in checkouts:
                            what = "checkout of pull request head"
                        elif isinstance(step.get("run"), str) and HEAD_FETCH.search(step["run"]):
                            what = "fetch of pull request head"
                        if what:
                            names = set(filter(None, (cache_step(x) for x in steps[i + 1:])))
                            if names:
                                writers.append(("%s@%s>cache:%s" % (ctx.chain, rel, what),
                                                rel, job_id, names))
                            break
        if not writers:
            return
        for rel in sorted(self.workflows):
            wf = self.workflows[rel]
            if not set(triggers_of(wf)) & set(CACHE_READER_TRIGGERS):
                continue
            for job_id, job in sorted(wf["jobs"].items()):
                if github and cache_mode(wf, job) in ("none", "write-only"):
                    continue
                steps = [x if isinstance(x, dict) else {} for x in job.get("steps") or []]
                perms = job["permissions"] if "permissions" in job else wf.get("permissions")
                sinks = _permissions(perms)
                env = job.get("environment")
                env = env.get("name") if isinstance(env, dict) else env
                if isinstance(env, str):
                    sinks.add("environment:" + env)
                sinks |= secret_names([wf.get("env"), job.get("env")])
                for source, wrel, wjob, names in writers:
                    if (wrel, wjob) == (rel, job_id):
                        continue
                    for i, step in enumerate(steps):
                        name = cache_step(step)
                        if name is None or (names is not None and name not in names):
                            continue
                        # A writer that can save any entry reaches the steps
                        # that certainly restore one: actions/cache, a setup
                        # action's cache, or the repository's own action.
                        if names is None and not (name == "actions/cache" or name.startswith(
                                "./") or _action(step.get("uses")) in CACHE_SETUP_ACTIONS):
                            continue
                        held = set(sinks)
                        for later in steps[i:]:
                            held |= secret_names([later.get("run"), later.get("with"),
                                                  later.get("env")])
                        for sink in held:
                            records.add(Record(source, rel, job_id, _label(step, i), sink,
                                               "cache step " + name))
                        break

    def _workflow(self, rel, ctx, records, stack):
        wf = self.workflows[rel]
        # needs.JOB.outputs.NAME (lower case) -> the untrusted sources it carries.
        # Jobs run after the jobs they need, so their outputs are known first.
        outputs, heads = {}, set()
        for job_id in _job_order(wf["jobs"]):
            job = wf["jobs"][job_id]
            if isinstance(job.get("uses"), str):
                self._call(rel, job_id, job, ctx, records, stack)
            else:
                outputs.update(self._job(rel, wf, job_id, job, ctx, records, outputs,
                                         heads))

    def _job(self, rel, wf, job_id, job, ctx, records, needed, heads):
        """Record the paths in one job; return the job's outputs that carry
        untrusted sources, keyed needs.JOB.outputs.NAME. The names of the
        outputs that select the pull request's head are added to `heads`."""
        steps, labels, inside, returned = self._expand(
            [s if isinstance(s, dict) else {} for s in job.get("steps") or []])
        shared_env = [wf.get("env"), job.get("env")]

        def allowed(names):
            if ctx.secrets_allowed is None:
                return names
            return set(n for n in names if n in TOKEN_SECRETS
                       or n[len("secrets."):].lower() in ctx.secrets_allowed
                       or (n == "secrets.*" and ctx.secrets_allowed))

        perms = job["permissions"] if "permissions" in job else wf.get(
            "permissions", ctx.caller_permissions)
        job_sinks = _permissions(perms)
        env = job.get("environment")
        env = env.get("name") if isinstance(env, dict) else env
        if isinstance(env, str):
            job_sinks.add("environment:" + env)
        job_sinks |= allowed(secret_names(shared_env))

        def tainted(env):
            """Environment variable name -> the untrusted contexts its value
            expands. A variable only carries the text as data; it becomes an
            entry where a ${{ env.NAME }} expression pastes it into a step, or
            where the script evaluates it or writes it to GITHUB_ENV."""
            out = {}
            for key in sorted(env) if isinstance(env, dict) else ():
                out[key.upper()] = sources(contexts(env[key]))
            return out

        def sources(names):
            """Untrusted contexts among `names`, plus what the outputs of
            needed jobs among them carry."""
            out = untrusted(names, ctx.trigger, ctx.tainted_inputs)
            for name in names:
                out |= needed.get(name.lower(), set())
            return out

        shared = {}
        for env in shared_env:
            shared.update(tainted(env))

        # Where untrusted input enters the job: (step index, source).
        entries = set()
        details = {}
        written = {}  # step index -> sources its script writes to GITHUB_OUTPUT
        checkouts, head_value = _heads(steps, heads)
        listers = set(s["id"].lower() for s in steps if isinstance(s.get("id"), str)
                      and _action(s.get("uses")) in FILENAME_ACTIONS)
        # Step id -> output key ("*" for any) -> the untrusted text a script
        # set it from, for steps whose outputs are not tracked otherwise.
        step_out = {}
        pr_code = False  # pull request code has been checked out or fetched
        for i, step in enumerate(steps):
            variables = dict(shared, **tainted(step.get("env")))
            listed, direct = name_list_variables(step.get("run")) if pr_code else (set(), False)
            for name in listed:
                variables[name] = {"changed file names"}
            used = contexts([step.get("run"), step.get("with")])
            for name in sources(used):
                entries.add((i, name))
            for name in used:
                if name.startswith("env."):
                    for origin in variables.get(name[4:].upper(), ()):
                        entries.add((i, origin))
                part = name.lower().split(".")
                if part[0] == "steps" and len(part) > 3 and part[1] in listers and \
                        part[2] == "outputs" and not part[3].endswith("_count") and \
                        not part[3].startswith(("any_", "only_")):
                    entries.add((i, "changed file names"))
                if part[0] == "steps" and len(part) > 3 and part[2] == "outputs":
                    keys = step_out.get(part[1], {})
                    for origin in keys.get(part[3], set()) | keys.get("*", set()):
                        entries.add((i, origin))
            for name in shell_sink_variables(step.get("run")):
                for origin in variables.get(name, ()):
                    entries.add((i, origin))
            written[i] = set(origin for name in shell_sink_variables(step.get("run"), OUTPUT_SINK)
                             for origin in variables.get(name, ()))
            if direct:
                written[i].add("changed file names")
            action = _action(step.get("uses"))
            with_ = step.get("with") if isinstance(step.get("with"), dict) else {}
            sid = step.get("id").lower() if isinstance(step.get("id"), str) else None
            if sid and ctx.trigger in UNTRUSTED_TRIGGERS:
                if action == "actions/github-script":
                    step_out[sid] = script_outputs(with_.get("script"))
                elif listed or direct:
                    step_out[sid] = {"*": set(written[i])}
            head = ctx.trigger not in _REVIEW
            if head and i in checkouts:
                entries.add((i, "checkout of pull request head"))
                pr_code = True
            if head and isinstance(step.get("run"), str) and HEAD_FETCH.search(step["run"]):
                entries.add((i, "fetch of pull request head"))
                pr_code = True
            if ctx.trigger == "workflow_run" and upstream_artifact(action, with_):
                entries.add((i, "artifact from upstream run"))
            if action in AGENT_ACTIONS:
                entries.add((i, "event text read by agent"))
                details[i] = agent_detail(action, with_, (job.get("if"), step.get("if")))

        # A token given to actions/checkout is written to the checkout's git
        # configuration, unless persist-credentials is false, so every later
        # step of the job can read it. stored maps it to the first such step;
        # a source reaches it at that step or, if later, where it enters.
        stored = {}
        for i, step in enumerate(steps):
            with_ = step.get("with") if isinstance(step.get("with"), dict) else {}
            if _action(step.get("uses")) == "actions/checkout" and \
                    str(with_.get("persist-credentials", "true")).strip().lower() != "false":
                # The job's own token is already a sink through its permissions.
                for name in allowed(secret_names(with_.get("token"))) - set(TOKEN_SECRETS):
                    stored.setdefault(name, i + 1)

        def parents(i):
            while i in inside:
                i = inside[i][0]
                yield i

        def place(i, detail="-"):
            """The detail, with the action's file if step i came from an action."""
            if i not in inside:
                return detail
            return ("" if detail == "-" else detail + "; ") + "in action " + inside[i][1]

        for start, what in sorted(entries):
            if any((p, what) in entries for p in parents(start)):
                continue  # already entered at the step that calls the action
            source = "%s:%s" % (ctx.chain, what)
            entry = place(start, details[start] if what == "event text read by agent" else "-")
            for sink in job_sinks:
                records.add(Record(source, rel, job_id, labels[start], sink, entry))
            for i in range(start, len(steps)):
                step = steps[i]
                held = allowed(secret_names([step.get("run"), step.get("with"),
                                             step.get("env")]))
                held |= set(n for n, first in stored.items() if i == max(start, first))
                # What the calling step passes to an action is reported at that step.
                caller = steps[inside[i][0]] if i in inside and start <= inside[i][0] else {}
                for sink in held - secret_names([caller.get("with"), caller.get("env")]):
                    records.add(Record(source, rel, job_id, labels[i], sink, entry))
                action = _action(step.get("uses"))
                credential = held or job_sinks & {"permissions.id-token:write"} or \
                    allowed(secret_names(shared_env))
                if action in AGENT_ACTIONS and credential:
                    records.add(Record(source, rel, job_id, labels[i], "agent:" + action,
                                       place(i, details[i])))

        # A job output carries what reaches the step it reads: every source that
        # entered at or before that step, as for the steps themselves, and the
        # untrusted variables that step writes to GITHUB_OUTPUT.
        index = dict((s["id"].lower(), i) for i, s in enumerate(steps) if isinstance(s.get("id"), str))
        # The outputs of an action are set by its last step.
        last = {}
        for i in inside:
            for p in parents(i):
                last[p] = max(i, last.get(p, i))
        carried = {}
        declared = _follow(job.get("outputs"), returned)
        for key in sorted(declared) if isinstance(declared, dict) else ():
            names = contexts(declared[key])
            found = sources(names)
            if head_value(declared[key]):
                heads.add("needs.%s.outputs.%s" % (job_id.lower(), key.lower()))
            for name in names:
                part = name.lower().split(".")
                if part[0] == "steps" and len(part) > 2 and part[1] in index:
                    at = index[part[1]]
                    found |= set(what for start, what in entries if start <= last.get(at, at))
                    found |= written[at]
            if found:
                carried["needs.%s.outputs.%s" % (job_id.lower(), key.lower())] = found
        return carried

    def _call(self, rel, job_id, job, ctx, records, stack):
        uses = job["uses"]
        with_ = job.get("with") if isinstance(job.get("with"), dict) else {}
        tainted = frozenset(k for k in sorted(with_) if untrusted(
            contexts(with_[k]), ctx.trigger, ctx.tainted_inputs))
        secrets = job.get("secrets")
        if secrets == "inherit":
            passed = None if ctx.secrets_allowed is None else ctx.secrets_allowed
        elif isinstance(secrets, dict):
            passed = frozenset(name.lower() for name in secrets)
        else:
            passed = frozenset()
        perms = job["permissions"] if "permissions" in job else self.workflows[rel].get(
            "permissions", ctx.caller_permissions)
        if not uses.startswith("./"):
            # A workflow in another repository: report what is handed to it.
            if tainted:
                sinks = ["secrets:inherit"] if secrets == "inherit" else sorted(
                    secret_names(secrets))
                sinks += sorted(_permissions(perms))
                for name in sorted(tainted):
                    for sink in sinks:
                        records.add(Record("%s:%s" % (ctx.chain, "with." + name), rel, job_id,
                                           uses, sink, "-"))
            return
        target = uses[2:].split("@")[0]
        if target not in self.workflows or target in stack:
            return
        inner = Context("%s@%s>workflow_call" % (ctx.chain, rel), ctx.trigger,
                        frozenset(name.lower() for name in tainted),
                        passed, perms)
        self._workflow(target, inner, records, stack + (rel,))
