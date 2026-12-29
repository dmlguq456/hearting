"""Keep the approved repository bound across launches and handoffs."""
from __future__ import annotations

import contextlib
import contextvars
import ctypes
import functools
import json
import os
import subprocess
import sys
from pathlib import Path

_CURRENT = contextvars.ContextVar("approved_repository", default=None)
_HANDOFF = "HEARTING_REPOSITORY_HANDOFF"
_DIRECTORY_FLAGS = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
_SOURCE_KEYS = {"parent": "parent", "leaf": "worktree", "git": "git_common_dir", "git_dir": "git_dir"}


class _FileHandle(ctypes.Structure):
    # Linux struct file_handle, with MAX_HANDLE_SZ bytes of trailing storage.
    _fields_ = [("size", ctypes.c_uint), ("kind", ctypes.c_int), ("data", ctypes.c_ubyte * 128)]


def _persistent_identity(fd):
    """Identify a directory without sealing the kernel's current mount numbers."""
    name_to_handle = getattr(ctypes.CDLL(None), "name_to_handle_at", None)
    if name_to_handle is None:
        return None
    handle = _FileHandle(size=128)
    mount_id = ctypes.c_int()
    # Follow the proc alias to the pinned object (AT_SYMLINK_FOLLOW).
    alias = os.fsencode(f"/proc/self/fd/{fd}")
    if name_to_handle(fd, alias, ctypes.byref(handle), ctypes.byref(mount_id), 0x400) or not handle.size:
        return None
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as mounts:
            for entry in mounts:
                if entry.split(" ", 1)[0] != str(mount_id.value):
                    continue
                fs_type, source, _ = entry.split(" - ", 1)[1].split()
                # Linux NFS may expose a zero statfs ID. Its mount source names
                # the server and export in which the opaque handle is meaningful.
                if fs_type in ("nfs", "nfs4"):
                    filesystem = source
                elif fs_type in ("ext2", "ext3", "ext4", "btrfs"):
                    filesystem = getattr(os.fstatvfs(fd), "f_fsid", 0)
                else:
                    # Other filesystems may put the device number in f_fsid.
                    return None
                if filesystem:
                    return {"filesystem": [fs_type, filesystem], "handle_type": handle.kind,
                            "handle": bytes(handle.data[:handle.size]).hex()}
                break
    except OSError:
        pass
    return None


def _nfs_server(source):
    """The server of an NFS mount source `server:/export[/subpath]`."""
    # Split at ":/" so a bracketed IPv6 server keeps its own colons; any other
    # shape stays whole and is compared exactly.
    return source.split(":/", 1)[0]


def _same_persistent_identity(live, recorded):
    """Whether a live directory identity names the recorded object.

    The handle must match exactly. An NFS mount source is compared only up to
    its server: a bind mount (for example a Codex workspace-write sandbox)
    shows the same export with a subpath appended, which is a view of the
    handle's object, not a different one. Other filesystems compare exactly.
    """
    if not isinstance(live, dict) or not isinstance(recorded, dict):
        return False
    if ({k: v for k, v in live.items() if k != "filesystem"}
            != {k: v for k, v in recorded.items() if k != "filesystem"}):
        return False
    live_fs, recorded_fs = live.get("filesystem"), recorded.get("filesystem")
    if (isinstance(live_fs, list) and isinstance(recorded_fs, list)
            and len(live_fs) == len(recorded_fs) == 2 and live_fs[0] == recorded_fs[0]
            and live_fs[0] in ("nfs", "nfs4")
            and isinstance(live_fs[1], str) and isinstance(recorded_fs[1], str)):
        return _nfs_server(live_fs[1]) == _nfs_server(recorded_fs[1])
    return live_fs == recorded_fs


def _device_inode(stamp):
    return stamp.st_dev, stamp.st_ino


def _git_directories(root, fd):
    """Resolve Git's live worktree and common directories."""
    options = {"cwd": root}
    if Path("/proc/self/fd").is_dir():
        options.update(cwd=f"/proc/self/fd/{fd}", pass_fds=(fd,))
    probe = subprocess.run(["git", "rev-parse", "--absolute-git-dir", "--git-common-dir"],
                           text=True, capture_output=True, timeout=10, **options)
    paths = probe.stdout.removesuffix("\n").split("\n")
    if probe.returncode == 0 and len(paths) == 2 and all(paths):
        return tuple((root / path).resolve() for path in paths)
    return None


class RepositoryBindingError(ValueError):
    reason = "repository-preparation-pending"


class RepositoryBinding:
    def __init__(self, record, index=0, *, source=None):
        self.record = record or {}
        self.source = source or {}
        self.setup = ((self.record.get("decision") or {}).get("first_leg_compose") or {}).get("repository_setup")
        self.active = bool(self.setup and (
            self.setup.get("state") == "create-after-approval"
            or (self.record.get("first_leg") or {}).get("repository_created")))
        self.opened = contextlib.ExitStack()
        self.fds = {}
        self.physical_identities = {}

    def changed(self):
        return RepositoryBindingError(
            "repository-preparation-manual: approved parent, destination or Git directory was replaced; "
            "first-leg handoff stopped")

    def matches_open_directory(self, key, stamp):
        return _device_inode(stamp) == _device_inode(os.fstat(self.fds[key]))

    def _verify_directory(self, key, path, visible, evidence):
        fd = self.fds[key]
        stamp = os.fstat(fd)
        source = self.source.get(_SOURCE_KEYS[key])
        if (not evidence or stamp.st_ino != evidence.get("inode")
                or _device_inode(visible) != _device_inode(stamp)
                or (source and (source.get("path") != str(path) or source.get("inode") != stamp.st_ino))):
            raise self.changed()
        persistent = (source or evidence).get("persistent")
        if persistent is not None:
            if fd not in self.physical_identities:
                self.physical_identities[fd] = _persistent_identity(fd)
            if not _same_persistent_identity(self.physical_identities[fd], persistent):
                raise self.changed()
        elif (stamp.st_dev != evidence.get("device")
              and (type(evidence.get("device")) is not int
                   or not (self.record.get("first_leg") or {}).get("repository_initialized"))):
            # A legacy Git route has only paths and inodes. All three directory
            # checks and the live Git link must agree before it can hand off.
            raise self.changed()

    def open_directory(self, key, path, *, dir_fd=None):
        if key not in self.fds:
            fd = os.open(path, _DIRECTORY_FLAGS, dir_fd=dir_fd)
            self.opened.callback(os.close, fd)
            self.fds[key] = fd
        return self.fds[key]

    def __enter__(self):
        try:
            if self.active:
                self.path = Path(self.setup["cwd"])
                self.parent = self.setup.get("parent") or {}
                self.open_directory("parent", self.path.parent)
                self.bind(self.record)
            self.token = _CURRENT.set(self if self.active else None)
            return self
        except OSError as exc:
            self.opened.close()
            raise self.changed() from exc
        except BaseException:
            self.opened.close()
            raise

    def __exit__(self, *exc):
        _CURRENT.reset(self.token)
        return self.opened.__exit__(*exc)

    def bind(self, record):
        """Retain the created leaf/Git descriptors as preparation adds its evidence."""
        self.record = record
        if not self.active:
            return
        first = record.get("first_leg") or {}
        try:
            self.verify()
            if first.get("repository_created"):
                leaf = self.open_directory("leaf", self.path.name, dir_fd=self.fds["parent"])
                if first.get("repository_initialized"):
                    common_path = self.path / self.setup.get("git_path", ".git")
                    directories = _git_directories(self.path, leaf)
                    if not directories or directories[1] != common_path:
                        raise self.changed()
                    git_dir = self.source.get("git_dir")
                    if git_dir and str(directories[0]) != git_dir.get("path"):
                        raise self.changed()
                    self.open_directory("git", self.setup.get("git_path", ".git"), dir_fd=leaf)
                    if git_dir and directories[0] != common_path:
                        self.open_directory("git_dir", directories[0])
            self.verify()
        except (OSError, subprocess.SubprocessError) as exc:
            raise self.changed() from exc

    def verify(self, cwd=None):
        if not self.active:
            return
        first = self.record.get("first_leg") or {}
        try:
            if str(self.path.parent.resolve()) != self.parent.get("path"):
                raise self.changed()
            self._verify_directory("parent", self.path.parent, self.path.parent.lstat(), self.parent)
            for key, evidence, name, parent in (
                    ("leaf", first.get("repository_created"), self.path.name, "parent"),
                    ("git", first.get("repository_initialized"), self.setup.get("git_path", ".git"), "leaf")):
                if key not in self.fds:
                    continue
                visible = os.stat(name, dir_fd=self.fds[parent], follow_symlinks=False)
                base = self.path.parent if parent == "parent" else self.path
                self._verify_directory(key, base / name, visible, evidence)
            if "git_dir" in self.fds:
                evidence = self.source["git_dir"]
                git_dir = Path(evidence["path"])
                self._verify_directory("git_dir", git_dir, git_dir.lstat(), evidence)
            if "leaf" in self.fds:
                if (self.path.resolve() != self.path
                        or not self.matches_open_directory("leaf", self.path.lstat())):
                    raise self.changed()
                if cwd is not None and (str(Path(cwd).resolve()) != str(self.path)
                                        or not self.matches_open_directory("leaf", Path(cwd).stat())):
                    raise self.changed()
        except OSError as exc:
            raise self.changed() from exc


def capture_source(path):
    """Optional compose provenance; no initialization, new input or launch gate."""
    root = Path(path)
    active = current()
    held = active.fds if active and "leaf" in active.fds and root == active.path else {}
    with contextlib.ExitStack() as opened:
        def directory(key, label):
            if key in held:
                return held[key]
            fd = os.open(label, _DIRECTORY_FLAGS)
            opened.callback(os.close, fd)
            return fd

        def identity(fd, label):
            stamp = os.fstat(fd)
            evidence = {"path": str(label), "device": stamp.st_dev, "inode": stamp.st_ino}
            persistent = _persistent_identity(fd)
            if persistent is not None:
                evidence["persistent"] = persistent
            return evidence

        try:
            parent = directory("parent", root.parent)
            leaf = directory("leaf", root)
            result = {"worktree": identity(leaf, root), "parent": identity(parent, root.parent)}
        except OSError as exc:
            raise RepositoryBindingError("source-directory-changed-during-compose") from exc
        try:
            directories = _git_directories(root, leaf)
            if directories:
                git_dir, common = directories
                git = identity(directory("git", common), common)
                result["git_common_dir"] = git
                result["git_dir"] = git if git_dir == common else identity(directory("git_dir", git_dir), git_dir)
        except (OSError, subprocess.SubprocessError):
            pass  # Git provenance is optional; source-directory identity is known.
        return result


def _selected_repository(route, route_file=None):
    source = route.get("source_repository")
    if not source:
        return RepositoryBinding(None)  # old explicit recovery keeps its prior policy
    root = source["worktree"]
    if root["path"] != route["cwd"]:
        raise RepositoryBindingError("repository-preparation-pending: source identity differs from route cwd")
    git = source.get("git_common_dir")
    setup = {"cwd": root["path"], "parent": source["parent"], "state": "bound-route"}
    if git:
        setup["git_path"] = git["path"]
    # Internal transport representation only: existing-directory provenance
    # never emits repository-created facts in the route or owner task.
    record = {"decision": {"first_leg_compose": {"repository_setup": setup,
              "context": {"artifact_root": route["artifact_root"]}}}, "first_leg": {
              "repository_created": root, "repository_baseline": {"commit": route.get("source_commit")},
              "route": {"route_file": str(route_file or (Path(route["artifact_root"]) /
                        ".runtime/routes" / (route["route_id"] + ".json")))}}}
    if git:
        record["first_leg"]["repository_initialized"] = git
    return RepositoryBinding(record, source=source)


def for_route(route, route_file=None):
    """Reopen the same evidence for an independent/resumed first-leg launch."""
    plan = route.get("route_plan") or {}
    if not isinstance(plan.get("index"), int) or plan["index"] < 0:
        return _selected_repository(route, route_file)
    import route_plan
    try:
        binding = route_plan.read_route_plan(f"{plan['decision']}#{plan['index']}", route["artifact_root"])
    except (OSError, ValueError) as exc:
        raise RepositoryBindingError("route-decision-conflict: first-leg repository decision unavailable") from exc
    if binding["digest"] != plan["digest"]:
        raise RepositoryBindingError("route-decision-conflict: first-leg repository decision changed")
    record = binding["record"]
    first = record.get("first_leg") or {}
    created = first.get("repository_created")
    bound = first.get("route") or first.get("snapshot") or {}
    # The existing explicit --route-plan --cwd recovery may choose another
    # repository. It does not adopt the runtime-created destination's evidence.
    if not created or (route.get("cwd") != created["path"] and bound.get("route_id") != route.get("route_id")):
        return _selected_repository(route, route_file)
    result = RepositoryBinding(record, source=route.get("source_repository"))
    result.authority_file = str(route_file or (Path(route["artifact_root"]) /
                               ".runtime/routes" / (route["route_id"] + ".json")))
    return result


def _handoff(env=None):
    raw = (os.environ if env is None else env).get(_HANDOFF)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("record"), dict):
            raise ValueError("invalid handoff")
        setup = data["record"]["decision"]["first_leg_compose"]["repository_setup"]
        if (not isinstance(setup, dict) or not Path(setup["cwd"]).is_absolute()
                or not isinstance(data["record"]["first_leg"], dict)
                or not isinstance(data["fds"], dict) or not isinstance(data["route_file"], str)):
            raise ValueError("invalid handoff")
        return data
    except (ValueError, TypeError, KeyError) as exc:
        raise RepositoryBindingError("repository-preparation-pending: invalid directory handoff") from exc


def current():
    return _CURRENT.get()


def _descriptor_alias(fd, pid="self"):
    """A path that reaches the open directory itself, whatever its name points at now.

    None on macOS, which has no such path: work there starts from the real path, and the binding
    checks that it still names the open directory (`verify`, `matches_open_directory`).
    """
    return None if sys.platform == "darwin" else f"/proc/{pid}/fd/{fd}"


def execution_path(path):
    """An IO alias to the live directory; canonical labels stay in saved records."""
    binding = current()
    if binding is None or "leaf" not in binding.fds or _descriptor_alias(binding.fds["leaf"]) is None:
        return str(path)
    try:
        relative = Path(os.path.abspath(path)).relative_to(binding.path)
    except ValueError:
        return str(path)
    # Other synchronous helpers can use this alias without inheriting our fd.
    return str(Path(_descriptor_alias(binding.fds["leaf"], os.getpid())) / relative)


def native_worktree(path):
    """Native exec starts in the bound cwd; do not cd back through its label."""
    return "." if execution_path(path) != str(path) else str(path)


def canonical_worktree(path):
    binding = current()
    if binding and "leaf" in binding.fds and (str(path) == str(binding.path) or str(path).startswith("/proc/")):
        if binding.matches_open_directory("leaf", Path(path).stat()):
            return str(binding.path)
        raise binding.changed()
    return str(Path(path).resolve())


def child_argv(argv):
    values = list(argv)
    binding = current()
    if binding and "leaf" in binding.fds and "--worktree" in values:
        index = values.index("--worktree") + 1
        if values[index] == str(binding.path):
            values[index] = _descriptor_alias(binding.fds["leaf"]) or values[index]
    return values


def durable_argv(argv):
    values = list(argv)
    if current() and "--worktree" in values:
        index = values.index("--worktree") + 1
        values[index] = canonical_worktree(values[index])
    return values


def child_options(*, env=None, cwd=None, pass_fds=()):
    """Actual Popen inputs, shared by every execution hop (no user arguments)."""
    binding = current()
    options = {}
    if env is not None:
        options["env"] = dict(env)
    if cwd is not None:
        options["cwd"] = cwd
    if pass_fds:
        options["pass_fds"] = tuple(pass_fds)
    if binding is None or "leaf" not in binding.fds:
        return options
    binding.verify()
    child_env = dict(os.environ if env is None else env)
    route_file = getattr(binding, "authority_file", None)
    if route_file is None:
        context = binding.record["decision"]["first_leg_compose"].get("context") or {}
        published = (binding.record.get("first_leg") or {}).get("route") or {}
        if not context.get("artifact_root") or not published.get("route_file"):
            raise RepositoryBindingError("repository-preparation-pending: route not published")
        route_file = str(Path(context["artifact_root"]) / published["route_file"])
    child_env[_HANDOFF] = json.dumps({"version": 1, "record": {
        "decision": {"first_leg_compose": {"repository_setup": binding.setup}},
        "first_leg": {key: value for key, value in binding.record["first_leg"].items()
                      if key in ("repository_created", "repository_initialized", "repository_baseline")}},
        "fds": {"leaf": binding.fds["leaf"]}, "route_file": route_file}, separators=(",", ":"))
    options["env"] = child_env
    options["pass_fds"] = tuple(dict.fromkeys((*pass_fds, binding.fds["leaf"])))
    options["cwd"] = ((_descriptor_alias(binding.fds["leaf"]) or str(binding.path)) if cwd is None
                      or execution_path(cwd) != str(cwd) else cwd)
    return options


def handoff_environment():
    options = child_options()
    return {_HANDOFF: options["env"][_HANDOFF]} if _HANDOFF in options.get("env", {}) else {}


def child_environment(env):
    return {**env, **handoff_environment()}


def child_process_options(*, cwd=True, pass_fds=()):
    options = child_options(pass_fds=pass_fds)
    options.pop("env", None)
    if not cwd:
        options.pop("cwd", None)
    return options


def native_environment(env):
    result = dict(env)
    result.pop(_HANDOFF, None)
    return result


def native_process_options(path=None):
    """Pin cwd before exec without leaking directory capabilities to the model."""
    binding = current()
    if binding is None:
        return {"cwd": path} if path is not None else {}
    binding.verify()
    return {"cwd": execution_path(binding.path if path is None else path)}


def rpc_worktree(path, server):
    """The real path for a native request, while it still names the bound directory.

    A native runtime checks writes against this path and runs commands in its own
    sandbox, where another process's /proc entry is not visible, so no alias.
    """
    binding = current()
    if binding is None or execution_path(path) == str(path):
        return str(path)
    process = getattr(server, "process", None)
    pid = getattr(process, "pid", None)
    if type(pid) is int:
        if process.poll() is not None:
            raise binding.changed()
        if not binding.matches_open_directory("leaf", Path(f"/proc/{pid}/cwd").stat()):
            raise binding.changed()
    return native_path(path)


def native_path(path):
    """The real path for shells and native payloads; it outlives every launcher."""
    binding = current()
    if binding and execution_path(path) != str(path):
        binding.verify()
        return os.path.abspath(path)
    return str(path)


def runtime_paths(value, server=None):
    if isinstance(value, dict):
        return {runtime_paths(key, server): runtime_paths(item, server) for key, item in value.items()}
    if isinstance(value, list):
        return [runtime_paths(item, server) for item in value]
    if isinstance(value, str) and Path(value).is_absolute() and execution_path(value) != value:
        return rpc_worktree(value, server) if server is not None else native_path(value)
    return value


def runtime_request(params, server):
    result = dict(params)
    # Prompt bytes and logical session identifiers are never filesystem paths.
    for key in ("cwd", "sandboxPolicy", "permissions"):
        if key in result:
            result[key] = runtime_paths(result[key], server)
    return result


@contextlib.contextmanager
def process_binding(argv=(), env=None):
    """Consume inherited fds, or reopen their recorded identity on a fresh resume."""
    environment = os.environ if env is None else env
    argv = list(argv)
    if "--" in argv:
        argv = argv[:argv.index("--")]
    data = _handoff(environment)
    if data and "--worktree" in argv:
        given = argv[argv.index("--worktree") + 1]
        origin = data["record"]["decision"]["first_leg_compose"]["repository_setup"]["cwd"]
        if given not in (origin, ".") and not str(given).startswith("/proc/"):
            # An independently selected repository keeps its existing flow.
            with RepositoryBinding(None) as inactive:
                yield inactive
            return
    active = current()
    if data and active and all(active.fds.get(key) == fd for key, fd in data.get("fds", {}).items()):
        active.verify()
        yield active
        return
    if data is None:
        # Direct wrapper/resume entry also uses the existing sealed route.
        route_file = (argv[argv.index("--route-file") + 1] if "--route-file" in argv
                      else environment.get("AGENT_OWNER_ROUTE_FILE"))
        try:
            route = json.loads(Path(route_file).read_text()) if route_file else {}
        except (OSError, ValueError):
            # The normal route validator owns missing/invalid route receipts.
            # Prepared launches carry their bound descriptors above this path.
            route = {}
        with for_route(route, route_file) as binding:
            yield binding
        return
    # The environment is transport, not approval authority. Re-read the sealed
    # route's creation evidence before adopting or reopening its descriptors.
    try:
        route = json.loads(Path(data["route_file"]).read_text())
        binding = for_route(route, data["route_file"])
        expected = {key: value for key, value in binding.record.get("first_leg", {}).items()
                    if key in ("repository_created", "repository_initialized", "repository_baseline")}
        if (not binding.active or binding.setup != data["record"]["decision"]["first_leg_compose"]["repository_setup"]
                or expected != data["record"]["first_leg"]):
            raise ValueError("binding evidence mismatch")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise RepositoryBindingError("repository-preparation-pending: directory handoff differs from approved record") from exc
    path = binding.setup["cwd"]
    given = argv[argv.index("--worktree") + 1] if "--worktree" in argv else path
    if given not in (path, ".") and not str(given).startswith("/proc/"):
        with RepositoryBinding(None) as inactive:
            yield inactive
        return
    visible = {"parent": Path(path).parent, "leaf": Path(path)}
    if binding.record["first_leg"].get("repository_initialized"):
        visible["git"] = Path(path) / binding.setup.get("git_path", ".git")
    fds = data.get("fds") or {}
    try:
        valid = ("leaf" in fds and set(fds) <= set(visible) and all(type(fd) is int and fd >= 3
                 and _device_inode(os.fstat(fd)) == _device_inode(visible[key].lstat()) for key, fd in fds.items()))
    except OSError:
        valid = False
    if valid:
        # This process owns the inherited descriptors; no pathname is reopened.
        binding.fds = dict(fds)
        for fd in fds.values():
            binding.opened.callback(os.close, fd)
    with binding:
        yield binding


def process_entry(function):
    @functools.wraps(function)
    def bound(*args, **kwargs):
        argv = args[0] if args and args[0] is not None else __import__("sys").argv[1:]
        try:
            with process_binding(argv):
                return function(*args, **kwargs)
        except RepositoryBindingError as exc:
            print(f"check=failed\nreason={exc}\nchild_spawned=0")
            return 65
    return bound


def forwarded_entry(function):
    @functools.wraps(function)
    def bound(command, **kwargs):
        with process_binding(command, kwargs.get("env")):
            options = child_options(env=kwargs.get("env"), cwd=kwargs.get("cwd"),
                                    pass_fds=kwargs.get("pass_fds", ()))
            return function(child_argv(command), **{**kwargs, **options})
    return bound
