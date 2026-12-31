#!/usr/bin/env python3
"""Queue PR merges; validate waiting PRs together without changing their heads."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import locale
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlparse
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import git_index_lock


class MergeError(RuntimeError):
    pass


class CIFailure(MergeError):
    """A completed integration workflow failed, rather than an API request."""


class Changed(MergeError):
    """The validation subject changed; rebuild the remaining integration."""


class Withdrawn(MergeError):
    """No live caller still requests this PR."""


# A GitHub outage or rate-limit window must not discard a PR (or its whole
# batch) on the first failed request: back off and re-ask a few times, and
# only then record the failure. Verdicts that arrive as successful responses
# (CI conclusions, merge refusals) never pass through this retry.
GITHUB_RETRY_ATTEMPTS = 4
GITHUB_RETRY_DELAYS = (1, 2, 4)

_TRANSIENT_GITHUB_FAILURE = re.compile(
    r"error connecting"
    r"|connection (?:refused|reset|timed out|aborted|closed)"
    r"|timed?\s*out|timeout|deadline exceeded"
    r"|tls handshake"
    r"|dial tcp|no such host|temporary failure in name resolution|server misbehaving"
    r"|network is unreachable|no route to host"
    r"|broken pipe|unexpected eof|unexpected end of json input"
    r"|rate limit|abuse detection|please wait a few minutes"
    r"|(?:http|status(?: code)?)[^\d]{0,15}(?:408|425|429|5\d\d)\b"
    r"|\b(?:408|425|429|5\d\d)\s+(?:Request Timeout|Too Many Requests|"
    r"Internal Server Error|Bad Gateway|Service Unavailable|Gateway Timeout)\b",
    re.IGNORECASE)


def transient_github_failure(text):
    """True when a failed `gh` request may succeed if asked again shortly."""
    return bool(_TRANSIENT_GITHUB_FAILURE.search(str(text)))


def expected_head_sha_mismatch(text):
    """True for the update-branch 422 that a lost first response leaves behind."""
    value = str(text).lower()
    return "422" in value and "expected_head_sha" in value


def pull_request_already_exists(text):
    """True when a PR-create POST was refused because that PR already exists."""
    value = str(text).lower()
    return "422" in value and "already exists" in value


def one_line(value):
    return " ".join(str(value).split())


class GitCommandFailure(MergeError):
    """A failed Git subprocess with a lossless byte side channel."""

    def __init__(self, result, cwd, *, precomputed=False):
        encoding = locale.getpreferredencoding(False) or "utf-8"
        self.returncode = result.returncode
        self.stdout_bytes = getattr(result, "raw_stdout", result.stdout) or b""
        self.stderr_bytes = getattr(result, "raw_stderr", result.stderr) or b""
        self.encoding = getattr(result, "encoding", encoding)
        self.stdout = git_index_lock.compatibility_text(
            self.stdout_bytes, self.encoding, failed=True)
        self.stderr = git_index_lock.compatibility_text(
            self.stderr_bytes, self.encoding, failed=True)
        if precomputed:
            self.git_failure = result.git_failure
            self.diagnosis = result.git_diagnosis
        else:
            self.git_failure = git_index_lock.failure_record(
                self.returncode, self.stdout_bytes, self.stderr_bytes, self.encoding)
            diagnosis = git_index_lock.diagnose_failure(
                result.args, cwd, self.returncode, self.stdout_bytes, self.stderr_bytes)
            self.diagnosis = diagnosis if diagnosis and diagnosis.get("state") != "unbound" else None
        super().__init__(one_line(self.stderr or self.stdout or f"git exited {self.returncode}"))

    @classmethod
    def from_completed(cls, result, cwd):
        return cls(result, cwd, precomputed=True)

    def report(self):
        lines = [f"Original Git return code: {self.returncode}"]
        if self.stdout:
            lines.extend(("Original Git stdout:", self.stdout.rstrip("\n")))
        if self.stderr:
            lines.extend(("Original Git stderr:", self.stderr.rstrip("\n")))
        if self.diagnosis:
            lines.append(self.diagnosis["message"])
        return "\n".join(lines)


def pr_list(prs):
    return ",".join(f"#{pr}" for pr in prs)


def pid_start(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    return None if fields[0] in ("Z", "X") else fields[19]


def state_directory(repository):
    state = Path(os.environ.get("XDG_STATE_HOME", ""))
    if not state.is_absolute():
        state = Path.home() / ".local/state"
    key = hashlib.sha256(repository.lower().encode()).hexdigest()[:24]
    return state / "hearting/merge-line" / key


class MergeTurn:
    """The short bookkeeping lock gives the long-lived flock FIFO order.

    One caller may bring several PRs: each has its own row under the caller's
    token, all added in one locked write, so any holder collects them together.
    """

    def __init__(self, directory, *prs, emit=print, interval=1):
        self.directory, self.prs = Path(directory), list(dict.fromkeys(prs))
        self.emit, self.interval = emit, interval
        self.token = uuid.uuid4().hex
        self.guard_fd = self.turn_fd = None
        self.results = {}

    def unsettled(self):
        return [pr for pr in self.prs if pr not in self.results]

    @contextlib.contextmanager
    def guard(self):
        fcntl.flock(self.guard_fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(self.guard_fd, fcntl.LOCK_UN)

    def read(self):
        try:
            fd = os.open(self.directory / "line.json", os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return []
        with os.fdopen(fd) as source:
            rows = json.load(source)
        return [row for row in rows if pid_start(row["pid"]) == row["start"]]

    def save(self, rows):
        fd, name = tempfile.mkstemp(prefix="line-", suffix=".tmp", dir=self.directory)
        try:
            with os.fdopen(fd, "w") as output:
                json.dump(rows, output)
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, self.directory / "line.json")
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def __enter__(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
            self.guard_fd = os.open(self.directory / "bookkeeping.lock", flags, 0o600)
            self.turn_fd = os.open(self.directory / "merge.lock", flags, 0o600)
            with self.guard():
                rows = self.read()
                rows.extend({"token": self.token, "pr": pr, "pid": os.getpid(),
                             "start": pid_start(os.getpid()), "holding": False} for pr in self.prs)
                self.save(rows)
            last = None
            while True:
                with self.guard():
                    rows = self.read()
                    position = next(i for i, row in enumerate(rows) if row["token"] == self.token)
                    self.results = {row["pr"]: row["result"] for row in rows
                                    if row["token"] == self.token and "result" in row}
                    if not self.unsettled():
                        return self
                    if position == 0:
                        try:
                            fcntl.flock(self.turn_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            pass
                        else:
                            rows[0]["holding"] = True
                            self.save(rows)
                            self.emit(f"merge-line: turn PR={pr_list(self.prs)}")
                            return self
                    ahead = rows[position - 1]["pr"] if position else "unknown"
                    waiting_position = position + (0 if rows[0]["holding"] else 1)
                    status = (waiting_position, ahead)
                    if status != last:
                        self.emit(f"merge-line: waiting PR={pr_list(self.prs)} position={waiting_position} ahead=#{ahead}")
                        last = status
                time.sleep(self.interval)
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def collect(self):
        """Snapshot admitted callers; later arrivals keep their FIFO place."""
        with self.guard():
            return list(dict.fromkeys(row["pr"] for row in self.read() if "result" not in row))

    def settle(self, pr, result):
        with self.guard():
            rows = self.read()
            for row in rows:
                if row["pr"] == pr and "result" not in row:
                    row["result"] = result
            self.save(rows)
            if pr in self.prs:
                self.results[pr] = result

    def __exit__(self, *_):
        try:
            if self.guard_fd is not None:
                with self.guard():
                    self.save([row for row in self.read() if row["token"] != self.token])
        finally:
            for fd in (self.turn_fd, self.guard_fd):
                if fd is not None:
                    os.close(fd)
            self.turn_fd = self.guard_fd = None


class GitHub:
    def __init__(self):
        self.retry_sleep = time.sleep
        repo = self.json("repo", "view", "--json", "nameWithOwner,url,defaultBranchRef")
        self.repo = repo["nameWithOwner"]
        self.host = urlparse(repo["url"]).hostname
        self.base = repo["defaultBranchRef"]["name"]
        self.identity = f"{self.host}/{self.repo}"
        self.url = repo["url"] + ".git"

    def json(self, *args):
        sleep = getattr(self, "retry_sleep", time.sleep)
        for attempt in range(GITHUB_RETRY_ATTEMPTS):
            last = attempt + 1 >= GITHUB_RETRY_ATTEMPTS
            try:
                result = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
            except subprocess.TimeoutExpired:
                if last:
                    raise MergeError("GitHub request timed out")
                detail = "GitHub request timed out"
            else:
                if not result.returncode:
                    return json.loads(result.stdout) if result.stdout.strip() else None
                detail = one_line(result.stderr or result.stdout or "GitHub request failed")
                if last or not transient_github_failure(detail):
                    raise MergeError(detail)
            delay = GITHUB_RETRY_DELAYS[min(attempt, len(GITHUB_RETRY_DELAYS) - 1)]
            print(f"merge-line: GitHub request failed temporarily; retrying in {delay}s: {detail}",
                  flush=True)
            sleep(delay)

    def api(self, endpoint, *args):
        return self.json("api", f"repos/{self.repo}/{endpoint}", "--hostname", self.host, *args)

    def snapshot(self, pr):
        return self.json("pr", "view", str(pr), "--repo", self.identity, "--json",
                         "state,isDraft,baseRefName,headRefOid,mergeable,statusCheckRollup,title")

    def base_head(self):
        return self.api(f"commits/{quote(self.base, safe='')}")["sha"]

    def contains_base(self, base, head):
        return self.api(f"compare/{base}...{head}")["merge_base_commit"]["sha"] == base

    def update(self, pr, head):
        try:
            self.api(f"pulls/{pr}/update-branch", "--method", "PUT", "-f", f"expected_head_sha={head}")
        except MergeError as exc:
            # A first PUT whose response was lost lands on the server, so the
            # retry reads back as a 422 expected_head_sha mismatch. That is
            # the landed update reporting itself, not a refusal: accept it
            # only when the PR's current head already contains the base.
            # The caller re-snapshots after update() either way, so a head
            # changed by someone else still gets its CI re-checked from the
            # top. Any other error, or a failed verification, keeps the
            # original refusal.
            if not expected_head_sha_mismatch(exc) or not self._update_landed(pr):
                raise

    def _update_landed(self, pr):
        try:
            pull = self.snapshot(pr)
            if not isinstance(pull, dict) or pull.get("state") != "OPEN" or not pull.get("headRefOid"):
                return False
            return self.contains_base(self.base_head(), pull["headRefOid"])
        except (MergeError, OSError, ValueError, KeyError, TypeError,
                subprocess.TimeoutExpired):
            return False

    def _verified_merge_commit(self, pr, head):
        """Merge commit proving this PR merged the requested head, else None.

        `merged` alone only says the PR merged sometime; in the retry window
        another actor may have pushed a new head and merged that instead.
        Because merge_method=merge is pinned, the merge commit's parents are
        [base, head], so the requested head must be among them. The reads go
        through api(), which already retries transient failures; any read
        that still fails (or is malformed) yields None -- a safe false
        negative -- and the caller re-raises the original merge error.
        """
        try:
            pull = self.api(f"pulls/{pr}")
        except (MergeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            return None
        if not (isinstance(pull, dict) and pull.get("merged") and pull.get("merge_commit_sha")):
            return None
        try:
            parents = self.api(f"git/commits/{pull['merge_commit_sha']}")["parents"]
        except (MergeError, OSError, ValueError, KeyError, TypeError,
                subprocess.TimeoutExpired):
            return None
        if isinstance(parents, list) and any(
                isinstance(row, dict) and row.get("sha") == head for row in parents):
            return pull["merge_commit_sha"]
        return None

    def merge(self, pr, head):
        try:
            result = self.api(f"pulls/{pr}/merge", "--method", "PUT", "-f", f"sha={head}",
                              "-f", "merge_method=merge")
        except MergeError:
            # A lost response may already have merged the PR; a retry of the
            # merge then reads as a refusal. Verify the outcome once (the
            # reads themselves retry transients) before reporting failure,
            # and only count it when the merge commit has our head as a
            # parent -- a different head merged in the meantime is not ours.
            verified = self._verified_merge_commit(pr, head)
            if verified:
                return verified
            raise
        if isinstance(result, dict) and result.get("merged"):
            return result["sha"]
        # A 200 that reports merged:false gets the same verification: the
        # response may be stale/lost while the merge actually landed.
        message = result.get("message", "GitHub did not merge the PR") \
            if isinstance(result, dict) else "GitHub did not merge the PR"
        verified = self._verified_merge_commit(pr, head)
        if verified:
            return verified
        raise MergeError(message)

    def tree(self, commit):
        return self.api(f"git/commits/{commit}")["tree"]["sha"]

    def integration(self, base, entries):
        return Integration(self, base, entries)

    def batch_allowed(self):
        # Indirect merges must never bypass required reviews/checks, even if
        # the operator's credentials happen to have administrator privileges.
        branch = quote(self.base, safe="")
        return (self.api(f"branches/{branch}")["protected"] is False
                and not self.api(f"rules/branches/{branch}"))

    def delete_branch(self, branch, head):
        # Deleting an owned temporary ref is housekeeping, not a source push.
        result = subprocess.run(["git", "push", "--no-verify", f"--force-with-lease=refs/heads/{branch}:{head}",
                                 self.url, f":refs/heads/{branch}"],
                                capture_output=True, text=True, timeout=120)
        if result.returncode:
            raise MergeError(one_line(result.stderr or "integration branch deletion refused; preserved"))


class Integration:
    """Disposable source-only clone, branch and PR; never mutate caller worktrees."""

    def __init__(self, client, base, entries):
        self.client, self.base, self.requested = client, base, entries
        self.entries, self.conflicts = [], []
        self.branch = "merge-line/" + uuid.uuid4().hex
        self.record = state_directory(client.identity) / "batches" / (self.branch.split("/")[-1] + ".json")
        self.data = {"branch": self.branch, "pid": os.getpid(), "start": pid_start(os.getpid())}
        self.temp = None
        self.retry_sleep = time.sleep

    def git(self, *args, check=True):
        argv = ["git", "-C", self.temp.name,
                "-c", "user.name=Hearting merge-line",
                "-c", "user.email=merge-line@hearting.local", *args]
        # Only the network commands cross to GitHub; a transient outage there
        # must not discard the batch on the first failure, so fetch/push get
        # the same classified backoff as `gh` calls. Re-asking is safe:
        # fetch only reads, and pushing the same ref to the same sha is
        # idempotent (a lease that already landed reads back as an ordinary
        # non-transient refusal for publish() to verify, not a retry loop).
        # Local commands (merge, checkout, ...) keep their single attempt.
        retryable = bool(args) and args[0] in ("fetch", "push")
        attempts = GITHUB_RETRY_ATTEMPTS if retryable else 1
        sleep = getattr(self, "retry_sleep", time.sleep)
        encoding = locale.getpreferredencoding(False) or "utf-8"
        for attempt in range(attempts):
            last = attempt + 1 >= attempts
            try:
                raw = subprocess.run(argv, capture_output=True, text=False, timeout=300)
            except subprocess.TimeoutExpired:
                if last:
                    raise
                detail = f"git {args[0]} timed out"
                delay = GITHUB_RETRY_DELAYS[min(attempt, len(GITHUB_RETRY_DELAYS) - 1)]
                print(f"merge-line: {detail} temporarily; retrying in {delay}s", flush=True)
                sleep(delay)
                continue
            result = subprocess.CompletedProcess(
                raw.args, raw.returncode,
                git_index_lock.compatibility_text(raw.stdout, encoding, failed=raw.returncode != 0),
                git_index_lock.compatibility_text(raw.stderr, encoding, failed=raw.returncode != 0))
            result.raw_stdout, result.raw_stderr = raw.stdout, raw.stderr
            result.encoding = encoding
            if raw.returncode:
                detail = one_line(result.stderr or result.stdout)
                if not last and transient_github_failure(f"{result.stderr}\n{result.stdout}"):
                    delay = GITHUB_RETRY_DELAYS[min(attempt, len(GITHUB_RETRY_DELAYS) - 1)]
                    print(f"merge-line: git {args[0]} failed temporarily; retrying in {delay}s: {detail}",
                          flush=True)
                    sleep(delay)
                    continue
                failure = GitCommandFailure(raw, self.temp.name)
                result.git_failure = failure.git_failure
                result.git_diagnosis = failure.diagnosis
                if check:
                    raise failure
            return result

    def save(self):
        self.record.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, name = tempfile.mkstemp(dir=self.record.parent)
        with os.fdopen(fd, "w") as out:
            json.dump(self.data, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, self.record)

    def _create_pr(self):
        prs = ", ".join(f"#{row['pr']}" for row in self.entries)
        try:
            pr = self.client.api("pulls", "--method", "POST", "-f", f"head={self.branch}",
                                 "-f", f"base={self.client.base}", "-f", f"title=묶음 병합 검증: {prs}",
                                 "-f", "body=merge-line의 임시 통합 검사입니다. 원본 PR의 이력과 리뷰를 보존해 각각 병합합니다.")
        except MergeError as exc:
            # A first POST whose response was lost still created the PR, so
            # the retry (or this re-entry) reads back as an already-exists
            # 422; the server refuses a duplicate for the same head. Adopt
            # that open PR only when it sits on this branch at exactly the
            # head we pushed. Any other refusal, or a failed lookup, keeps
            # the original error.
            if not pull_request_already_exists(exc):
                raise
            adopted = self._existing_open_pr()
            if adopted is None:
                raise
            return adopted["number"]
        return pr["number"]

    def _existing_open_pr(self):
        head = self.data.get("head")
        try:
            rows = self.client.api(
                f"pulls?state=open&head={quote(self.client.repo.split('/')[0] + ':' + self.branch, safe='')}")
        except (MergeError, OSError, ValueError, KeyError, TypeError,
                subprocess.TimeoutExpired):
            return None
        if not isinstance(rows, list):
            return None
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("number"), int):
                continue
            row_head = row.get("head")
            if not isinstance(row_head, dict) or row_head.get("ref") != self.branch:
                continue
            if head is not None and row_head.get("sha") != head:
                continue
            return row
        return None

    def __enter__(self):
        try:
            self.temp = tempfile.TemporaryDirectory(prefix="hearting-merge-line-")
            self.git("init", "-q")
            self.git("remote", "add", "origin", self.client.url)
            heads = [row["head"] for row in self.requested]
            self.git("fetch", "--no-tags", "origin", self.base, *heads)
            self.git("checkout", "-q", "-b", self.branch, self.base)
            for row in self.requested:
                before = self.git("rev-parse", "HEAD").stdout.strip()
                result = self.git("merge", "--no-ff", "-m", f"Merge pull request #{row['pr']}\n\n{row.get('title', '')}",
                                  row["head"], check=False)
                if result.returncode:
                    # A real content conflict alone goes to the single-PR path.
                    conflicts = self.git("diff", "--name-only", "--diff-filter=U").stdout
                    if not conflicts:
                        if hasattr(result, "git_failure"):
                            raise GitCommandFailure.from_completed(result, self.temp.name)
                        raise MergeError(one_line(result.stderr or result.stdout))
                    self.git("merge", "--abort")
                    if self.git("rev-parse", "HEAD").stdout.strip() != before:
                        raise MergeError("integration conflict changed the saved prefix")
                    self.conflicts.append(row["pr"])
                    continue
                self.entries.append(dict(row, tree=self.git("rev-parse", "HEAD^{tree}").stdout.strip(),
                                         commit=self.git("rev-parse", "HEAD").stdout.strip()))
            if not self.entries:
                return self
            self.data["head"] = self.git("rev-parse", "HEAD").stdout.strip()
            self.save()  # Recovery covers death during push or PR creation too.
            self.git("push", "origin", f"HEAD:refs/heads/{self.branch}")
            self.data["pr"] = self._create_pr()
            self.save()
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        try:
            if self.record.exists():
                cleanup_integration(self.client, self.record, self.data)
        except (MergeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            # Preserve the exact record. The next holder retries cleanup.
            print(f"merge-line: integration cleanup deferred: {one_line(exc)}", flush=True)
        finally:
            if self.temp is not None:
                self.temp.cleanup()

    def validate(self, emit=print, sleep=time.sleep, interval=10):
        head, pr = self.data["head"], self.data["pr"]
        emit(f"merge-line: waiting batch CI PR=#{pr} head={head}")
        deadline = time.monotonic() + 5400
        while True:
            if self.client.base_head() != self.base:
                raise Changed("default branch moved during integration CI")
            pull = self.client.api(f"pulls/{pr}")
            if pull["state"] != "open" or pull["head"]["sha"] != head:
                raise Changed("integration PR changed")
            runs = self.client.api(f"actions/runs?event=pull_request&head_sha={head}&per_page=100")["workflow_runs"]
            # Choose the latest attempt for every workflow. A green job from a
            # failed workflow never authorizes a merge (the PR302 regression).
            latest = {}
            for run in sorted(runs, key=lambda row: row["id"], reverse=True):
                if run["head_sha"] == head and run["event"] == "pull_request":
                    latest.setdefault(run["workflow_id"], run)
            if latest and all(run["status"] == "completed" for run in latest.values()):
                failures = [run["name"] for run in latest.values() if run["conclusion"] != "success"]
                if failures:
                    raise CIFailure("CI failed: " + ", ".join(failures))
                # GitHub executes the PR merge result, not necessarily its head.
                merge_sha = pull.get("merge_commit_sha")
                if merge_sha and self.client.tree(merge_sha) == self.entries[-1]["tree"]:
                    try:
                        ready = check_state(self.client.snapshot(pr))
                    except MergeError as exc:
                        raise CIFailure(str(exc)) from exc
                    if ready:
                        return
                elif merge_sha:
                    raise Changed("tested integration tree changed")
            if time.monotonic() >= deadline:
                raise MergeError("integration CI did not finish within 90 minutes")
            sleep(interval)

    def publish(self):
        # The checked base is an ancestor, so this lease can only fast-forward
        # that exact base. One push avoids untested intermediate main CI runs.
        self.git("merge-base", "--is-ancestor", self.base, self.data["head"])
        if not self.client.batch_allowed():
            raise MergeError("repository merge policy changed; use original PR path")
        try:
            self.git("push", f"--force-with-lease=refs/heads/{self.client.base}:{self.base}",
                     "origin", f"{self.data['head']}:refs/heads/{self.client.base}")
        except (MergeError, subprocess.TimeoutExpired):
            current = self.client.base_head()
            if self.client.contains_base(self.data["head"], current):
                return  # Lost response after a successful push; never replay it.
            if current != self.base:
                raise Changed("default branch moved; lease preserved its successor")
            raise MergeError("integration publication refused; use original PR path")


def cleanup_integration(client, record, data):
    """Only our recorded branch at its exact head may be deleted."""
    branch, head = data["branch"], data["head"]
    if not branch.startswith("merge-line/") or branch.split("/")[-1] != record.stem:
        raise MergeError("integration cleanup identity mismatch")
    prs = client.api(f"pulls?state=open&head={quote(client.repo.split('/')[0] + ':' + branch, safe='')}")
    for pr in prs:
        if pr["head"]["sha"] != head:
            raise MergeError("integration branch changed; preserved")
    refs = client.api(f"git/matching-refs/heads/{quote(branch, safe='/')}")
    exact = [row for row in refs if row["ref"] == f"refs/heads/{branch}"]
    if exact:
        if exact[0]["object"]["sha"] != head:
            raise MergeError("integration branch changed; preserved")
        # Deleting the exact head closes its open temporary PR on GitHub. Do
        # not PATCH it first: a successor push must preserve both branch/PR.
        client.delete_branch(branch, head)
    record.unlink()


def recover_integrations(client, emit=print):
    for record in sorted((state_directory(client.identity) / "batches").glob("*.json")):
        try:
            data = json.loads(record.read_text())
            if pid_start(data["pid"]) != data["start"]:
                cleanup_integration(client, record, data)
        except (MergeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            emit(f"merge-line: integration cleanup deferred: {one_line(exc)}")


def check_state(snapshot):
    checks = snapshot.get("statusCheckRollup") or []
    pending, success, failed = not checks, False, []
    for check in checks:
        if check.get("__typename") == "StatusContext":
            state, name = check.get("state"), check.get("context", "status")
        else:
            state = check.get("conclusion") if check.get("status") == "COMPLETED" else "PENDING"
            name = check.get("name", "check")
        if state == "SUCCESS":
            success = True
        elif state in ("SKIPPED", "NEUTRAL"):
            continue
        elif state in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED",
                       "STARTUP_FAILURE", "STALE"):
            failed.append(name)
        else:
            pending = True
    if failed:
        raise MergeError("CI failed: " + ", ".join(failed))
    if checks and not pending and not success:
        raise MergeError("CI finished without a successful check")
    return not pending and success


def merge_pr(client, pr, emit=print, sleep=time.sleep, interval=10, admitted=lambda: True):
    last = None
    while True:
        if not admitted():
            raise Withdrawn("caller stopped")
        snapshot = client.snapshot(pr)
        if snapshot["state"] == "MERGED":
            emit(f"merge-line: already merged PR=#{pr}")
            return None
        if snapshot["state"] != "OPEN" or snapshot["isDraft"]:
            raise MergeError("PR is closed or draft")
        if snapshot["baseRefName"] != client.base:
            raise MergeError(f"PR base must be {client.base}")
        if snapshot["mergeable"] == "CONFLICTING":
            raise MergeError("PR has merge conflicts")
        head, base = snapshot["headRefOid"], client.base_head()
        if not client.contains_base(base, head):
            if not admitted():
                raise Withdrawn("caller stopped")
            emit(f"merge-line: updating PR=#{pr} head={head} base={base}")
            client.update(pr, head)
            deadline = time.monotonic() + 120
            while True:
                updated = client.snapshot(pr)
                if updated["headRefOid"] != head or updated["state"] != "OPEN" or updated["isDraft"]:
                    break
                if time.monotonic() >= deadline:
                    raise MergeError("branch update was accepted but the new head is not visible")
                sleep(interval)
            last = None
            continue
        if not check_state(snapshot) or snapshot["mergeable"] != "MERGEABLE":
            status = (head, tuple((c.get("name", c.get("context")), c.get("status"),
                                  c.get("conclusion", c.get("state")))
                                 for c in snapshot.get("statusCheckRollup") or []))
            if status != last:
                emit(f"merge-line: waiting CI PR=#{pr} head={head}")
                last = status
            sleep(interval)
            continue
        # No other participant can merge during this turn. Catch outside pushes
        # or raw merges too; the server then checks the exact head atomically.
        current = client.snapshot(pr)
        if current["headRefOid"] != head or client.base_head() != base:
            last = None
            continue
        if current["state"] != "OPEN":
            continue
        if current["isDraft"] or current["baseRefName"] != client.base:
            raise MergeError("PR became draft or changed its base")
        if not check_state(current) or current["mergeable"] != "MERGEABLE":
            sleep(interval)
            continue
        if not admitted():
            raise Withdrawn("caller stopped")
        commit = client.merge(pr, head)
        emit(f"merge-line: merged PR=#{pr} head={head} commit={commit}")
        return commit


def outcome(pr, ok, detail):
    result = {"ok": ok, "message": f"merge-line: {'merged' if ok else 'failed'} PR=#{pr}: {one_line(detail)}"}
    if isinstance(detail, GitCommandFailure):
        result["git_failure"] = detail.git_failure
        if detail.diagnosis:
            result["git_diagnosis"] = detail.diagnosis
        result["message"] += "\n" + detail.report()
    return result


def merge_batch(client, prs, settle, emit=print, sleep=time.sleep, admitted=lambda _: True):
    """Bisect failed CI, consume each exact PR once, continue eligible siblings."""
    pending = list(dict.fromkeys(prs))

    def finish(pr, ok, detail):
        result = outcome(pr, ok, detail)
        emit(result["message"])
        settle(pr, result)
        if pr in pending:
            pending.remove(pr)

    def single(pr):
        if pr not in pending:
            return
        try:
            if not admitted(pr):
                raise Withdrawn("caller stopped")
            commit = merge_pr(client, pr, emit=emit, sleep=sleep, admitted=lambda: admitted(pr))
            finish(pr, True, commit or "already merged")
        except Withdrawn:
            pending.remove(pr)
        except MergeError as exc:
            finish(pr, False, exc)

    def process(group):
        group = [pr for pr in group if pr in pending]
        while group:
            entries = []
            for pr in group:
                if not admitted(pr):
                    pending.remove(pr)
                    continue
                current = client.snapshot(pr)
                if current["state"] == "MERGED":
                    finish(pr, True, "already merged")
                elif current["state"] != "OPEN" or current["isDraft"]:
                    finish(pr, False, "PR is closed or draft")
                elif current["baseRefName"] != client.base:
                    finish(pr, False, f"PR base must be {client.base}")
                else:
                    entries.append({"pr": pr, "head": current["headRefOid"], "title": current.get("title", "")})
            group = [row["pr"] for row in entries]
            if not group:
                return
            base = client.base_head()
            conflicts = []
            try:
                with client.integration(base, entries) as batch:
                    conflicts = batch.conflicts
                    if batch.entries:
                        batch.validate(emit=emit, sleep=sleep)
                        if client.base_head() != base:
                            raise Changed("default branch moved after CI")
                        for row in batch.entries:
                            pr, head = row["pr"], row["head"]
                            current = client.snapshot(pr)
                            if (current["state"] != "OPEN" or current["isDraft"]
                                    or current["headRefOid"] != head
                                    or current["baseRefName"] != client.base
                                    or not admitted(pr)):
                                raise Changed(f"PR #{pr} or default branch changed after CI")
                        if client.base_head() != base:
                            raise Changed("default branch changed before publication")
                        try:
                            batch.publish()
                        except Changed:
                            raise
                        except MergeError as exc:
                            emit(f"merge-line: {one_line(exc)}")
                            for row in batch.entries:
                                single(row["pr"])
                        else:
                            changed = []
                            for row in batch.entries:
                                try:
                                    current = client.snapshot(row["pr"])
                                except (MergeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
                                    emit(f"merge-line: published PR=#{row['pr']}; observation unavailable: {one_line(exc)}")
                                    current = {"headRefOid": row["head"], "state": "UNKNOWN"}
                                if current["headRefOid"] != row["head"] and current["state"] == "OPEN":
                                    changed.append(row["pr"])
                                    continue
                                finish(row["pr"], True, f"head={row['head']} commit={row['commit']}")
                            if changed:
                                raise Changed(f"PRs {changed} received new heads during publication")
                for pr in conflicts:
                    emit(f"merge-line: integration conflict PR=#{pr}; using original path")
                    single(pr)
                return
            except Changed as exc:
                emit(f"merge-line: rebuilding remaining batch: {one_line(exc)}")
                group = [pr for pr in group if pr in pending]
                continue
            except CIFailure as exc:
                # A failed old head is no more authoritative than a passed old
                # head. Recheck before assigning blame or splitting the group.
                if client.base_head() != base:
                    emit("merge-line: failed batch base changed; rebuilding")
                    continue
                stale = False
                for row in entries:
                    current = client.snapshot(row["pr"])
                    if (current["headRefOid"] != row["head"] or current["state"] != "OPEN"
                            or current["isDraft"] or current["baseRefName"] != client.base):
                        stale = True
                        break
                if stale:
                    emit("merge-line: failed batch subject changed; rebuilding")
                    continue
                tested = [pr for pr in group if pr not in conflicts]
                if len(tested) == 1:
                    finish(tested[0], False, exc)
                elif tested:
                    emit(f"merge-line: splitting failed batch PRs={','.join(map(str, tested))}")
                    mid = len(tested) // 2
                    process(tested[:mid])
                    process(tested[mid:])
                for pr in conflicts:
                    single(pr)
                return

    try:
        process(pending[:])
    except (MergeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        for pr in pending[:]:
            finish(pr, False, exc)


def run_turn(client, turn, emit=print, sleep=time.sleep):
    for result in turn.results.values():  # settled by the holders before this turn
        emit(result["message"])
    if not turn.unsettled():
        return all(result["ok"] for result in turn.results.values())
    recover_integrations(client, emit=emit)
    # One brief admission window coalesces simultaneous callers. A backlog
    # accumulated during the preceding CI is already available immediately.
    prs = turn.collect()
    if len(prs) == 1:
        sleep(1)
        prs = turn.collect()
    allowed = False
    if len(prs) > 1:
        try:
            allowed = client.batch_allowed()
        except (MergeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            emit(f"merge-line: batch policy unavailable; using original path: {one_line(exc)}")
    if allowed:
        emit(f"merge-line: batch PRs={','.join(map(str, prs))}")
        merge_batch(client, prs, turn.settle, emit=emit, sleep=sleep,
                    admitted=lambda pr: pr in turn.collect())
    else:
        for pr in turn.unsettled():
            try:
                commit = merge_pr(client, pr, emit=emit, sleep=sleep)
                turn.settle(pr, outcome(pr, True, commit or "already merged"))
            except MergeError as exc:
                turn.settle(pr, outcome(pr, False, exc))
                emit(turn.results[pr]["message"])
    return not turn.unsettled() and all(result["ok"] for result in turn.results.values())


def remind_backlog(pr):
    """After a merge, name on stderr the backlog jobs whose last memo names this PR.  Never changes the result."""
    try:
        import backlog
        for line in backlog.pr_close_notices(pr):
            print(line, file=sys.stderr, flush=True)
    except (Exception, SystemExit, KeyboardInterrupt):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prs", metavar="PR", type=int, nargs="+",
                        help="PR number in the current GitHub repository; several are validated as one batch")
    args = parser.parse_args()
    if min(args.prs) < 1:
        parser.error("PR number must be positive")
    def interrupted(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    turn = None
    def unfinished():
        return pr_list((turn.unsettled() if turn else None) or args.prs)
    try:
        client = GitHub()
        def emit(line):
            value = str(line)
            print(value if "\nOriginal Git " in value else one_line(value), flush=True)
        turn = MergeTurn(state_directory(client.identity), *args.prs, emit=emit)
        with turn:
            merged = run_turn(client, turn, emit=emit)
        for pr, result in turn.results.items():
            if result["ok"]:  # (outside the turn: the next caller does not wait on the reminder)
                remind_backlog(pr)
        return 0 if merged else 1
    except KeyboardInterrupt:
        print(f"merge-line: stopped PR={unfinished()}; turn released", flush=True)
        return 130
    except (MergeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        failed = f"merge-line: failed PR={unfinished()}: {one_line(exc)}; turn released"
        print(f"{failed}\n{exc.report()}" if isinstance(exc, GitCommandFailure) else failed, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
