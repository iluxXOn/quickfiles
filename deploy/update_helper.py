#!/usr/bin/env python3
"""quickfiles: проверка и установка обновлений с GitHub по кнопке на сайте.

Работает на самом сервере от root (не в контейнере). ./install.sh копирует этот файл в
/usr/local/libexec/quickfiles-update и включает quickfiles-update.path: systemd запускает
проверку, когда сайт создаёт файл data/update-check, и обновление — когда data/update-run.

Сайт не может передать сюда ничего, кроме самого факта запроса: содержимое файлов-запросов
не читается, команды и адреса не берутся из папки data/. Обновление — это всегда
`git merge --ff-only` из того же репозитория, откуда сервер был установлен, и
`docker compose up -d --build`. Сайту не нужен доступ к Docker.

Результат пишется в update-status/status.json. Эта папка принадлежит root и видна
контейнеру сайта только для чтения.

Вручную:  /usr/local/libexec/quickfiles-update /opt/quickfiles check|run
          (status — записать текущую версию как установленную; это делает ./install.sh)
Журнал:   journalctl -u quickfiles-update
"""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HELPER_COPY = Path("/usr/local/libexec/quickfiles-update")
LOG_LINES = 80
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=20", "LC_ALL": "C"}


class Fail(Exception):
    """Ошибка для сайта: code — что случилось (сайт переводит), detail — подробности."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.detail = detail


class Helper:
    def __init__(self, project: Path):
        self.dir = project
        self.status_dir = project / "update-status"
        self.data_dir = project / "data"
        self.status = {}
        try:
            self.status = json.loads((self.status_dir / "status.json").read_text())
        except (OSError, ValueError):
            pass

    # ------------------------------------------------------------ вывод --

    def write(self, **fields) -> None:
        self.status.update(fields, version=1, time=int(time.time()))
        self.status_dir.mkdir(mode=0o755, exist_ok=True)
        tmp = self.status_dir / ".status.json.tmp"
        tmp.write_text(json.dumps(self.status, ensure_ascii=False, indent=1))
        os.chmod(tmp, 0o644)
        os.replace(tmp, self.status_dir / "status.json")

    def log(self, text: str, reset: bool = False) -> None:
        path = self.status_dir / "update.log"
        with open(path, "w" if reset else "a", encoding="utf-8") as f:
            f.write(text if text.endswith("\n") or not text else text + "\n")
        os.chmod(path, 0o644)
        sys.stdout.write(text if text.endswith("\n") else text + "\n")

    def log_tail(self) -> str:
        try:
            lines = (self.status_dir / "update.log").read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        return "\n".join(lines[-LOG_LINES:])

    # ------------------------------------------------------------- git --

    def git(self, *args, timeout: int = 120) -> str:
        cmd = ["git", "-c", f"safe.directory={self.dir}", "-C", str(self.dir), *args]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, **GIT_ENV})
        if r.returncode != 0:
            raise subprocess.CalledProcessError(r.returncode, cmd, r.stdout, r.stderr)
        return r.stdout.strip()

    def commit_info(self, ref: str) -> dict:
        h, ts, subject = self.git("log", "-1", "--format=%H%x1f%ct%x1f%s", ref).split("\x1f", 2)
        return {"commit": h, "date": int(ts), "subject": subject}

    def check_safe(self) -> None:
        """root запускает git и docker в папке проекта — она не должна быть доступна на запись другим."""
        for p in (self.dir, self.dir / ".git"):
            st = p.stat()
            if st.st_uid != 0 or st.st_mode & 0o022:
                raise Fail("unsafe_owner", f"{p} must be owned by root and not writable by others")

    # ---------------------------------------------------------- действия --

    def current(self) -> None:
        self.check_safe()
        branch = self.git("rev-parse", "--abbrev-ref", "HEAD")
        self.write(current=self.commit_info("HEAD"), branch=branch)

    def check(self) -> int:
        """Скачать сведения о новых версиях. Возвращает, на сколько коммитов сервер отстал."""
        self.write(state="checking", started=int(time.time()), error=None, detail=None)
        self.current()
        try:
            upstream = self.git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        except subprocess.CalledProcessError:
            raise Fail("no_upstream", f"branch {self.status.get('branch')} does not track a remote branch")
        remote = upstream.split("/", 1)[0]
        self.log(f"$ git fetch {remote}", reset=True)
        try:
            self.git("fetch", "--quiet", "--prune", remote, timeout=180)
        except subprocess.CalledProcessError as e:
            raise Fail("fetch_failed", (e.stderr or "").strip()[-2000:])
        except subprocess.TimeoutExpired:
            raise Fail("fetch_failed", "git fetch timed out")
        behind = int(self.git("rev-list", "--count", "HEAD..@{u}"))
        ahead = int(self.git("rev-list", "--count", "@{u}..HEAD"))
        changes = []
        if behind:
            for line in self.git("log", "-n", "40", "--format=%h%x1f%ct%x1f%s", "HEAD..@{u}").splitlines():
                h, ts, subject = line.split("\x1f", 2)
                changes.append({"commit": h, "date": int(ts), "subject": subject})
        # код мог быть скачан, а сборка — упасть: тогда сайт работает на прежней версии
        deployed = self.status.get("deployed")
        pending = bool(deployed) and deployed != self.status["current"]["commit"]
        self.write(state="checked", upstream=upstream, latest=self.commit_info("@{u}"), behind=behind,
                   ahead=ahead, changes=changes, pending_deploy=pending, checked=int(time.time()))
        return behind

    def run(self) -> None:
        behind = self.check()
        if not behind and not self.status.get("pending_deploy"):
            self.write(state="uptodate", finished=int(time.time()))
            return
        old = self.status.get("deployed") or self.status["current"]["commit"]
        if behind:
            if self.status.get("ahead"):
                raise Fail("diverged", "the server has commits that are not on GitHub; update it by hand")
            dirty = self.git("status", "--porcelain", "--untracked-files=no")
            if dirty:
                raise Fail("local_changes", dirty[:2000])
            self.log(f"$ git merge --ff-only {self.status['upstream']}", reset=True)
            self.write(state="updating", step="pull", log=self.log_tail(), previous=self.status["current"])
            try:
                self.log(self.git("merge", "--ff-only", "@{u}"))
            except subprocess.CalledProcessError as e:
                self.log(e.stdout + e.stderr)
                raise Fail("pull_failed", (e.stderr or "").strip()[-2000:])
            self.current()
        else:
            self.log("the code is already downloaded, building it again", reset=True)
        self.write(state="updating", step="build", log=self.log_tail())
        self.deploy()
        self.refresh_helper()
        self.write(state="done", step=None, finished=int(time.time()), behind=0, changes=[],
                   deployed=self.status["current"]["commit"], pending_deploy=False,
                   updated_from=old, log=self.log_tail())

    def deploy(self) -> None:
        """Пересобрать и перезапустить контейнеры. Сайт при этом недоступен около минуты."""
        cmd = ["docker", "compose", "up", "-d", "--build", "--remove-orphans"]
        self.log("$ " + " ".join(cmd))
        last = 0.0
        with subprocess.Popen(cmd, cwd=self.dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              env={**os.environ, "LC_ALL": "C"}) as p:
            for line in p.stdout:
                self.log(line.rstrip("\n"))
                if time.time() - last > 3:
                    last = time.time()
                    self.write(log=self.log_tail())
            code = p.wait()
        if code != 0:
            raise Fail("build_failed", f"docker compose exited with code {code}")
        subprocess.run(["docker", "image", "prune", "-f"], capture_output=True, timeout=300)  # старые образы

    def refresh_helper(self) -> None:
        """Новая версия этого файла начнёт работать со следующего запуска."""
        src = self.dir / "deploy" / "update_helper.py"
        if HELPER_COPY.parent.is_dir() and src.is_file() and (
                not HELPER_COPY.exists() or src.read_bytes() != HELPER_COPY.read_bytes()):
            tmp = HELPER_COPY.with_name(HELPER_COPY.name + ".new")
            shutil.copyfile(src, tmp)
            os.chmod(tmp, 0o755)
            os.replace(tmp, HELPER_COPY)
            self.log("helper updated")


def take_request(data_dir: Path):
    """Какой запрос оставил сайт: run важнее check. Файлы-запросы удаляются, не читаясь."""
    action = None
    for name, act in (("update-check", "check"), ("update-run", "run")):
        p = data_dir / name
        if os.path.lexists(p):
            action = act
            try:
                p.unlink()   # удаляется сама ссылка, если это симлинк
            except IsADirectoryError:
                shutil.rmtree(p, ignore_errors=True)
            except OSError:
                pass
    return action


def main(argv) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    project = Path(argv[1]).resolve()
    helper = Helper(project)
    action = argv[2] if len(argv) > 2 else None
    if action not in (None, "check", "run", "status"):
        print("action must be check, run or status")
        return 2
    lock_path = Path("/run/quickfiles-update.lock") if os.geteuid() == 0 else project / "update-status" / ".lock"
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another update is running")
            return 0
        if action is None:
            action = take_request(helper.data_dir)
            if action is None:
                return 0
        try:
            if action == "status":
                # ./install.sh: записать текущую версию — install.sh сразу же её и запускает
                helper.current()
                helper.write(state=helper.status.get("state") or "idle",
                             deployed=helper.status["current"]["commit"], pending_deploy=False)
            elif action == "check":
                helper.check()
            else:
                helper.run()
        except Fail as e:
            helper.log(f"ERROR {e.code}: {e.detail}")
            helper.write(state="error", error=e.code, detail=e.detail, step=None,
                         finished=int(time.time()), log=helper.log_tail())
            return 1
        except Exception as e:  # noqa: BLE001 — сайт должен увидеть, что что-то пошло не так
            helper.log(f"ERROR: {e!r}")
            helper.write(state="error", error="internal", detail=repr(e)[:2000], step=None,
                         finished=int(time.time()), log=helper.log_tail())
            raise
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
