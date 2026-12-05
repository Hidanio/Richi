"""Move one reviewed directory to the desktop trash while keeping its Git registration recoverable."""
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time

from . import cleanup_claims, cleanup_inspect, cleanup_temp, git_evidence, sanitizer_discovery
from .errors import MemoryError


_MAC_TRASH = """ObjC.import('Foundation');
function run(argv) {
    const url = $.NSURL.fileURLWithPath($(argv[0]));
    if (!$.NSFileManager.defaultManager.trashItemAtURLResultingItemURLError(url, null, null)) {
        throw Error("Не удалось переместить каталог в корзину macOS.");
    }
}"""


def _trash_command(target):
    if sys.platform == "darwin":
        if os.access("/usr/bin/trash", os.X_OK):
            return ["/usr/bin/trash", "-s", str(target)]
        return ["/usr/bin/osascript", "-l", "JavaScript", "-e", _MAC_TRASH, str(target)]
    if sys.platform.startswith("linux"):
        gio = shutil.which("gio", path="/usr/bin:/bin")
        if not gio:
            raise MemoryError("Для системной корзины нужен gio из пакета GLib.")
        return [gio, "trash", "--", str(target)]
    raise MemoryError("Системная корзина доступна на macOS и Linux.")


def _system_trash(command):
    try:
        run = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MemoryError("Не удалось получить ответ от системной корзины: " + str(exc)) from exc
    if run.returncode:
        reason = os.fsdecode(run.stderr).strip()[:500]
        raise MemoryError("Системная корзина не подтвердила перемещение. " + reason)


def _identity(target, parent_fd, directory_id):
    parent = os.fstat(parent_fd)
    root = os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False)
    if (not target.is_absolute() or target.resolve(strict=True) != target
            or not os.path.samestat(parent, target.parent.lstat())
            or not stat.S_ISDIR(root.st_mode) or root.st_uid != os.getuid()
            or [root.st_dev, root.st_ino] != list(directory_id)
            or not os.path.samestat(root, target.lstat())):
        raise MemoryError("Каталог или его владелец изменились. Повторите проверку.")


def _mounts(target):
    try:
        mounts = sanitizer_discovery._mounts()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise MemoryError("Не удалось проверить локальные тома для перемещения в корзину.") from exc
    if (not sanitizer_discovery._Scope(Path.home(), mounts, None, []).permits(target)
            or any(mount.is_relative_to(target) for mount in mounts)):
        raise MemoryError("Для корзины нужен локальный каталог без вложенных точек монтирования.")


def _check_tree(target, parent_fd, kind):
    """Inspect directory names without following links or crossing filesystems."""
    def failed(error):
        raise error

    deadline = time.monotonic() + 30
    device = os.fstat(parent_fd).st_dev
    for folder, dirs, files, fd in os.fwalk(target.name, dir_fd=parent_fd, follow_symlinks=False, onerror=failed):
        if time.monotonic() >= deadline:
            raise MemoryError("Не удалось проверить всё содержимое за отведённое время. Каталог остался на месте.")
        info = os.fstat(fd)
        if info.st_dev != device or info.st_uid != os.getuid():
            raise MemoryError("Внутри находится другой том или каталог другого пользователя.")
        root = folder == target.name
        # The root repository is verified separately. Any nested administration must be reviewed on its own.
        markers = [name for name in dirs + files if name.casefold() == ".git"]
        if markers and (not root or markers != [".git"] or kind == "cache"):
            raise MemoryError("Обнаружен вложенный репозиторий Git. Разберите его отдельно.")
        if root and ".git" in dirs:
            dirs.remove(".git")
        if ({"refs", "objects"}.issubset(dirs) and "HEAD" in files
                or any(re.fullmatch(r"richi-experiment-[a-f0-9]{32}", name) or
                       name.startswith(".richi-cleanup-hold-") for name in dirs)):
            raise MemoryError("Каталог содержит служебные данные Git или файлы эксперимента.")


def _git_registration(target, kind):
    marker = target / ".git"
    if not os.path.lexists(marker):
        if kind in {"worktree", "temporary_repo"}:
            raise MemoryError("Не удалось подтвердить регистрацию Git этого каталога.")
        return None
    if git_evidence.git_path(target, "--show-toplevel") != target:
        raise MemoryError("Не удалось подтвердить корень репозитория Git.")
    common = git_evidence.git_path(target, "--git-common-dir")
    admin = git_evidence.git_path(target, "--absolute-git-dir")
    mode = marker.lstat().st_mode
    linked = (kind == "worktree" and stat.S_ISREG(mode) and admin.parent == common / "worktrees"
              and not common.is_relative_to(target))
    if not linked and (not stat.S_ISDIR(mode) or kind == "worktree" or common != marker or admin != marker):
        raise MemoryError("Git использует внешнюю или неподтверждённую служебную папку.")
    records = cleanup_inspect._git(target, "worktree", "list", "--porcelain", "-z").rstrip(b"\0").split(b"\0\0")
    selected = next((fields for fields in (record.split(b"\0") for record in records)
                     if fields[0] == b"worktree " + os.fsencode(target)), None)
    if not selected or any(field.split(b" ", 1)[0] in (b"locked", b"prunable") for field in selected):
        raise MemoryError("Рабочая копия отсутствует в Git, заблокирована или ожидает очистки регистрации.")
    if linked:
        with cleanup_temp._directory(target) as root_fd, cleanup_temp._directory(admin) as admin_fd:
            cleanup_claims._registration(target, admin, root_fd, admin_fd)
        return common, admin
    if len(records) != 1 or ((admin / "worktrees").exists() and any((admin / "worktrees").iterdir())):
        raise MemoryError("Другие рабочие копии используют этот репозиторий.")
    return None


def move(target, kind, parent_fd, directory_id, *, before_change=None):
    target = Path(target)
    _identity(target, parent_fd, directory_id)
    if any(p.name.casefold() == ".git" or all(os.path.lexists(p / name) for name in ("HEAD", "refs", "objects"))
           for p in (target, *target.parents)):
        raise MemoryError("Каталог входит в служебные данные Git.")
    _mounts(target)
    _check_tree(target, parent_fd, kind)
    linked = _git_registration(target, kind)
    native_command = _trash_command(target)
    guidance = None
    if linked:
        common, admin = linked
        reason = "Richi: рабочая копия перемещена в корзину (" + secrets.token_hex(6) + ")"
        unlock = ["worktree", "unlock", "--", str(target)]
        command = shlex.join(["git", "-C", str(common), *unlock])
        listing = shlex.join(["git", "-c", "core.quotePath=false", "-C", str(common), "worktree", "list", "--porcelain"])
        guidance = (f"Проверьте {listing}. Для пути {target} должна быть указана блокировка «{reason}». "
                    f"Если папка попала в корзину, верните её в {target}. Если исходная копия на месте "
                    "и блокировка совпадает, выполните " + command)
        if before_change:
            before_change(guidance)
        git_evidence._git(common, ["worktree", "lock", "--reason", reason, "--", str(target)])
    try:
        _mounts(target)
        _identity(target, parent_fd, directory_id)
        if not linked and before_change:
            before_change()
        _system_trash(native_command)
        try:
            remaining = os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if [remaining.st_dev, remaining.st_ino] == list(directory_id):
                raise MemoryError("Системная корзина оставила каталог на прежнем месте.")
    except (OSError, RuntimeError, ValueError, MemoryError) as exc:
        if linked:
            try:
                _identity(target, parent_fd, directory_id)
                if (admin / "locked").read_bytes().rstrip(b"\n") != reason.encode("utf-8"):
                    raise ValueError("Регистрация Git изменилась.")
                git_evidence._git(common, unlock)
            except (OSError, RuntimeError, ValueError, MemoryError) as undo:
                raise MemoryError("Проверьте состояние каталога и блокировку Git. " + guidance +
                                  ". " + str(exc) + " " + str(undo)) from exc
        raise
    return guidance
