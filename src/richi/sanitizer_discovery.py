"""On-demand discovery of known agent caches and registered linked Git checkouts."""
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
from itertools import islice
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

from . import agents, cleanup_inspect, git_evidence, sanitizer_duplicates


LOCAL_FS = {"apfs", "hfs", "hfsplus", "ext2", "ext3", "ext4", "xfs", "btrfs", "zfs",
            "ufs", "f2fs", "bcachefs", "exfat", "vfat", "ntfs3", "overlay"}
SYSTEM = {"/Applications", "/Library", "/System", "/Network", "/net", "/dev", "/proc", "/sys",
          "/bin", "/sbin", "/usr", "/etc", "/boot", "/run", "/snap", "/nix", "/private/etc",
          "/private/var", "/var"}
SKIP = {".git", ".hg", ".svn", ".ssh", ".gnupg", ".aws", ".kube", ".Trash", ".Trashes", ".Spotlight-V100",
        ".DocumentRevisions-V100", ".fseventsd", "node_modules", "vendor", ".venv", "venv", "site-packages",
        "target", "dist", "build", "__pycache__", "Library", ".local", ".config", ".cache", ".npm",
        ".cargo", ".rustup", ".gradle", ".docker", ".colima", ".lima", ".gem", ".nvm", ".pyenv",
        "sessions", "archived_sessions", "chat-history", "User", ".codex", ".claude", ".cursor", ".gemini",
        "go-build", "golangci-lint", "pip-cache", "uv-cache", "TemporaryItems", "AppTranslocation"}
GENERATED = {".uv-cache", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".turbo", ".gocache"}
ELECTRON = ("Cache", "Code Cache", "GPUCache", "DawnGraphiteCache", "DawnWebGPUCache", "CachedData")
SHARED_CACHES = ("Library/Caches/go-build", "Library/Caches/golangci-lint", "Library/Caches/com.apple.python",
                 ".cache/go-build", ".cache/golangci-lint", ".cache/uv")
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
DAY = 86400


def _path(value):
    return Path(os.path.abspath(os.fspath(value)))


def _unescape(value):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def _mounts():
    mounts = {}
    if sys.platform == "darwin":
        listing = subprocess.run(["/sbin/mount"], capture_output=True, timeout=4, check=True)
        for line in os.fsdecode(listing.stdout).splitlines():
            match = re.match(r".*? on (/.*?) \(([^, )]+)(.*?)\)$", line)
            if match:
                path, kind, options = match.groups()
                mounts[Path(_unescape(path))] = kind in LOCAL_FS and "local" in options.split(", ")
    else:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as records:
            for record in records:
                fields, filesystem = record.split(" - ", 1)
                parts = fields.split()
                path = Path(_unescape(parts[4]))
                kind = filesystem.split()[0]
                mounts[path] = ((kind in LOCAL_FS and (parts[3] == "/" or kind == "btrfs"))
                                or (kind == "tmpfs" and path in (Path("/tmp"), Path("/var/tmp"))))
    if Path("/") not in mounts:
        raise ValueError("таблица монтирования не содержит корневой том")
    return mounts


def _under(path, roots):
    return any(path == root or root in path.parents for root in roots)


def _chat_area(path, home):
    base = home / "Documents/Codex"
    if not path.is_relative_to(base):
        return None
    parts = path.relative_to(base).parts
    if len(parts) >= 3 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[0]) and not parts[1].startswith("."):
        return parts[2]
    return None


class _Scope:
    def __init__(self, home, mounts, roots, temp):
        self.home, self.mounts, self.roots, self.temp = home, mounts, roots, temp
        self.home_temp = [root for root in temp if home in root.parents]
        self.home_parents = {Path("/Users"), Path("/home")}
        if home.parent.name in ("Users", "home"):
            self.home_parents.add(home.parent)

    def permits(self, path):
        if self.roots is not None and not _under(path, (*self.roots, self.home)):
            return False
        if any(root in path.parents for root in self.home_parents) and not _under(path, (self.home,)):
            return False
        if _under(path, (Path("/root"),)) and self.home != Path("/root"):
            return False
        covered = [self.mounts[parent] for parent in (path, *path.parents) if parent in self.mounts]
        return bool(covered) and all(covered)

    def is_temporary(self, path):
        roots = self.home_temp if _under(path, (self.home,)) else self.temp
        return _under(path, roots)

    @contextmanager
    def directory(self, path):
        if not self.permits(path):
            raise PermissionError("вне локальной области проверки")
        # Pin every component so even a concurrent change to a symlink cannot
        # redirect inspection into another profile, mount or directory.
        fd = os.open("/", DIRECTORY)
        try:
            for name in path.parts[1:]:
                next_fd = os.open(name, DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = next_fd
                if os.fstat(fd).st_uid not in (0, os.getuid()):
                    raise PermissionError("каталог принадлежит другому пользователю")
            yield fd
        finally:
            os.close(fd)

    def pointer(self, path):
        with self.directory(path.parent) as directory:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("ожидался обычный файл Git")
                data = stream.read(16385)
        value = os.fsdecode(data).removesuffix("\n")
        if not value or len(data) > 16384 or any(ord(char) < 32 for char in value):
            raise ValueError("не удалось прочитать указатель Git")
        return value

    def children(self, directory):
        with self.directory(directory) as fd, os.scandir(fd) as entries:
            for entry in entries:
                child = directory / entry.name
                # An automount must be recognized before stat or open.
                if child not in self.mounts and entry.is_dir(follow_symlinks=False):
                    yield child


def cache_locations(home, cache_base, codex, claude):
    yield codex / "cache", "Codex"
    yield claude / "cache", "Claude"
    for agent, paths in [(None, SHARED_CACHES), *agents.DISK_CACHE_PATHS.items()]:
        for rel in paths:
            yield home / rel, agent
            if rel.startswith(".cache/"):
                yield cache_base / rel[7:], agent
    for agent, app in agents.DISK_ELECTRON_PROFILES.items():
        for base in (home / "Library/Application Support" / app, home / ".config" / app):
            for name in ELECTRON:
                yield base / name, agent


class _Discovery:
    def __init__(self, scope, registered, deadline, clock, now, max_dirs, environ, *, agent_only=False, progress=None):
        self.scope, self.registered = scope, registered
        self.deadline, self.clock, self.now, self.max_dirs = deadline, clock, now, max_dirs
        self.start = clock()
        self.agent_only = agent_only
        self.progress = progress
        self.next_update = 0
        self.errors, self.rows = [], {}
        self.limits, self.identities, self.git_activity = [], set(), {}
        self.partial = False
        self.visited, self.indexes = {}, set()
        self.depth_skips = 0
        self.duplicates = sanitizer_duplicates.LargeFiles()
        self.active_roots = []
        self.agent_roots = [(scope.home / rel, agent) for agent, paths in agents.DISK_WORKTREE_ROOTS.items()
                            for rel in paths]
        self.cache_base = agents._home_variable(environ, scope.home, "XDG_CACHE_HOME", ".cache")
        self.codex = agents._codex_profile(environ, scope.home)
        self.claude = agents._home_variable(environ, scope.home, "CLAUDE_CONFIG_DIR", ".claude")
        self.agent_roots.extend([(self.codex / "worktrees", "Codex"), (self.claude / "worktrees", "Claude")])

    def report(self, phase, *, done=None, total=None, periodic=False):
        if self.progress is None:
            return
        if periodic:
            now = time.monotonic()
            if now < self.next_update:
                return
            self.next_update = now + 0.2
        self.progress(phase, directories=len(self.visited), found=len(self.rows), done=done, total=total)

    def error(self, detail):
        self.partial = True
        if len(self.errors) < 40:
            self.errors.append(str(detail))

    def limit(self, message):
        if message not in self.limits:
            self.limits.append(message)

    def compare_files(self, cutoff):
        result = self.duplicates.compare(self.scope, self.clock, cutoff)
        if result["partial"]:
            self.limit("Сравнены не все крупные временные файлы")
        return result

    def check_repositories(self, cutoff):
        # Sizing unrelated caches must not consume the time needed to identify unsaved work.
        paths = (path for path, row in self.rows.items() if row["kind"] == "temporary_repo")
        temp = self.scope.temp[-1]
        ordered = sorted(paths, key=lambda p: (not _under(p, (temp,)), -self.git_activity.get(p, 0), str(p)))
        self.report("git", done=0, total=len(ordered))
        for index, path in enumerate(ordered, 1):
            row = self.rows[path]
            remaining = cutoff - self.clock()
            try:
                if remaining <= 0:
                    raise git_evidence.GitTimeoutError("Git inventory time limit")
                with git_evidence.operation_deadline(time.monotonic() + min(3.0, remaining)):
                    verdict = _temporary_repository(path, row)
            except git_evidence.GitTimeoutError:
                self.limit("Не все временные репозитории проверены в Git за отведённое время")
                verdict = "review", "Истекло время проверки Git. Сохранность работы требует проверки."
            except (ValueError, OSError, RuntimeError):
                verdict = "review", "Не удалось полностью проверить Git. Сохранность работы требует проверки."
            row["recommendation"], row["reason"] = verdict
            self.report("git", done=index, total=len(ordered))

    def agent(self, path):
        for root, agent in self.agent_roots:
            if _under(path, (root,)):
                return agent
        for component in path.parents:
            if component.name == "worktrees" and component.parent.name in (".claude", ".cursor", ".codex"):
                return {".claude": "Claude", ".cursor": "Cursor", ".codex": "Codex"}[component.parent.name]
        return None

    def add(self, path, kind, agent=None):
        if (path in self.rows or _under(path, self.registered) or not self.scope.permits(path)
                or _chat_area(path, self.scope.home) == "outputs"):
            return
        try:
            with self.scope.directory(path) as fd:
                info = os.fstat(fd)
                identity = (info.st_dev, info.st_ino)
                if info.st_uid != os.getuid() or identity in self.identities:
                    return
        except (FileNotFoundError, NotADirectoryError):
            return
        if len(self.rows) >= 3000:
            self.limit("Достигнут предел в 3000 найденных каталогов")
            return
        self.identities.add(identity)
        self.rows[path] = {"path": str(path), "kind": kind, "agent": agent, "directory_id": list(identity)}

    def add_cache(self, path, agent):
        try:
            self.add(path, "cache", agent)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                self.error(f"{path}: {exc}")

    def caches(self):
        for path, agent in cache_locations(self.scope.home, self.cache_base, self.codex, self.claude):
            if agent or not self.agent_only:
                self.add_cache(path, agent)
                if self.agent_only and path in self.rows and str(path) not in self.active_roots:
                    self.active_roots.append(str(path))

    def linked(self, path, pointer=None):
        value = self.scope.pointer(path / ".git") if pointer is None else pointer
        if not value.startswith("gitdir: "):
            return
        admin = _path(path / value[8:])
        if admin.parent.name != "worktrees" or not self.scope.permits(admin):
            return
        common = admin.parent.parent
        if (_path(admin / self.scope.pointer(admin / "commondir")) != common
                or _path(admin / self.scope.pointer(admin / "gitdir")) != path / ".git"):
            return
        with self.scope.directory(common / "objects"), self.scope.directory(admin) as fd:
            if os.fstat(fd).st_uid != os.getuid():
                return
            self.git_activity[path] = os.stat("HEAD", dir_fd=fd, follow_symlinks=False).st_mtime
        agent = self.agent(path)
        self.add(path, "worktree", agent)
        if agent:
            for name in (*GENERATED, "node_modules/.cache", ".next/cache"):
                self.add_cache(path / name, agent)
        return common

    def index(self, common):
        if self.agent_only or common in self.indexes:
            return
        self.indexes.add(common)
        try:
            for admin in self.scope.children(common / "worktrees"):
                if self.clock() >= self.cutoff:
                    self.limit("Истекло время проверки реестров Git")
                    break
                try:
                    marker = _path(admin / self.scope.pointer(admin / "gitdir"))
                    if marker.name == ".git" and self.scope.permits(marker.parent):
                        self.linked(marker.parent)
                except (FileNotFoundError, NotADirectoryError):
                    continue  # Retired worktrees can remain in Git's registration.
                except (OSError, ValueError) as exc:
                    self.error(f"{admin}: {exc}")
        except (FileNotFoundError, NotADirectoryError):
            pass

    def explore(self, roots, cutoff, depth_limit, *, scan_sources=False):
        self.cutoff = cutoff
        phase = "local" if scan_sources else "priority"
        self.report(phase)
        queue = deque((root, 0) for root in roots)
        while queue:
            if self.clock() >= cutoff or len(self.visited) >= self.max_dirs:
                return False
            path, depth = queue.popleft()
            area = _chat_area(path, self.scope.home)
            if area == "outputs" or not self.scope.permits(path):
                continue
            try:
                with self.scope.directory(path) as fd:
                    info = os.fstat(fd)
                    key = (info.st_dev, info.st_ino)
                    remaining = depth_limit - depth + (depth_limit + 1 if scan_sources else 0)
                    if info.st_uid not in (0, os.getuid()) or self.visited.get(key, -1) >= remaining:
                        continue
                    self.visited[key] = remaining
                    self.report(phase, periodic=True)
                    if not depth and len(self.active_roots) < 100:
                        self.active_roots.append(str(path))
                    temporary = self.scope.is_temporary(path) and not _under(path, self.registered)
                    if path / ".git" in self.scope.mounts:
                        continue
                    try:
                        marker = os.stat(".git", dir_fd=fd, follow_symlinks=False)
                    except FileNotFoundError:
                        marker = None
                    if marker and stat.S_ISREG(marker.st_mode) and not 0 < marker.st_size <= 16384:
                        marker = None
                    common = None
                    if marker and stat.S_ISREG(marker.st_mode):
                        try:
                            common = self.linked(path)
                        except (FileNotFoundError, NotADirectoryError):
                            pass
                        if common:
                            self.index(common)
                    elif marker and stat.S_ISDIR(marker.st_mode):
                        self.index(path / ".git")
                        if temporary:
                            with self.scope.directory(path / ".git") as admin:
                                try:
                                    head = os.stat("HEAD", dir_fd=admin, follow_symlinks=False)
                                    if stat.S_ISREG(head.st_mode):
                                        self.add(path, "temporary_repo")
                                        self.git_activity[path] = max(info.st_mtime, head.st_mtime)
                                except FileNotFoundError:
                                    pass
                    if path.name.endswith(".git"):
                        self.index(path)
                        continue
                    agent = self.agent(path)
                    managed_child = any(root.name == "worktrees" and path.parent.parent == root
                                        for root, _ in self.agent_roots)
                    if (agent and not common and
                            (path.parent.name == "scratch-workspaces" or managed_child or
                             (area == "work" and path.parent.parent.parent == self.scope.home / "Documents/Codex") or
                             (marker and stat.S_ISDIR(marker.st_mode) and "worktrees" in path.parts))):
                        self.add(path, "workspace", agent)
                    if agent and (marker or path.name in ("work", "scratch", "project")):
                        for name in ("node_modules/.cache", ".next/cache"):
                            self.add_cache(path / name, agent)
                    # Check agent-managed worktrees inside a checkout without walking its source.
                    if marker:
                        for name in (".claude", ".cursor", ".codex"):
                            queue.append((path / name / "worktrees", depth + 1))
                    with os.scandir(fd) as entries:
                        for index, entry in enumerate(entries):
                            if index % 256 == 0 and self.clock() >= cutoff:
                                return False
                            name = entry.name
                            child = path / name
                            if child in self.scope.mounts:
                                continue
                            if not entry.is_dir(follow_symlinks=False):
                                if temporary and not name.startswith(".") and entry.is_file(follow_symlinks=False):
                                    self.duplicates.consider(child, entry.stat(follow_symlinks=False))
                                continue
                            if agent and name in GENERATED:
                                self.add_cache(child, agent)
                                continue
                            if name == "uv-cache":
                                # uv creates versioned buckets. A temp folder's name alone
                                # says nothing about either its contents or its owner.
                                with self.scope.directory(child) as cache_fd, os.scandir(cache_fd) as buckets:
                                    if any(re.fullmatch(r"(archive|wheels|sdists|interpreter)-v\d+", bucket.name)
                                           and bucket.is_dir(follow_symlinks=False) for bucket in islice(buckets, 128)):
                                        self.add_cache(child, agent)
                                        continue
                            if (name in SKIP or name in GENERATED or self.rows.get(child, {}).get("kind") == "cache"
                                    or name.endswith((".app", ".photoslibrary", ".framework", ".bundle"))
                                    or (name == "mod" and path.name == "pkg")
                                    or (path in self.scope.temp and name.startswith("com.apple."))
                                    or str(child) in SYSTEM or name.startswith(".richi-cleanup-hold-")):
                                continue
                            if marker and not temporary and not scan_sources and name not in ("worktrees", "experiments", "work"):
                                continue
                            if depth >= depth_limit:
                                self.depth_skips += 1
                                continue
                            if len(queue) >= self.max_dirs:
                                return False
                            queue.append((child, depth + 1))
            except (FileNotFoundError, NotADirectoryError):
                pass
            except (OSError, ValueError) as exc:
                if getattr(exc, "errno", None) != errno.ELOOP:
                    self.error(f"{path}: {exc}")
        return True


def _measure(scope, path, clock, deadline, registered, counted_links, count, links):
    size = contribution = latest = entries = 0
    complete = True

    def account(info):
        nonlocal size, contribution, latest
        latest = max(latest, info.st_mtime)
        multi = stat.S_ISREG(info.st_mode) and info.st_nlink > 1
        key = (info.st_dev, info.st_ino)
        blocks = info.st_blocks * 512
        if multi:
            copies = links[key][2] if key in links else 0
            links[key] = (blocks, info.st_nlink, copies + 1)
            if copies:
                return
        size += blocks
        if count and (not multi or key not in counted_links):
            contribution += blocks
            if multi:
                counted_links.add(key)

    def walk(fd, folder, device, depth=0):
        nonlocal entries, complete
        if depth > 64 or clock() >= deadline:
            raise TimeoutError
        with os.scandir(fd) as children:
            for entry in children:
                entries += 1
                if entries % 128 == 0 and clock() >= deadline:
                    raise TimeoutError
                child = folder / entry.name
                if child in scope.mounts or child in registered:
                    complete = False
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if info.st_dev != device or info.st_uid not in (0, os.getuid()):
                        complete = False
                        continue
                    account(info)
                    if stat.S_ISDIR(info.st_mode):
                        child_fd = os.open(entry.name, DIRECTORY, dir_fd=fd)
                        try:
                            if os.path.samestat(info, os.fstat(child_fd)):
                                walk(child_fd, child, device, depth + 1)
                            else:
                                complete = False
                        finally:
                            os.close(child_fd)
                except TimeoutError:
                    raise
                except OSError:
                    complete = False
    try:
        with scope.directory(path) as fd:
            info = os.fstat(fd)
            account(info)
            walk(fd, path, info.st_dev)
    except OSError:
        complete = False
    return size, contribution, latest, complete


def _temporary_repository(path, row):
    """A ref in this clone (even origin/*) cannot prove a second copy survives removal."""
    git = cleanup_inspect._git
    admin = path / ".git"
    if (git_evidence.git_path(path, "--show-toplevel") != path
            or git_evidence.git_path(path, "--git-common-dir") != admin
            or git_evidence.git_path(path, "--absolute-git-dir") != admin):
        return "review", "Не удалось подтвердить отдельный корень репозитория."
    if cleanup_inspect.private_state_issue(admin, linked=False):
        return "keep", "В репозитории есть незавершённая операция Git или служебные ссылки."
    if len(git(path, "worktree", "list", "--porcelain", "-z").rstrip(b"\0").split(b"\0\0")) > 1:
        return "keep", "От этого репозитория зависят другие рабочие копии."
    if git(path, "for-each-ref", "--count=1", "--format=%(refname)", "refs/stash"):
        return "keep", "В репозитории есть отложенные изменения (stash)."
    issue = cleanup_inspect.checkout_files_issue(path)
    if issue:
        if "modified, untracked or ignored" in issue:
            return "keep", "Есть изменённые, неотслеживаемые или игнорируемые файлы."
        return "review", "Git не подтвердил чистоту всех файлов. Требуется отдельная проверка."
    branch, _ = git_evidence._git(path, ["symbolic-ref", "--quiet", "--short", "HEAD"], allowed=(0, 1))
    row["branch"] = os.fsdecode(branch.strip()) or None
    row["head"] = git(path, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    if git(path, "rev-list", "--max-count=1", "HEAD", "--all", "--reflog", "--not", "--remotes", "--"):
        return "keep", "Есть коммиты вне известных удалённых веток. Проверьте, где сохранена их история."
    return "review", "Рабочая копия чистая. Перед удалением подтвердите историю в другом репозитории и завершение задачи."


def _recommend(row, path, now, modified, deadline):
    if row["kind"] == "temporary_repo":
        if path == _path(os.getcwd()) or path in _path(os.getcwd()).parents:
            return "keep", "В этом каталоге запущен текущий процесс."
        return row["recommendation"], row["reason"]
    if path.name.endswith(".ShipIt") or path.name in ("com.openai.codex", "com.anthropic.claudefordesktop"):
        return "review", "Каталог может содержать подготовленное обновление приложения. Проверьте, завершилась ли установка."
    if not row["size_complete"]:
        return "review", "Объём измерен частично. Проверьте доступ, вложенные тома и оставшиеся файлы."
    if row["kind"] == "workspace":
        if path.name == "work" and row["agent"] == "Codex":
            return "review", "Рабочие файлы чата Codex могут содержать результаты эксперимента. Проверьте их перед очисткой."
        return "review", "Рабочий каталог агента может содержать самостоятельный проект и уникальные результаты."
    if row["kind"] == "cache" and row["agent"] is None:
        return "review", "Общий кэш инструментов. Его используют и обычные сборки; принадлежность агенту не установлена."
    if path == _path(os.getcwd()) or path in _path(os.getcwd()).parents:
        return "keep", "В этом каталоге запущен текущий процесс."
    recent = modified > now - 7 * DAY
    recent_reason = "Файлы менялись за последние семь дней. Проверьте, завершена ли работа."
    if row["kind"] == "cache":
        if recent:
            return "review", recent_reason
        return "candidate", "Известный кэш приложения или инструментов сборки. После очистки его потребуется построить заново."
    try:
        with git_evidence.operation_deadline(deadline):
            state = {}
            issue = cleanup_inspect._worktree(path, state)
        if state.get("branch"):
            row["branch"] = state["branch"]
        if issue:
            if "modified, untracked or ignored" in issue:
                return "keep", "В копии есть изменённые, неотслеживаемые или игнорируемые файлы."
            if "locked" in issue or "unfinished" in issue or "not retained" in issue:
                return "keep", "Копия заблокирована, содержит незавершённую работу или коммиты без ветки или тега."
            return "review", "Git требует дополнительной проверки перед очисткой этой копии."
    except (ValueError, OSError, RuntimeError):
        return "review", "Не удалось подтвердить состояние Git. Нужна ручная проверка."
    if recent:
        return "review", recent_reason
    return "candidate", "Связанная копия чистая, история закреплена в Git. Проверьте открытые задачи, PR и процессы."


def _volume_roots(mounts, scope):
    protected = {Path(p) for p in SYSTEM} | {Path("/var/lib"), Path("/private/tmp"), Path("/tmp")}
    for path, local in mounts.items():
        if (local and path != Path("/") and not _under(path, protected)
                and scope.permits(path) and not _under(path, scope.temp)):
            yield path


def discover(registered_paths=(), *, roots=None, home=None, timeout=120, clock=time.monotonic,
             now=None, mounts=None, max_dirs=250000, environ=None, hardlinks=None, agent_only=False, progress=None):
    """Inspect local metadata within a shared time budget; explicit roots support scoped scans."""
    start = clock()
    deadline = start + max(0, timeout)
    if environ is None:
        environ = os.environ if home is None else {}
    home = _path(home or Path.home())
    explicit = None if roots is None else tuple(_path(p) for p in roots)
    registered = {_path(p) for p in registered_paths}
    try:
        mounts = _mounts() if mounts is None else {_path(p): bool(v) for p, v in mounts.items()}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"items": [], "partial": True, "errors": [f"Не удалось подтвердить локальные тома: {exc}"], "roots": []}
    temp = ([Path("/private/tmp"), Path("/private/var/tmp")] if sys.platform == "darwin"
            else [Path("/tmp"), Path("/var/tmp")])
    configured = environ.get("TMPDIR")
    if configured and os.path.isabs(configured):
        if sys.platform == "darwin" and configured.startswith("/var/folders/"):
            configured = "/private" + configured
        candidate = _path(configured)
        if candidate not in (home, *home.parents, Path("/private")) and str(candidate) not in SYSTEM:
            temp.append(candidate)
    scope = _Scope(home, mounts, explicit, temp)
    scan = _Discovery(scope, registered, deadline, clock, now if now is not None else time.time(), max_dirs, environ, agent_only=agent_only, progress=progress)
    scan.caches()
    quick = [p for p, _ in scan.agent_roots]
    if agent_only:
        wide = []
    elif explicit is None:
        quick.extend([*temp, home / "worktrees", home / "Avito/worktrees"])
        wide = [home, *_volume_roots(mounts, scope), Path("/usr/local/src"), Path("/")]
    else:
        quick.extend(explicit)
        wide = list(explicit)
    if not agent_only:
        quick.extend(sorted(registered))
    scanned = scan.explore(quick, start + timeout * 0.25, 8)
    if not scanned:
        scan.limit("Не все приоритетные каталоги пройдены в отведённое время")
    if wide and not scan.explore(wide, start + timeout * 0.48, 12, scan_sources=True):
        scan.limit("Широкий поиск остановлен по лимиту времени или числа каталогов")

    scan.check_repositories(min(deadline, clock() + timeout * 0.18))
    scan.report("duplicates")
    duplicates = scan.compare_files(min(deadline, clock() + timeout * 0.15))
    paths = sorted(scan.rows, key=lambda p: (len(p.parts), str(p)))
    measured = set()
    counted_links = set()
    scan.report("measure", done=0, total=len(paths))
    for index, path in enumerate(paths):
        row = scan.rows[path]
        parent = next((p for p in path.parents if p in measured), None)
        current = clock()
        remaining = max(0, deadline - current)
        item_deadline = min(deadline, current + max(0.35, 2 * remaining / (len(paths) - index)))
        links = {}
        if remaining:
            size, counted, modified, complete = _measure(scope, path, clock, item_deadline, registered,
                                                        counted_links, parent is None, links)
        else:
            size, counted, modified, complete = 0, 0, 0, False
        modified = max(modified, scan.git_activity.get(path, 0))
        row.update(bytes_allocated=size, counted_bytes=counted, size_complete=complete)
        if parent:
            row["included_in"] = str(parent)
        if modified:
            row["last_modified"] = datetime.fromtimestamp(modified, timezone.utc).isoformat()
        row["recommendation"], row["reason"] = _recommend(row, path, scan.now, modified, item_deadline)
        if hardlinks is not None and links and row["recommendation"] == "candidate":
            hardlinks[str(path)] = links
        measured.add(path)
        scan.report("measure", done=index + 1, total=len(paths))
    if scan.depth_skips:
        scan.limit(f"На заданной глубине остались вложенные каталоги: {scan.depth_skips}")
    partial = bool(scan.limits) or scan.partial or any(not row["size_complete"] for row in scan.rows.values())
    return {"items": list(scan.rows.values()), "duplicate_files": duplicates,
            "partial": partial, "errors": scan.limits + scan.errors,
            "roots": list(dict.fromkeys(scan.active_roots)), "directories_checked": len(scan.visited),
            "max_search_depth": 8 if agent_only else 12}
