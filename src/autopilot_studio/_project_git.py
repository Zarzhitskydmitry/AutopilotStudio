"""Explicit, local-first Git operations for a standalone project."""

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict
from urllib.parse import urlsplit

from ._project_archive import MAX_FILE, _validate_names, check_content, portable_name
from ._project_files import MANIFEST, _unique, contained, invalid, is_link
from .projects import LaunchProfile, Project, ProjectManifest


class SyncPreview(TypedDict):
    action: str
    target: str
    branch: str
    head: str
    remote_head: str
    status: str
    commits: list[dict[str, str]]
    approval: str


_LOCAL_CONFIG = {
    "core.repositoryformatversion",
    "core.filemode",
    "core.bare",
    "core.logallrefupdates",
    "core.symlinks",
    "core.ignorecase",
    "core.autocrlf",
    "core.precomposeunicode",
}


class ProjectGit:
    def __init__(self, project: Project) -> None:
        self.project = project
        self.root = project.root
        git = shutil.which("git")
        if git is None:
            raise invalid("Git executable is unavailable")
        self.git = Path(git).resolve(strict=True)
        if self.git.is_relative_to(self.root):
            raise invalid("Use an installed Git executable outside the project")
        self.env = LaunchProfile().process_environment()
        self.env |= {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_LITERAL_PATHSPECS": "1",
            "GCM_INTERACTIVE": "never",
        }

    def _git(self, *args: str, expected: tuple[int, ...] = (0,)) -> bytes:
        try:
            result = subprocess.run(
                [
                    str(self.git),
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    "core.protectNTFS=true",
                    "-c",
                    "core.protectHFS=true",
                    "-c",
                    "fetch.fsckObjects=true",
                    "-c",
                    "protocol.allow=never",
                    "-c",
                    "protocol.file.allow=always",
                    "-c",
                    "protocol.https.allow=always",
                    "-c",
                    "http.followRedirects=false",
                    "-c",
                    "credential.helper=manager",
                    "-c",
                    "credential.useHttpPath=true",
                    "-c",
                    "core.quotepath=false",
                    "-c",
                    "submodule.recurse=false",
                    *args,
                ],
                cwd=self.root,
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=60,
                check=False,
            )
        except OSError, subprocess.SubprocessError:
            raise invalid("Git could not complete the project operation") from None
        if result.returncode not in expected:
            raise invalid("Git rejected the project operation")
        return result.stdout

    def _ready(self) -> None:
        git = contained(self.root, ".git", user=False)
        config = contained(self.root, ".git/config", user=False)
        if not git.is_dir() or not config.is_file():
            raise invalid("The project requires a standalone Git repository")
        for name in ("HEAD", "index", "objects", "refs", "packed-refs", "objects/info/alternates"):
            path = contained(self.root, f".git/{name}", user=False)
            if name.endswith("/alternates") and path.exists():
                raise invalid("Git object storage must belong to the project")
        records = self._git("config", "--file", str(config), "--no-includes", "--null", "--list")
        for line in records.decode("utf-8").split("\0"):
            key, _, value = line.partition("\n")
            if (
                key
                and key not in _LOCAL_CONFIG
                and not key.startswith(("user.", "remote.", "branch."))
            ) or (key == "core.bare" and value.lower() != "false"):
                raise invalid("Unsupported configuration in the project Git repository")

    def init(self) -> None:
        if contained(self.root, ".git", user=False).exists():
            raise invalid("The project already has Git metadata")
        self._git("init", "--initial-branch=main", "--template=", str(self.root))
        self._ready()

    def status(self) -> str:
        self._ready()
        status = self._git("status", "--porcelain=v1", "--untracked-files=all")
        check_content(status, self.project.manifest)
        return status.decode("utf-8")

    def diff(self) -> str:
        self._ready()
        args = ("diff", "--no-ext-diff", "--no-textconv", "--no-color")
        data = self._git(*args, "--cached", "--") + self._git(*args, "--")
        check_content(data, self.project.manifest)
        return data.decode("utf-8", "replace")

    def history(self) -> list[str]:
        self._ready()
        if not self._head():
            return []
        data = self._git("log", "-n", "100", "--format=%H %s")
        check_content(data, self.project.manifest)
        return data.decode("utf-8", "replace").splitlines()

    def _head(self) -> str:
        return self._git("rev-parse", "--verify", "-q", "HEAD", expected=(0, 1)).decode().strip()

    def commit(self, message: str, files: tuple[str, ...], author: str, email: str) -> str:
        self._ready()
        if not message.strip() or not files or not author.strip() or not email.strip():
            raise invalid("Git commit requires a message, author, email and explicit project files")
        check_content(f"{author}\n{email}\n{message}".encode(), self.project.manifest)
        for name in files:
            portable_name(name)
            check_content(name.encode(), self.project.manifest)
            path = contained(self.root, name, user=False)
            if path.exists():
                if not path.is_file() or path.stat().st_size > MAX_FILE:
                    raise invalid("Expected a bounded, regular project file")
                check_content(path.read_bytes(), self.project.manifest)
            else:
                self._git("ls-files", "--error-unmatch", "--", name)
        self._git("add", "--intent-to-add", "--", *files)
        self._git(
            "-c",
            f"user.name={author}",
            "-c",
            f"user.email={email}",
            "commit",
            "--only",
            "--no-gpg-sign",
            "-m",
            message,
            "--",
            *files,
        )
        return self._head()

    def _target(self, target: str) -> str:
        check_content(target.encode(), self.project.manifest)
        if target.startswith("https://"):
            url = urlsplit(target)
            if (
                not url.hostname
                or url.username is not None
                or url.password is not None
                or url.query
                or url.fragment
                or any(char.isspace() or ord(char) < 32 for char in target)
            ):
                raise invalid("Use an HTTPS Git URL without embedded credentials")
            return target
        path = Path(target)
        if (
            not path.is_absolute()
            or is_link(path)
            or not path.is_dir()
            or str(path).startswith("\\\\")
        ):
            raise invalid("Use an absolute local Git repository path or HTTPS URL")
        resolved = path.resolve(strict=True)
        if resolved == self.root or resolved.is_relative_to(self.root):
            raise invalid("Choose a Git target outside this project")
        return str(resolved)

    def _commits(self, revisions: list[str], context: tuple[str, ...]) -> list[dict[str, str]]:
        commits = []
        for revision in revisions:
            data = self._git(*context, "show", "-s", "--format=%s%n%an%n%ae%n%b", revision)
            check_content(data, self.project.manifest)
            changes = self._git(
                *context,
                "diff-tree",
                "--root",
                "-m",
                "--no-commit-id",
                "--name-status",
                "--no-renames",
                "-r",
                revision,
            )
            check_content(changes, self.project.manifest)
            commits.append(
                {
                    "id": revision,
                    "title": data.decode("utf-8", "replace").partition("\n")[0],
                    "files": changes.decode("utf-8", "replace").strip(),
                }
            )
        return commits

    def _verify_trees(self, revisions: list[str], context: tuple[str, ...]) -> None:
        checked: set[str] = set()
        for revision in revisions:
            tree = self._git(*context, "ls-tree", "-r", "-z", revision)
            check_content(tree, self.project.manifest)
            names = []
            for record in tree.decode("utf-8").rstrip("\0").split("\0"):
                if not record:
                    continue
                metadata, name = record.split("\t", 1)
                mode, kind, object_id = metadata.split()
                names.append(name)
                if kind != "blob" or mode not in ("100644", "100755"):
                    raise invalid("Git sync requires regular project files")
                if object_id in checked:
                    continue
                if int(self._git(*context, "cat-file", "-s", object_id)) > MAX_FILE:
                    raise invalid("Git file exceeds the project transfer size limit")
                check_content(
                    self._git(*context, "cat-file", "blob", object_id), self.project.manifest
                )
                checked.add(object_id)
            _validate_names(names, [])

    def preview(self, action: str, target: str, branch: str) -> SyncPreview:
        with TemporaryDirectory() as quarantine:
            return self._preview(action, target, branch, quarantine)

    def _preview(self, action: str, target: str, branch: str, quarantine: str) -> SyncPreview:
        self._ready()
        if action not in ("push", "pull") or not branch or branch.startswith("-"):
            raise invalid("Choose a Git sync action and branch")
        ref = f"refs/heads/{branch}"
        self._git("check-ref-format", ref)
        target = self._target(target)
        head = self._head()
        reported = self._git("ls-remote", "--refs", "--", target, ref).decode().split()
        remote = reported[0] if reported else ""
        if remote and not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", remote):
            raise invalid("Invalid Git target revision")
        status = self.status()
        start, end = (remote, head) if action == "push" else (head, remote)
        if not end or (action == "pull" and (not head or status)):
            raise invalid("Git sync requires a revision and a clean, initialized project for pull")
        context: tuple[str, ...] = ()
        if action == "pull" and remote != head:
            context = ("--git-dir", quarantine)
            self._git(*context, "init", "--bare", "--template=")
            self._git(*context, "fetch", "--no-tags", "--", target, f"{ref}:refs/heads/incoming")
            fetched = self._git(*context, "rev-parse", "refs/heads/incoming").decode().strip()
            if fetched != remote:
                raise invalid("The Git target changed during preview")
        if start:
            self._git(*context, "merge-base", "--is-ancestor", start, end)
        revisions = (
            self._git(*context, "rev-list", end, *([f"^{start}"] if start else []))
            .decode()
            .splitlines()
        )
        self._verify_trees(revisions, context)
        if context:
            data = self._git(*context, "show", f"{remote}:{MANIFEST}")
            try:
                manifest = ProjectManifest.parse(json.loads(data, object_pairs_hook=_unique))
            except ValueError, RecursionError:
                raise invalid("Invalid Git project manifest") from None
            if manifest.project_id != self.project.manifest.project_id:
                raise invalid("Git pull would change the project ID")
        result: SyncPreview = {
            "action": action,
            "target": target,
            "branch": branch,
            "head": head,
            "remote_head": remote,
            "status": status,
            "commits": self._commits(revisions, context),
            "approval": "",
        }
        result["approval"] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
        return result

    def sync(self, action: str, target: str, branch: str, approval: str) -> None:
        if re.fullmatch(r"[a-f0-9]{64}", approval) is None:
            raise invalid("Review and confirm this exact Git sync preview")
        with TemporaryDirectory() as quarantine:
            preview = self._preview(action, target, branch, quarantine)
            if approval != preview["approval"]:
                raise invalid("Review and confirm this exact Git sync preview")
            if not preview["commits"]:
                return
            if action == "push":
                self._git(
                    "push",
                    "--no-follow-tags",
                    "--",
                    preview["target"],
                    f"{preview['head']}:refs/heads/{branch}",
                )
            else:
                if self._head() != preview["head"] or self.status():
                    raise invalid("The project changed after Git preview")
                self._git(
                    "fetch",
                    "--no-tags",
                    "--no-write-fetch-head",
                    "--",
                    quarantine,
                    "refs/heads/incoming",
                )
                self._git(
                    "merge",
                    "--ff-only",
                    "--no-edit",
                    "--no-overwrite-ignore",
                    preview["remote_head"],
                )
