import ast
import contextlib
import filecmp
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def snapshot(project_dir, snapshot_dir):
    project_dir = Path(project_dir)
    snapshot_dir = Path(snapshot_dir)

    if snapshot_dir.exists():
        return False

    def ignore(directory, names):
        return [name for name in names if name in {".git", "node_modules", "__pycache__", ".venv"}]

    shutil.copytree(project_dir, snapshot_dir, ignore=ignore)
    return True


def find_changes(project_dir, snapshot_dir):
    project_dir = Path(project_dir)
    snapshot_dir = Path(snapshot_dir)
    ignored = {".git", "node_modules", "__pycache__", ".venv"}

    def files(root):
        result = set()
        for path in root.rglob("*"):
            if path.is_file() and not any(part in ignored for part in path.parts):
                result.add(path.relative_to(root).as_posix())
        return result

    project_files = files(project_dir)
    snapshot_files = files(snapshot_dir)
    modified = [
        path
        for path in project_files & snapshot_files
        if not filecmp.cmp(project_dir / path, snapshot_dir / path, shallow=False)
    ]
    return {
        "added": sorted(project_files - snapshot_files),
        "modified": sorted(modified),
        "deleted": sorted(snapshot_files - project_files),
    }


def rollback(project_dir, snapshot_dir):
    project_dir = Path(project_dir)
    snapshot_dir = Path(snapshot_dir)

    if not snapshot_dir.exists():
        print(f"Snapshot not found: {snapshot_dir}")
        return False

    changes = find_changes(project_dir, snapshot_dir)

    for path in changes["added"]:
        full = project_dir / path
        if full.is_file():
            full.unlink()
            print(f"Removed {path}")

    for path in changes["modified"] + changes["deleted"]:
        src = snapshot_dir / path
        dst = project_dir / path
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            print(f"Restored {path}")

    return True


def rollback_last(base_dir=None):
    if base_dir is None:
        base_dir = Path.home() / ".qwen-guard"
    base_dir = Path(base_dir)

    last_file = base_dir / "last_task.json"
    if not last_file.is_file():
        print("Nothing to roll back")
        return False

    try:
        pairs = json.loads(last_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        print("Nothing to roll back")
        return False

    changes_by_pair = []
    has_changes = False
    for pair in pairs:
        project_dir, snapshot_dir = pair[0], pair[1]
        changes = find_changes(project_dir, snapshot_dir)
        print(project_dir)
        for path in changes["added"]:
            print(f"Removed {path}")
        for path in changes["modified"] + changes["deleted"]:
            print(f"Restored {path}")
        if changes["added"] or changes["modified"] or changes["deleted"]:
            has_changes = True
        changes_by_pair.append((pair, changes))

    if not has_changes:
        print("No changes")
        return False

    answer = input("Roll back these changes? [y/N] ")
    if answer not in ("y", "Y"):
        print("Cancelled")
        return False

    all_ok = True
    for pair, _ in changes_by_pair:
        if not rollback(pair[0], pair[1]):
            all_ok = False
    return all_ok


def check_files(project_dir, changes):
    project_dir = Path(project_dir)
    problems = []
    seen = set()

    for path in changes["added"] + changes["modified"]:
        if path in seen:
            continue
        seen.add(path)
        full = project_dir / path
        try:
            content = full.read_bytes()
        except OSError:
            continue
        if not content.strip() and full.name != "__init__.py":
            problems.append(f"Empty file: {path}")

    for path in changes["added"]:
        full = Path(path)
        name = full.name.lower()
        stem = name[: -len(full.suffix)] if full.suffix else name
        if (
            name.endswith((".bak", ".orig", ".tmp", "~"))
            or stem.endswith(("_old", "_new", "_copy", "_backup", "_v2"))
        ):
            problems.append(f"Unexpected file: {path}")

    return problems


def check_protected(project_dir, changes):
    import fnmatch

    project_dir = Path(project_dir)
    problems = []
    patterns = [".env", ".env.*", ".clinerules/*", "guard_protect.txt"]

    protect_file = project_dir / "guard_protect.txt"
    if protect_file.is_file():
        for line in protect_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                patterns.append(line)

    def is_protected(path):
        name = Path(path).name
        return any(
            fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(name, pattern)
            for pattern in patterns
        )

    for key, verb in (("added", "added"), ("modified", "modified"), ("deleted", "deleted")):
        for path in changes[key]:
            if is_protected(path):
                problems.append(f"Protected file {verb}: {path}")

    return problems


def check_build(workspace, changes):
    workspace = Path(workspace)
    problems = []
    seen = set()

    for path in changes["added"] + changes["modified"]:
        if path in seen or not path.endswith(".py"):
            continue
        seen.add(path)
        full = workspace / path
        if not full.is_file():
            continue
        try:
            source = full.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError, ValueError):
            problems.append(f"Cannot read as Python: {path}")
            continue
        try:
            compile(source, path, "exec", dont_inherit=True)
        except SyntaxError as exc:
            problems.append(f"Syntax error: {path} line {exc.lineno}: {exc.msg}")

    return problems


def check_build_command(workspace, changes, timeout=120):
    workspace = Path(workspace)
    build_file = workspace / "guard_build.txt"

    if "guard_build.txt" in changes["added"] + changes["modified"] + changes["deleted"]:
        return ["guard_build.txt was changed, build command not run"]
    if not build_file.is_file():
        return []

    commands = []
    for line in build_file.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            commands.append(line)

    problems = []
    for command in commands:
        with tempfile.TemporaryFile(mode="w+b") as out:
            try:
                proc = subprocess.Popen(
                    command,
                    shell=True,
                    cwd=workspace,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                )
            except OSError:
                continue
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], check=False, capture_output=True)
                else:
                    proc.kill()
                proc.wait()
                problems.append(f"Build timed out: {command}")
            else:
                if proc.returncode != 0:
                    out.seek(0)
                    tail = out.read().decode("utf-8", "replace").splitlines()[-20:]
                    problems.append(f"Build failed (exit {proc.returncode}): {command}\n" + "\n".join(tail))

    return problems


def check_duplicates(workspace, changes):
    workspace = Path(workspace)
    skipped_dirs = {"__pycache__", "venv", "node_modules"}

    def walk():
        for path in workspace.rglob("*.py"):
            if not path.is_file():
                continue
            if any(part.startswith(".") or part in skipped_dirs for part in path.relative_to(workspace).parts):
                continue
            yield path

    def body_statements(node):
        body = list(node.body)
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
            body = body[1:]
        return body

    functions = {}
    for path in walk():
        try:
            source = path.read_text(encoding="utf-8-sig")
            tree = ast.parse(source)
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                statements = body_statements(node)
                if len(statements) < 3:
                    continue
                rel = path.relative_to(workspace).as_posix()
                signature = "\x00".join(ast.dump(statement) for statement in statements)
                functions.setdefault(signature, []).append(f"{rel}:{node.name}")

    touched = {Path(path).as_posix() for path in changes["added"] + changes["modified"]}
    problems = []
    for key, locations in functions.items():
        if len(locations) < 2:
            continue
        if not any(location.rsplit(":", 1)[0] in touched for location in locations):
            continue
        problems.append("Duplicate function body: " + ", ".join(sorted(locations)))
    return sorted(problems)


def check_invented_calls(workspace, changes):
    import builtins

    workspace = Path(workspace)
    problems = []
    seen = set()

    for path in changes["added"] + changes["modified"]:
        if path in seen or not path.endswith(".py"):
            continue
        seen.add(path)
        full = workspace / path
        if not full.is_file():
            continue
        try:
            source = full.read_text(encoding="utf-8-sig")
            tree = ast.parse(source)
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
            continue

        has_star_import = False
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
                has_star_import = True
                break
        if has_star_import:
            continue

        names = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for arg in node.args.args:
                        names.add(arg.arg)
                    for arg in node.args.posonlyargs:
                        names.add(arg.arg)
                    for arg in node.args.kwonlyargs:
                        names.add(arg.arg)
                    if node.args.vararg:
                        names.add(node.args.vararg.arg)
                    if node.args.kwarg:
                        names.add(node.args.kwarg.arg)
                    if node.args.defaults:
                        pass
            elif isinstance(node, ast.Lambda):
                args = node.args
                for arg in args.args:
                    names.add(arg.arg)
                for arg in args.posonlyargs:
                    names.add(arg.arg)
                for arg in args.kwonlyargs:
                    names.add(arg.arg)
                if args.vararg:
                    names.add(args.vararg.arg)
                if args.kwarg:
                    names.add(args.kwarg.arg)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                names.add(node.id)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    names.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name != "*":
                        names.add(alias.asname or alias.name)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                names.add(node.name)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                for name in node.names:
                    names.add(name)
            elif isinstance(node, ast.Match):
                def collect_pattern_names(pattern):
                    if isinstance(pattern, (ast.MatchValue, ast.MatchSingleton)):
                        return
                    if isinstance(pattern, ast.MatchAs):
                        if pattern.name:
                            names.add(pattern.name)
                        if pattern.pattern:
                            collect_pattern_names(pattern.pattern)
                    elif isinstance(pattern, ast.MatchOr):
                        for sub in pattern.patterns:
                            collect_pattern_names(sub)
                    elif isinstance(pattern, ast.MatchSequence):
                        for sub in pattern.patterns:
                            collect_pattern_names(sub)
                    elif isinstance(pattern, ast.MatchStar):
                        if pattern.name:
                            names.add(pattern.name)
                    elif isinstance(pattern, ast.MatchMapping):
                        for sub in pattern.patterns:
                            collect_pattern_names(sub)
                        if pattern.rest:
                            names.add(pattern.rest)
                    elif isinstance(pattern, ast.MatchClass):
                        for sub in pattern.patterns:
                            collect_pattern_names(sub)
                        for sub in pattern.kwd_patterns:
                            collect_pattern_names(sub)
                        for kw in pattern.kwd_attrs:
                            names.add(kw)

                for case in node.cases:
                    collect_pattern_names(case.pattern)
                    for statement in case.body:
                        for sub in ast.walk(statement):
                            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                                names.add(sub.id)

        reported = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Name):
                continue
            name = func.id
            if name in reported:
                continue
            if name in names or name in dir(builtins):
                continue
            reported.add(name)
            problems.append(f"Unknown function: {path} line {node.lineno}: {name}()")

    return problems


def run_checks(project_dir, snapshot_dir):
    import sys

    changes = find_changes(project_dir, snapshot_dir)

    if not changes["added"] and not changes["modified"] and not changes["deleted"]:
        return []

    checks = [
        check_files,
        check_protected,
        check_duplicates,
        check_build,
        check_build_command,
        check_invented_calls,
    ]

    problems = []
    for check in checks:
        try:
            problems.extend(check(project_dir, changes))
        except Exception as exc:
            print(f"{check.__name__} failed: {exc}", file=sys.stderr)

    return problems


def check_loop(data, base_dir):
    base_dir = Path(base_dir)
    calls_file = base_dir / (data["taskId"] + ".calls")
    calls = []
    if calls_file.is_file():
        try:
            calls = json.loads(calls_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            calls = []
    calls.append(json.dumps(data["preToolUse"], sort_keys=True))
    calls_file.write_text(json.dumps(calls), encoding="utf-8")

    if len(calls) >= 3 and calls[-1] == calls[-2] == calls[-3]:
        return "Guard stopped the task: same tool call 3 times in a row"
    if len(calls) > 30:
        return "Guard stopped the task: more than 30 tool calls"
    return None


def handle_hook(data, base_dir=None):
    if base_dir is None:
        base_dir = Path.home() / ".qwen-guard"
    base_dir = Path(base_dir)
    base_dir.mkdir(parents=True, exist_ok=True)

    task_id = data["taskId"]
    project_dir = data["workspaceRoots"][0]

    snapshot_dir = base_dir / task_id
    last_file = base_dir / (task_id + ".last")

    if "preToolUse" in data:
        if not snapshot_dir.exists():
            snapshot(project_dir, snapshot_dir)
            pairs = []
            for root in data.get("workspaceRoots", []):
                pairs.append([root, str(base_dir / task_id)])
            (base_dir / "last_task.json").write_text(json.dumps(pairs), encoding="utf-8")
        message = check_loop(data, base_dir)
        if message:
            return {"cancel": True, "errorMessage": message}
        return {"cancel": False}

    if "postToolUse" in data and snapshot_dir.exists():
        problems = run_checks(project_dir, snapshot_dir)
        if not problems:
            if last_file.exists():
                last_file.unlink()
            return {"cancel": False}

        message = "Guard found problems. Please fix them:\n" + "\n".join(problems)
        if last_file.exists() and last_file.read_text(encoding="utf-8") == message:
            return {"cancel": False}

        last_file.write_text(message, encoding="utf-8")
        return {"cancel": False, "contextModification": message}

    return {"cancel": False}


def run_hook():
    response = {"cancel": False}
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        with contextlib.redirect_stdout(sys.stderr):
            response = handle_hook(data)
    except Exception as exc:
        print(f"guard hook failed: {exc}", file=sys.stderr)
        response = {"cancel": False}
    print(json.dumps(response))


def turn_on(hooks_dir=None):
    if hooks_dir is None:
        hooks_dir = Path.home() / ".cline" / "hooks"
    hooks_dir = Path(hooks_dir)

    script = str(Path(__file__).resolve()).replace("'", "''")
    text = (
        "# qwen-guard hook\n"
        "$OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
        "$data = [Console]::In.ReadToEnd()\n"
        "$data | py '" + script + "' hook\n"
    )

    for name in ("PreToolUse.ps1", "PostToolUse.ps1"):
        path = hooks_dir / name
        if path.exists():
            first_line = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()[0]
            if first_line != "# qwen-guard hook":
                print(f"{path} is not guard's")
                return False

    hooks_dir.mkdir(parents=True, exist_ok=True)
    for name in ("PreToolUse.ps1", "PostToolUse.ps1"):
        (hooks_dir / name).write_text(text, encoding="utf-8-sig")

    print(f"Hooks installed in {hooks_dir}")
    return True


def turn_off(hooks_dir=None):
    if hooks_dir is None:
        hooks_dir = Path.home() / ".cline" / "hooks"
    hooks_dir = Path(hooks_dir)

    for name in ("PreToolUse.ps1", "PostToolUse.ps1"):
        path = hooks_dir / name
        if not path.exists():
            continue
        first_line = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()[0]
        if first_line == "# qwen-guard hook":
            path.unlink()
            print(f"Removed {path}")
        else:
            print(f"{path} is not guard's")


if __name__ == "__main__":
    if sys.argv[1:] == ["hook"]:
        run_hook()
    if sys.argv[1:] == ["on"]:
        turn_on()
    if sys.argv[1:] == ["off"]:
        turn_off()
    if sys.argv[1:] == ["rollback"]:
        rollback_last()
