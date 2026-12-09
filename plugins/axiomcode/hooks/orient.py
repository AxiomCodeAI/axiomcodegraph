#!/usr/bin/env python3
"""UserPromptSubmit: say once that a repository has no call graph yet, and how to build one.

A repository with no graph cannot discover from any surface that one is available, so the first task prompt
in it is told, once. A repository with a graph hears nothing from this hook.

Rules it holds itself to:
  · ONCE per session: repeating it on every prompt is noise that changes nothing after the first.
  · SILENT otherwise: a tree with a graph, a tree too small to be a codebase, a workspace above an indexed
    project, a prompt too short to carry a task.
"""
import os, re, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _host, _where

MARK = '.axiomcode/.oriented-{}'       # once per session: keyed by session id (one stamp per repo never fired again)

try:
    ev = _host.read()
except Exception:
    sys.exit(0)
_host.capture('UserPromptSubmit')

def repo_root(start):
    """The repository the prompt is about, which is not always where the shell happens to be.

    A graph lives at the root; an agent working in a subdirectory would otherwise be told the
    repository has none and sent into a multi-minute rebuild for a graph it already has. Nearest
    ancestor holding one wins; failing that the git root, so a repo that has never been indexed
    still reports against its root rather than against a subdirectory.
    """
    cur = os.path.realpath(start)
    while True:
        if os.path.exists(os.path.join(cur, '.axiomcode', 'out', 'graph.sqlite')):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    try:
        r = subprocess.run(['git', '-C', start, 'rev-parse', '--show-toplevel'],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return os.path.realpath(start)


prompt = (ev.get('prompt') or '').strip()

def prompt_root(prompt):
    """the graph above a path the prompt names. A task given from a directory with no graph ("fix X in
    /work/app/src/Y.java", "the repo is /work/app") is about that tree, and the working directory says nothing about it."""
    for m in re.finditer(r'(?:^|[\s\'"`(=])((?:/|~/)[^\s\'"`),;]+)', prompt):
        p = os.path.expanduser(m.group(1).rstrip('.:'))
        p = re.sub(r':\d+(?::\d+)?$', '', p)                  # file:line
        if os.path.exists(p):
            r = _where.root_of(p)
            if r:
                return r
    return None

_where.session(ev.get('session_id'))
cwd = prompt_root(prompt) or repo_root(ev.get('cwd') or os.getcwd())
if len(prompt) < 25:                                   # too short to carry a task
    sys.exit(0)
# a harness event delivered as a prompt (a background task finishing, a monitor line) is not the task, and
# telling it spends the session's one notice on words like "task summary monitor event"
if prompt.startswith(('<task-notification>', '<system-reminder>', '[SYSTEM NOTIFICATION')):
    sys.exit(0)
stamp = os.path.join(cwd, MARK.format(ev.get('session_id') or 'x'))
if os.path.exists(stamp):
    sys.exit(0)

if not os.path.exists(os.path.join(cwd, '.axiomcode', 'out', 'graph.sqlite')):
    # The SILENT rule below is about having no ANSWER -- no index entry matches, nothing ranked. This is the
    # other case: there is no graph at all, so the caller cannot discover from any surface that one is available.
    # It is the only moment where saying nothing guarantees the skill is never used, so it says one thing and
    # takes the same once-per-repo stamp. Still bounded, still never repeated, and still silent where it would
    # be noise: a tree with no source in a supported language has nothing to offer and says nothing.
    EXT = _where.SOURCE_EXT
    SKIP = {'node_modules', '.git', 'dist', 'build', 'target', 'venv', '.venv', '__pycache__', 'obj'}
    found = 0
    for root, dirs, files in os.walk(cwd):
        dirs[:] = [d for d in dirs if d not in SKIP and not d.startswith('.')]
        found += sum(1 for f in files if f.endswith(EXT))
        if found >= 25:                                    # enough to be a codebase rather than a script
            break
    if found < 25:
        sys.exit(0)
    # a directory ABOVE an indexed tree (a workspace holding the project, its worktrees, its copies) is not a repository
    # without a graph: saying so would send the agent to rebuild what it already has. Two levels down is where they sit.
    def _below(d, depth):
        try: subs = [e.path for e in os.scandir(d) if e.is_dir() and e.name not in SKIP and not e.name.startswith('.')]
        except OSError: return False
        return any(_where.has_graph(x) or (depth > 1 and _below(x, depth - 1)) for x in subs)
    if _below(cwd, 2):
        sys.exit(0)
    try:
        os.makedirs(os.path.dirname(stamp), exist_ok=True)
        open(stamp, 'w').write('1')
    except Exception:
        pass
    entry = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                          '..', 'skills', 'axiomcode', 'scripts', 'axiomcode'))
    # A build that ran and failed leaves the output directory and its log behind. Telling that caller to
    # "build one" invites them to repeat the failure; the log already says why it stopped.
    log = os.path.join(cwd, '.axiomcode', 'build.log')
    if os.path.isdir(os.path.join(cwd, '.axiomcode', 'out')) and os.path.exists(log):
        print("graph: a build ran here and produced no graph, so callers, change impact and test selection "
              "are unavailable.")
        print(f"  {log} says why it stopped; `{entry} index` re-runs it once that is addressed.")
    else:
        print("graph: this repository has no call graph yet, so callers, change impact and test selection are "
              "unavailable until one is built.")
        print(f"  `{entry} index` builds it (minutes on a large tree, once per commit); every other verb needs it.")
    sys.exit(0)
