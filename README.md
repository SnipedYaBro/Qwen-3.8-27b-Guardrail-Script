# Qwen Guardrail

Qwen Guardrail checks a small local coding model's work in Cline after it uses tools, and sends the model a message only when something is wrong.

## Requirements

- Windows
- Cline
- Python (run with `py`)
- PowerShell execution policy `RemoteSigned` for CurrentUser:

  ```powershell
  Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
  ```

I tested it with LM Studio running Qwen3.8-27B.

## Usage

```
py guard.py on        # install PreToolUse/PostToolUse hooks in ~/.cline/hooks
py guard.py off       # remove the hooks
py guard.py rollback  # undo the changes of the last task
```

## Checks

After each tool use, the script diffs the project against a snapshot taken before the first tool use and reports:

- **Empty files** — added or modified files with no content (`__init__.py` is allowed).
- **Unexpected files** — added files with names ending in `.bak`, `.orig`, `.tmp`, `~`, `_old`, `_new`, `_copy`, `_backup`, `_v2`.
- **Protected files** — added, modified or deleted files matching built-in patterns (`.env`, `.env.*`, `.clinerules/*`, `guard_protect.txt`) plus your own patterns.
- **Failed build** — every added/modified `.py` file must compile; additionally, build commands from `guard_build.txt` are run (120 s timeout each).
- **Invented function names** — calls to names that are neither builtins nor defined/assigned/imported in the same file (files using `from ... import *` are skipped).
- **Duplicate code** — function bodies (3+ statements) that appear in two or more `.py` files, reported when a touched file is involved.

If any check finds problems, the same message is sent back to the model (not repeated while unchanged).

## Config files

Both files live in the project root. Lines are stripped; blank lines and lines starting with `#` are ignored.

- **`guard_protect.txt`** — one glob pattern per line, matched against the full relative path or the file name:

  ```
  # example
  src/core/*.py
  config/settings.json
  ```

- **`guard_build.txt`** — one shell command per line, each run from the project root:

  ```
  # example
  py -m compileall -q src
  ```

## Rollback

`py guard.py rollback` reads `last_task.json` from `~/.qwen-guard`, lists the added, modified and deleted files per project, and only after you answer `y` to the prompt restores the snapshot (removing added files, restoring modified and deleted ones). `.git`, `node_modules`, `__pycache__` and `.venv` are never touched.

## Loop stop

The guard cancels a task when the same tool call (same tool and same parameters) happens 3 times in a row, or when it goes over 30 tool calls in total. Cline may stop the task without showing the guard's message.

Each task's tool calls are logged in a `.calls` file in the `.qwen-guard` folder in your user folder. Several files read in one tool call count as one call.

## Limitations

- Only `.py` files are checked for syntax errors, invented calls, and duplicate bodies.
- Invented-call detection looks at a single file; it does not check that an imported name really exists in the other module.
- `from ... import *` files are skipped entirely by the invented-call check.
- The snapshot is taken once, before the first tool use of a task, so later legitimate edits are judged against the original state.
- `guard_build.txt` is skipped for the rest of a task if the file itself is added, modified, or deleted.
- Rollback only covers the single most recent task (one `last_task.json`).
- Checks are best-effort: a check that crashes is reported to stderr and skipped.
