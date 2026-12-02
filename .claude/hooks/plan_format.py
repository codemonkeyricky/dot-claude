"""Shared task-plan format, file tree validation, and dependency graph."""

import fnmatch
import json
import re

CHAIN_MIN = 4


def fenced_blocks(text, info="tasks"):
    """(bodies of ```<info> fences, error or None). The info string must be exactly info (tasks or files)."""
    bodies, cur = [], None
    for line in text.splitlines():
        if cur is None:
            if re.match(r"^\s*```\s*" + re.escape(info) + r"\s*$", line):
                cur = []
        elif line.strip() == "```":
            bodies.append("\n".join(cur))
            cur = None
        else:
            cur.append(line)
    if cur is not None:
        return bodies, "unterminated ```%s block (no closing ```)" % info
    return bodies, None


def validate_tasks(raw):
    """(normalised tasks, problems). Needs targets are checked after all ids are known."""
    problems, items = [], []
    for i, t in enumerate(raw, 1):
        if not isinstance(t, dict):
            problems.append("task #%d must be a JSON object" % i)
            continue
        tid = t.get("id")
        if not isinstance(tid, str) or not tid.strip():
            problems.append("task #%d: id must be a non-empty string" % i)
            continue
        if re.search(r"[\s,\[\]]", tid):
            problems.append('task "%s": id must not contain spaces, commas or square brackets (the ```files block '
                            "tags leaves with ids)" % tid)
            continue
        label = 'task "%s"' % tid
        if any(x["id"] == tid for x in items):
            problems.append('duplicate id "%s"' % tid)
        subj = t.get("subject")
        if not isinstance(subj, str) or not subj.strip():
            problems.append("%s: subject must be a non-empty string" % label)
        writes = t.get("writes")
        if not isinstance(writes, list) or not all(isinstance(w, str) and w.strip() for w in writes):
            problems.append('%s: writes must be a list of non-empty path strings (use [] for none)' % label)
            writes = []
        else:
            bad = [w for w in writes if not write_renderable(w)]
            if bad:
                problems.append('%s: write %s cannot be written in a ```files block (no leading or trailing spaces, '
                                'tabs or line breaks, and no leading "| " or "├── " style connector); rename it'
                                % (label, json.dumps(bad[0], ensure_ascii=False)))
        needs = t.get("needs")
        if needs is None:
            needs = {}
        if not isinstance(needs, dict):
            problems.append('%s: needs must be an object {"other_id": "reason"}' % label)
            needs = {}
        for k, r in needs.items():
            if not isinstance(r, str) or not r.strip():
                problems.append('%s: needs["%s"] needs a non-empty reason string' % (label, k))
        dispatch = t.get("dispatch", True)
        if not isinstance(dispatch, bool):
            problems.append("%s: dispatch must be true or false" % label)
            dispatch = True
        items.append({"id": tid, "subject": subj, "writes": writes,
                      "needs": {str(k): r for k, r in needs.items()}, "dispatch": dispatch})
    ids = {x["id"] for x in items}
    for x in items:
        for k in x["needs"]:
            if k == x["id"]:
                problems.append('task "%s": needs itself' % x["id"])
            elif k not in ids:
                problems.append('task "%s": needs unknown id "%s"' % (x["id"], k))
    return items, problems


def parse_plan(text):
    """(doc {serial_reason, tasks}, None) or (None, problems)."""
    bodies, err = fenced_blocks(text)
    if err:
        return None, [err]
    if not bodies:
        return None, ["no ```tasks block in the plan"]
    if len(bodies) > 1:
        return None, ["the plan has %d ```tasks blocks; keep exactly one" % len(bodies)]
    try:
        data = json.loads(bodies[0])
    except ValueError as e:
        return None, ["JSON invalid in the ```tasks block: %s" % e]
    serial = None
    if isinstance(data, list):
        raw = data
    elif isinstance(data, dict):
        raw = data.get("tasks")
        if not isinstance(raw, list):
            return None, ['"tasks" must be an array in the ```tasks object']
        if "serial_reason" in data:
            serial = data["serial_reason"]
            if not isinstance(serial, str) or not serial.strip():
                return None, ['"serial_reason" must be a non-empty string when present']
    else:
        return None, ['the ```tasks block must be a JSON array, or an object {"serial_reason": ..., "tasks": [...]}']
    items, problems = validate_tasks(raw)
    if problems:
        return None, problems
    return {"serial_reason": serial, "tasks": items}, None


# ---- files block -----------------------------------------------------------

LEAF_LINE = re.compile(r"^(.*\S)\s+\[([^\[\]]*)\]\s*(.*)$")
DIR_LINE = re.compile(r"^(.*?/)(?:\s.*)?$")
TREE_CONNECTORS = ("├── ", "└── ", "|-- ", "`-- ")


def name_start(line):
    """Column where a tree line's name starts: after leading spaces, tree connectors (each with its space) and
    bare vertical rules (│ or | followed by a space). None when a tab sits in the indentation."""
    i = 0
    while i < len(line):
        c = line[i]
        if c == " ":
            i += 1
        elif c == "\t":
            return None
        elif line.startswith(TREE_CONNECTORS, i):
            i += 4
        elif c in "│|" and line[i + 1:i + 2] == " ":
            i += 1
        else:
            break
    return i


def read_tree_line(line):
    """(depth, kind, name, ids, problem) of one non-blank line with no trailing spaces. kind is "leaf" (name [ids];
    the name keeps any "/") or "dir" (name ending in "/"). problem is None, or "tab", "empty" or "shape"."""
    depth = name_start(line)
    if depth is None:
        return None, None, None, None, "tab"
    rest = line[depth:]
    leaf = LEAF_LINE.match(rest)
    if leaf:
        ids = set(x for x in re.split(r"[,\s]+", leaf.group(2)) if x)
        if not ids:
            return depth, None, None, None, "empty"
        return depth, "leaf", leaf.group(1), ids, None
    d = DIR_LINE.match(rest)
    if d:
        return depth, "dir", d.group(1), None, None
    return depth, None, None, None, "shape"


def parse_files_tree(body):
    """(leaves, problems) of a ```files body. A leaf is {"path", "ids": set, "line"}; its path is the leaf name joined
    to its ancestor directory names (a leaf with no ancestors keeps its name verbatim). Blank lines are skipped."""
    leaves, problems, stack = [], [], []  # stack: (depth, directory path ending in "/"), directories only
    file_depth = None  # depth of the previous line when that line was a valid file line
    for n, raw in enumerate(body.splitlines(), 1):
        line = raw.rstrip()
        if not line.strip():
            continue
        depth, kind, name, ids, problem = read_tree_line(line)
        this_file = None
        if problem == "tab":
            problems.append("files block line %d: use spaces, not tabs, in the ```files block" % n)
        elif problem == "empty":
            problems.append("files block line %d has an empty id list: %s" % (n, line.strip()))
        elif problem:
            problems.append("files block line %d is neither a directory (name ending in /) nor a file line "
                            "(name  [ids]  note): %s" % (n, line.strip()))
        elif file_depth is not None and depth > file_depth:
            problems.append("files block line %d is indented under a file line: %s" % (n, line.strip()))
        else:
            while stack and stack[-1][0] >= depth:
                stack.pop()
            parent = stack[-1][1] if stack else ""
            if kind == "leaf":
                leaves.append({"path": parent + name, "ids": ids, "line": n})
                this_file = depth
            else:
                stack.append((depth, parent + name))
        file_depth = this_file
    return leaves, problems


def tree_problems(tasks, leaves):
    """Problems comparing the leaves of a ```files tree with the tasks' writes (see the module docstring)."""
    writers, first = {}, {}
    for t in tasks:
        for w in t["writes"]:
            n = norm_path(w)
            writers.setdefault(n, set()).add(t["id"])
            first.setdefault(n, w)
    counts = {}
    for lf in leaves:
        n = norm_path(lf["path"])
        counts[n] = counts.get(n, 0) + 1
    problems = []
    for n, ids in writers.items():
        if n not in counts:
            problems.append("files block is missing %s (written by %s)"
                            % (first[n], ", ".join("#" + x for x in sorted(ids))))
    for lf in leaves:
        n = norm_path(lf["path"])
        if n not in writers:
            problems.append("files block lists %s, which no task writes" % lf["path"])
        elif lf["ids"] != writers[n]:
            problems.append("files block: %s is tagged [%s] but is written by [%s]"
                            % (lf["path"], ", ".join(sorted(lf["ids"])), ", ".join(sorted(writers[n]))))
        if counts[n] > 1:
            problems.append("files block lists %s more than once" % lf["path"])
    out = []
    for p in problems:
        if p not in out:
            out.append(p)
    return out


def files_problems(text, tasks):
    """Problems with the plan's ```files block against the tasks' writes ([] when it is fine). With no writes at all,
    a block of directory lines (or an empty one) passes; only file lines are a problem."""
    bodies, err = fenced_blocks(text, "files")
    if err:
        return [err]
    any_writes = any(t["writes"] for t in tasks)
    if not bodies:
        return ["no ```files block in the plan"] if any_writes else []
    if len(bodies) > 1:
        return ["the plan has %d ```files blocks; keep exactly one" % len(bodies)]
    leaves, problems = parse_files_tree(bodies[0])
    if not any_writes:
        if leaves:
            return ["no task writes a file, so the ```files block must have no file lines"]
        return problems
    return problems + tree_problems(tasks, leaves)


def tree_segments(w):
    """(segments, is_dir) when write w can be drawn as a nested tree leaf: its normalised path has no leading "/" and
    no "//", and every segment survives parsing both as a directory line and as a leaf name. Else None."""
    p = w.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    is_dir = p.endswith("/")
    segs = (p[:-1] if is_dir else p).split("/")
    if p.startswith("/") or "//" in p or not all(segs):
        return None
    for i, seg in enumerate(segs):
        if read_tree_line(seg + "/")[1:3] != ("dir", seg + "/"):
            return None
        if i == len(segs) - 1:
            name = seg + "/" if is_dir else seg
            if read_tree_line(name + "  [A]")[1:3] != ("leaf", name):
                return None
    return segs, is_dir


def write_renderable(w):
    """True when write w can appear in a ```files block: as a nested tree leaf, or else as one top-level leaf line
    whose name is w itself (absolute paths, "//", segments that would not survive parsing)."""
    if w.splitlines() != [w]:
        return False
    if tree_segments(w) is not None:
        return True
    return read_tree_line(w + "  [A]")[1:3] == ("leaf", w)


def render_files_tree(tasks):
    """The ```files block generated from the tasks' writes. Writes are grouped by norm_path. A group becomes a leaf in
    the nested tree (directories merged, sorted by name, two spaces per level) when one of its spellings can be drawn
    there; otherwise it is one top-level leaf line holding the written path verbatim. Each leaf is tagged with its
    sorted task ids. parse_files_tree reads the result back to the same leaves."""
    groups = {}
    for t in tasks:
        for w in t["writes"]:
            g = groups.setdefault(norm_path(w), {"ids": set(), "spellings": []})
            g["ids"].add(t["id"])
            g["spellings"].append(w)
    root, top = {}, []
    for key in sorted(groups):
        g = groups[key]
        drawn = [(w, tree_segments(w)) for w in g["spellings"]]
        drawn = [d for d in drawn if d[1] is not None]
        if not drawn:
            top.append("%s  [%s]" % (g["spellings"][0], ", ".join(sorted(g["ids"]))))
            continue
        segs, is_dir = drawn[0][1]
        level = root
        for i, seg in enumerate(segs):
            node = level.setdefault(seg.lower(), {"name": seg, "ids": set(), "dir": False, "kids": {}})
            if i == len(segs) - 1:
                node["ids"] |= g["ids"]
                node["dir"] = is_dir
            level = node["kids"]
    lines = []

    def emit(level, depth):
        for key in sorted(level):
            node = level[key]
            pad = "  " * depth
            if node["ids"]:
                lines.append("%s%s%s  [%s]" % (pad, node["name"], "/" if node["dir"] else "",
                                               ", ".join(sorted(node["ids"]))))
            if node["kids"]:
                lines.append("%s%s/" % (pad, node["name"]))
                emit(node["kids"], depth + 1)

    emit(root, 0)
    return "\n".join(lines + top)


# ---- graph -----------------------------------------------------------------

def norm_path(p):
    s = p.replace("\\", "/").lower()
    while s.startswith("./"):
        s = s[2:]
    return s.rstrip("/")


def paths_overlap(a, b):
    na, nb = norm_path(a), norm_path(b)
    if na == nb:
        return True
    if nb.startswith(na + "/") or na.startswith(nb + "/"):
        return True
    return fnmatch.fnmatchcase(na, nb) or fnmatch.fnmatchcase(nb, na)


def writes_overlap(wa, wb):
    return any(paths_overlap(x, y) for x in wa for y in wb)


def build_edges(tasks):
    """{id: set of ids it waits on}: needs, plus earlier tasks with overlapping writes."""
    blockers = {t["id"]: set(t["needs"]) for t in tasks}
    for j, b in enumerate(tasks):
        for a in tasks[:j]:
            if writes_overlap(a["writes"], b["writes"]):
                blockers[b["id"]].add(a["id"])
    return blockers


def find_cycle(blockers):
    """A waits-on cycle as [n0, n1, ..., n0] (each waits on the next), or None."""
    color, stack = {}, []

    def visit(n):
        color[n] = 1
        stack.append(n)
        for m in sorted(blockers.get(n, ())):
            if color.get(m) == 1:
                return stack[stack.index(m):] + [m]
            if m not in color:
                c = visit(m)
                if c:
                    return c
        stack.pop()
        color[n] = 2
        return None

    for n in sorted(blockers):
        if n not in color:
            c = visit(n)
            if c:
                return c
    return None


def depths(blockers, weight=None):
    """{id: weight sum along the longest blocker chain ending at id} (weight defaults to 1 per node).
    Only call on an acyclic graph."""
    w = weight or {}
    memo = {}

    def d(n):
        if n not in memo:
            memo[n] = w.get(n, 1) + max([d(m) for m in blockers.get(n, ())] or [0])
        return memo[n]

    return {n: d(n) for n in blockers}


def lint(text, *, max_writes=8, require_files=True):
    """(doc, blockers, problems). doc is None on a parse or schema failure; blockers None on a cycle."""
    doc, problems = parse_plan(text)
    if doc is None:
        return None, None, problems
    tasks = doc["tasks"]
    blockers = build_edges(tasks)
    cyc = find_cycle(blockers)
    if cyc:
        return doc, None, ["dependency cycle: " + " -> ".join(cyc)
                           + " (each waits on the next); remove a needs entry or the overlapping writes"]
    limit = max_writes
    dispatch = [t["id"] for t in tasks if t["dispatch"]]
    problems = []
    for t in tasks:
        if t["dispatch"] and len(t["writes"]) > limit:
            problems.append("split #%s: %d write entries, the limit is %d (plan_max_writes); split the task so "
                            "each one writes at most %d paths" % (t["id"], len(t["writes"]), limit, limit))
    weight = {t["id"]: int(t["dispatch"]) for t in tasks}
    crit = max(depths(blockers, weight).values(), default=0)
    if len(dispatch) >= CHAIN_MIN and crit == len(dispatch) and doc["serial_reason"] is None:
        problems.append("the plan is a pure chain of %d dispatchable tasks (dispatchable critical path %d) with no "
                        "serial_reason; make independent tasks free of needs and overlapping writes, or add "
                        '"serial_reason" explaining why the work must be serial' % (len(dispatch), crit))
    if require_files:
        problems += files_problems(text, tasks)
    return doc, blockers, problems
