#!/usr/bin/env python3
"""A thin, standard-library-only orchestrator for native Git worktrees."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

MARKER = ".wt-workspace"
NOTES = "notes"
# A version-only marker is still valid; linked workspaces add one JSON record.
VERSION = "mise-worktree-workspace-v1"


class WorkspaceError(Exception):
    """An actionable workspace or Git error."""


def git(repo, *args, check=True):
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        env.pop(key, None)
    env.update(LC_ALL="C", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(
        ["git", "-C", str(repo), *map(str, args)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env,
    )
    # Decode without newline translation: porcelain -z paths must remain exact.
    result = subprocess.CompletedProcess(
        result.args, result.returncode, os.fsdecode(result.stdout), os.fsdecode(result.stderr)
    )
    if check and result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "Git command failed"
        raise WorkspaceError(f"{repo}: {detail}")
    return result


def exists(path):
    return path.is_symlink() or path.exists()


def read_marker(path):
    """Return the recorded notes target (or None); reject unmanaged workspaces."""
    marker = path / MARKER
    if not path.is_symlink() and path.is_dir() and not marker.is_symlink() and marker.is_file():
        try:
            version, _, extra = marker.read_text(encoding="utf-8").rstrip("\n").partition("\n")
            if version == VERSION:
                if not extra:
                    return None
                data = json.loads(extra)
                if isinstance(data, dict) and data.keys() == {NOTES}:
                    target = data[NOTES]
                    if isinstance(target, str) and "\0" not in target and Path(target).is_absolute():
                        return target
        except (OSError, ValueError):
            pass
    raise WorkspaceError(f"Not a managed task workspace: {path} (will not overwrite or remove it).")


def managed(path):
    try:
        read_marker(path)
        return True
    except WorkspaceError:
        return False


def entries(workspace):
    return sorted((p for p in workspace.iterdir() if p.name != MARKER), key=lambda p: p.name)


def worktrees(repo):
    records = []
    record = {}
    for field in git(repo, "worktree", "list", "--porcelain", "-z").stdout.split("\0"):
        if field:
            key, _, value = field.partition(" ")
            record[key] = value
        elif record:
            records.append(record)
            record = {}
    return records


def registered(repo, path):
    return any(record.get("worktree") == str(path) for record in worktrees(repo))


def member(path):
    """Accept registered worktrees with .git files, not symlinks or ordinary clones."""
    dotgit = path / ".git"
    if path.is_symlink() or not path.is_dir() or dotgit.is_symlink() or not dotgit.is_file():
        return False
    try:
        top = git(path, "rev-parse", "--show-toplevel").stdout.rstrip("\n")
        return str(path.resolve()) == top and registered(path, path.resolve())
    except WorkspaceError:
        return False


def has_commit(repo, ref):
    return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False).returncode == 0


def default_base(repo):
    """Prefer remote defaults without fetching or changing existing refs."""
    remotes = git(repo, "remote").stdout.splitlines()
    if "origin" in remotes:
        remotes.remove("origin")
        remotes.insert(0, "origin")
    for remote in remotes:
        recorded = git(repo, "symbolic-ref", "-q", f"refs/remotes/{remote}/HEAD", check=False)
        if recorded.returncode == 0:
            ref = recorded.stdout.rstrip("\n")
            if has_commit(repo, ref):
                return ref
            raise WorkspaceError(f"Default ref {ref} has no local commit; fetch it first.")
        query = git(repo, "ls-remote", "--symref", remote, "HEAD", check=False)
        if query.returncode:
            continue  # Offline/unavailable remotes fall back to local main/master.
        for line in query.stdout.splitlines():
            if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
                head = line[len("ref: refs/heads/"):-len("\tHEAD")]
                for ref in (f"refs/remotes/{remote}/{head}", f"refs/heads/{head}"):
                    if has_commit(repo, ref):
                        return ref
                raise WorkspaceError(f"Remote default {head} is not available locally; fetch it first.")
    for ref in ("refs/heads/main", "refs/heads/master"):
        if has_commit(repo, ref):
            return ref
    raise WorkspaceError("Cannot determine default branch; configure a remote HEAD or create main/master.")


def discover(repo_root):
    if not repo_root.is_dir():
        raise WorkspaceError(f"Repository root does not exist: {repo_root}")
    available = []
    for path in sorted(repo_root.iterdir(), key=lambda p: p.name):
        if path.name == MARKER or any(c in path.name for c in "\n\r\t"):
            continue
        if path.is_dir() and ((path / ".git").is_dir() or (path / ".git").is_file()):
            result = git(path, "rev-parse", "--is-inside-work-tree", check=False)
            if result.returncode == 0 and result.stdout.strip() == "true":
                available.append(path.name)
    if not available:
        raise WorkspaceError(f"No Git repositories found in {repo_root}")
    return available


def select_repos(available, requested):
    if not requested:
        print("Select repositories:\n")
        for index, name in enumerate(available, 1):
            print(f"{index}) {name}")
        try:
            tokens = input("\nEnter numbers (space-separated): ").split()
        except EOFError:
            raise WorkspaceError("No selection received; supply repository names for automation.") from None
        if not tokens:
            raise WorkspaceError("Select at least one repository.")
        requested = []
        for token in tokens:
            if not re.fullmatch(r"[0-9]{1,6}", token) or not 1 <= int(token) <= len(available):
                raise WorkspaceError(f"Invalid selection: {token}")
            requested.append(available[int(token) - 1])
    for name in requested:
        if name not in available:
            raise WorkspaceError(f"Unknown repository: {name}")
    return list(dict.fromkeys(requested))


def validate_roots(repo_root, tasks_root):
    if repo_root == tasks_root:
        raise WorkspaceError("Repository and tasks roots must differ.")
    parent = tasks_root
    while not parent.is_dir():
        if exists(parent):
            raise WorkspaceError(f"Tasks root has a non-directory ancestor: {parent}")
        parent = parent.parent
    if git(parent, "rev-parse", "--git-dir", check=False).returncode == 0:
        raise WorkspaceError("Tasks root must be outside existing Git repositories.")


def ensure_workspace(workspace):
    if not exists(workspace):
        workspace.parent.mkdir(parents=True, exist_ok=True)
        workspace.mkdir()
        with (workspace / MARKER).open("x", encoding="utf-8") as stream:
            stream.write(VERSION + "\n")


def matches_notes_link(link, target):
    # Compare the link itself, even if its target has moved. Never traverse it.
    return link.is_symlink() and os.readlink(link) == target


def prepare_notes(workspace, selected, requested, recorded):
    """Preflight before any fetch or workspace mutation; return a target only if a link is needed."""
    if (requested or recorded is not None) and any(name.casefold() == NOTES for name in selected):
        raise WorkspaceError("Cannot use notes as both a repository worktree and a context link.")
    if not requested:
        return None
    value = os.environ.get("WT_NOTES_REPO")
    if not value or not Path(value).is_absolute():
        raise WorkspaceError("--with-notes requires WT_NOTES_REPO to be an absolute path to a local Git checkout.")
    target = Path(value).resolve()
    top = git(target, "rev-parse", "--show-toplevel", check=False)
    if top.returncode or top.stdout.removesuffix("\n") != str(target):
        raise WorkspaceError(f"WT_NOTES_REPO is not the root of a local Git checkout: {target}")
    if target == workspace or workspace in target.parents:
        raise WorkspaceError("WT_NOTES_REPO must be outside this task workspace.")
    link = workspace / NOTES
    if recorded is not None and recorded != str(target):
        raise WorkspaceError(f"{workspace} already records notes at {recorded}; will not retarget it.")
    if exists(link):
        if recorded is not None and matches_notes_link(link, recorded):
            print(f"= {link} -> {recorded} (context already included)")
            return None
        raise WorkspaceError(f"Notes destination already exists: {link} (will not overwrite it).")
    return str(target)


def link_notes(workspace, target):
    link = workspace / NOTES
    # Install the extended marker atomically, only after exclusive symlink creation succeeds.
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=workspace, delete=False)
    try:
        with tmp:
            tmp.write(f"{VERSION}\n{json.dumps({NOTES: target})}\n")
        link.symlink_to(target, target_is_directory=True)
        try:
            os.replace(tmp.name, workspace / MARKER)
        except OSError:
            if matches_notes_link(link, target):
                link.unlink()
            raise
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    print(f"Linked context: {link} -> {target}")


def checkout(workspace, repo_root, name, branch, remote):
    """Fetch one remote branch without updating existing local branches or worktrees."""
    repo, path = repo_root / name, workspace / name
    if exists(path):
        if member(path) and registered(repo, path) and git(path, "branch", "--show-current").stdout.strip() == branch:
            print(f"= {name} (already included; not fetched or switched)")
            return
        raise WorkspaceError(f"Destination already exists: {path} (will not overwrite it).")
    local_ref = f"refs/heads/{branch}"
    location = next((r["worktree"] for r in worktrees(repo) if r.get("branch") == local_ref), None)
    if location:
        raise WorkspaceError(f"Branch {branch} is checked out at {location}")
    if git(repo, "show-ref", "--verify", "--quiet", local_ref, check=False).returncode == 0:
        raise WorkspaceError(f"Local branch {branch} already exists (will not reset it).")
    if remote not in git(repo, "remote").stdout.splitlines():
        raise WorkspaceError(f"Unknown remote: {remote} (supply a configured remote name).")
    source = f"refs/heads/{branch}"

    # Empty refmap prevents configured fetch mappings from updating other refs.
    # Fetch only this branch, not tags or submodules; never fall back to a stale ref.
    git(repo, "fetch", "--no-tags", "--no-recurse-submodules", "--refmap=", "--", remote, source)
    commit = git(repo, "rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout.strip()
    ensure_workspace(workspace)
    # -b (not -B) also protects a branch created after the preflight check.
    # No upstream is set: review branches must not accidentally push to the PR branch.
    git(repo, "worktree", "add", "--no-track", "-b", branch, "--", path, commit)
    print(f"OK {name} ({branch} from {remote}/{branch} at {commit[:12]})")


def checkout_members(workspace, repo_root, selected, branch, remote):
    # Different branch names may flatten to the same folder (feature/fix vs feature-fix).
    # Do not mix them across repositories in an existing workspace.
    if exists(workspace):
        for path in entries(workspace):
            if member(path) and git(path, "branch", "--show-current").stdout.strip() != branch:
                raise WorkspaceError(f"Workspace {workspace} contains a different branch at {path}; will not reuse it.")
    failures = 0
    for name in selected:
        try:
            checkout(workspace, repo_root, name, branch, remote)
        except (WorkspaceError, OSError) as error:
            print(f"FAIL {name}: {error}", file=sys.stderr)
            failures += 1
    print(f"\nWorkspace: {workspace}" if exists(workspace) else f"\nWorkspace not created: {workspace}")
    if failures:
        print(f"{failures} repositories failed; successful worktrees and branches were kept. "
              "Retry wt:checkout for the failed repositories with the same branch, remote and folder.", file=sys.stderr)
    return failures


def create_members(workspace, repo_root, selected, branch):
    failures = 0
    for name in selected:
        repo, path = repo_root / name, workspace / name
        try:
            if exists(path):
                if member(path) and registered(repo, path):
                    print(f"= {name} (already included)")
                    continue
                raise WorkspaceError("Destination exists and is not this repository's worktree.")
            location = next((r["worktree"] for r in worktrees(repo)
                             if r.get("branch") == f"refs/heads/{branch}"), None)
            if location:
                raise WorkspaceError(f"Branch {branch} is checked out at {location}")
            if git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0:
                git(repo, "worktree", "add", "--", path, branch)
                print(f"OK {name} (reused {branch})")
            else:
                base = default_base(repo)
                git(repo, "worktree", "add", "-b", branch, "--", path, base)
                print(f"OK {name} (from {base})")
        except (WorkspaceError, OSError) as error:
            print(f"FAIL {name}: {error}", file=sys.stderr)
            failures += 1
    print(f"\nWorkspace: {workspace}\nIncluded repositories:")
    for path in entries(workspace):
        if member(path):
            print(f"  {path.name}")
    if failures:
        print(f"{failures} repositories failed; successful worktrees and branches were kept. "
              "Inspect failed destinations before retrying with wt:add.", file=sys.stderr)
    return failures


def list_workspaces(tasks_root):
    count = 0
    if tasks_root.is_dir():
        for workspace in sorted(tasks_root.iterdir(), key=lambda p: p.name):
            try:
                target = read_marker(workspace)
            except WorkspaceError:
                continue
            print(workspace.name)
            for path in entries(workspace):
                if target is not None and path.name == NOTES:
                    suffix = f" [context -> {target}]" if matches_notes_link(path, target) else " [unexpected notes entry]"
                else:
                    suffix = "" if member(path) else " [unrecognized entry]"
                print(f"  {path.name}{suffix}")
            count += 1
    if not count:
        print(f"No task workspaces in {tasks_root}")
    return 0


def status(workspace):
    target = read_marker(workspace)
    result = 0
    paths = entries(workspace)
    if target is not None and workspace / NOTES not in paths:
        print(f"Missing notes link: {workspace / NOTES} -> {target}", file=sys.stderr)
        result = 1
    for path in paths:
        print(f"\n== {path.name} ==")
        try:
            if target is not None and path.name == NOTES:
                if not matches_notes_link(path, target):
                    raise WorkspaceError(f"Expected a notes symlink to {target}.")
                print(f"context -> {target}")
                continue
            if not member(path):
                raise WorkspaceError("Not a registered worktree.")
            print(git(path, "status", "--short", "--branch", "--untracked-files=all",
                      "--ignore-submodules=none").stdout, end="")
        except WorkspaceError as error:
            print(f"{path.name}: {error}", file=sys.stderr)
            result = 1
    return result


def remove(workspace):
    target = read_marker(workspace)
    paths = entries(workspace)
    unsafe = False
    link = workspace / NOTES
    unlink_notes = target is not None and exists(link)
    if unlink_notes:
        if link not in paths or not matches_notes_link(link, target):
            raise WorkspaceError(f"UNSAFE {link}: expected a notes symlink to {target}. Nothing removed.")
        paths.remove(link)  # Never pass the context entry to Git.
    # Preflight ALL worktrees before removing ANY. Protect ignored .env/build files too.
    for path in paths:
        try:
            if not member(path):
                raise WorkspaceError("Not a registered worktree.")
            changes = git(path, "status", "--porcelain", "--untracked-files=all", "--ignored",
                          "--ignore-submodules=none").stdout
            if changes:
                print(f"UNSAFE {path.name}: outstanding changes (including untracked/ignored files):\n"
                      f"{changes}", file=sys.stderr, end="")
                unsafe = True
            lock = Path(git(path, "rev-parse", "--git-path", "locked").stdout.rstrip("\n"))
            if exists(lock if lock.is_absolute() else path / lock):
                raise WorkspaceError("Worktree is locked.")
        except (WorkspaceError, OSError) as error:
            print(f"UNSAFE {path.name}: {error}", file=sys.stderr)
            unsafe = True
    if unsafe:
        raise WorkspaceError("Nothing removed. Resolve the reported issues first.")
    failures = False
    for path in paths:
        try:
            git(path, "worktree", "remove", "--", path)
            print(f"Removed {path.name}")
        except (WorkspaceError, OSError) as error:
            print(f"FAIL {path.name}: {error}; workspace metadata kept.", file=sys.stderr)
            failures = True
    if failures:
        return 1
    if unlink_notes:
        if not matches_notes_link(link, target):
            raise WorkspaceError(f"Notes link changed; keeping workspace metadata: {link}")
        link.unlink()
    if entries(workspace):
        raise WorkspaceError("Workspace has unexpected files; keeping directory and metadata.")
    marker = workspace / MARKER
    marker.unlink()
    try:
        workspace.rmdir()  # Never recursively delete a workspace.
    except OSError:
        # Restore only our metadata, without overwriting any newly-created file.
        if not exists(marker):
            with marker.open("x", encoding="utf-8") as stream:
                stream.write(VERSION + "\n")
        raise WorkspaceError("Directory not empty; kept workspace metadata.") from None
    print(f"Removed workspace: {workspace} (branches preserved)")
    return 0


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    notes_flag = dict(action="store_true", help="link WT_NOTES_REPO at <workspace>/notes (default: off)")
    for name in ("create", "add", "status", "remove"):
        command = commands.add_parser(name)
        command.add_argument("task")
        if name == "create":
            command.add_argument("--with-notes", **notes_flag)
        if name in ("create", "add"):
            command.add_argument("repos", nargs="*", help="repository names; omit for a numbered menu")
    command = commands.add_parser("checkout", help="fetch an existing remote branch into a new task worktree")
    command.add_argument("branch", help="remote branch name (without origin/)")
    command.add_argument("repos", nargs="*", help="repository names; omit for a numbered menu")
    command.add_argument("--remote", default="origin", help="configured remote name (default: origin)")
    command.add_argument("--task", "--folder", metavar="NAME",
                         help="workspace folder only (default: branch name with / replaced by -)")
    command.add_argument("--with-notes", **notes_flag)
    commands.add_parser("list")
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        repo_root = Path(os.environ.get("WT_REPOS_ROOT") or Path.home() / "Development")
        tasks_root = Path(os.environ.get("WT_TASKS_ROOT") or Path.home() / "Development/tasks")
        if not repo_root.is_absolute() or not tasks_root.is_absolute():
            raise WorkspaceError("WT_REPOS_ROOT and WT_TASKS_ROOT must be absolute paths.")
        repo_root, tasks_root = repo_root.resolve(), tasks_root.resolve()
        if args.command == "list":
            return list_workspaces(tasks_root)
        if args.command == "checkout":
            if (args.branch == "HEAD" or args.branch.startswith("-")
                    or git(repo_root, "check-ref-format", f"refs/heads/{args.branch}", check=False).returncode):
                raise WorkspaceError(f"Invalid remote branch: {args.branch} (supply a branch name, not a refspec).")
            if args.task is None:
                args.task = args.branch.replace("/", "-")
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", args.task)
                or git(repo_root if repo_root.is_dir() else Path.cwd(), "check-ref-format",
                       "--branch", args.task, check=False).returncode):
            raise WorkspaceError(f"Unsafe task name: {args.task} (use a single letter/digit/dot/underscore/hyphen name valid as a Git branch).")
        workspace = tasks_root / args.task
        if args.command == "status":
            return status(workspace)
        if args.command == "remove":
            return remove(workspace)
        recorded = read_marker(workspace) if args.command == "add" or exists(workspace) else None
        validate_roots(repo_root, tasks_root)
        selected = select_repos(discover(repo_root), args.repos)
        target = prepare_notes(workspace, selected, getattr(args, "with_notes", False), recorded)
        if args.command == "checkout":
            failures = checkout_members(workspace, repo_root, selected, args.branch, args.remote)
        else:
            ensure_workspace(workspace)
            failures = create_members(workspace, repo_root, selected, args.task)
        if target is not None and failures < len(selected):
            link_notes(workspace, target)
        return int(bool(failures))
    except (WorkspaceError, OSError, RuntimeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted; existing worktrees and branches were kept.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
