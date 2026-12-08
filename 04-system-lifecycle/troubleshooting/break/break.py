#!/usr/bin/env python3
"""Blind failure drill for the authorized Block 4 lab VM."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

STATE = Path("/root/Block4/break/.run")
TIMER = "scanner-check.timer"
WORKER = "scanner-worker.service"
METRICS = "scanner-metrics.service"
BACKUP = "db-backup.service"
SENDER_SERVICE = "rsyslog.service"
RECEIVER_SERVICE = "lifecycle-log-receiver.service"
REPORT = Path("/srv/scanner/reports/scanner.log")
LOCAL = Path("/srv/scanner/logs/worker.log")
REMOTE = Path("/var/lib/lifecycle-lab/receiver/worker-remote.log")
SENDER = Path("/etc/rsyslog.d/40-lifecycle.conf")
RECEIVER = Path("/etc/lifecycle-lab/receiver.conf")
IDENT = Path("/etc/postgresql/16/main/pg_ident.conf")
SENDER_TO = 'target="10.0.0.10" port="5514" protocol="tcp"'
FILTER = '$fromhost-ip == "10.0.0.5"'
PEER = "lifecycle_map scanner-svc lifecycle_reader"
FILE_INPUT = f'File="{LOCAL}"'
RUNTIME = Path("/run/systemd/system")
TASKS_DROPIN = Path("/run/systemd/system.control") / f"{WORKER}.d/50-TasksMax.conf"

POOLS = {
    "access": ("file-entry", "directory-entry", "file-mask"),
    "postgres": ("table-grant", "login", "peer-map"),
    "resources": ("fd-open", "fd-pipe", "tasks"),
    "metrics": ("marker", "precheck", "exit"),
    "sender": ("wrong-port", "wrong-input", "udp"),
    "receiver": ("source-ip", "tag", "message"),
    "timer": ("long-gap", "wrong-calendar", "one-shot"),
    "backup": ("user", "mount-check", "script-path"),
}
SENDER_EDITS = {
    "wrong-port": (SENDER_TO, SENDER_TO.replace('5514', '5515')),
    "wrong-input": (FILE_INPUT, f'File="{LOCAL}.wrong-source"'),
    "udp": (SENDER_TO, SENDER_TO.replace('"tcp"', '"udp"')),
}
RECEIVER_EDITS = {
    "source-ip": (FILTER, '$fromhost-ip == "10.0.0.6"'),
    "tag": (FILTER, f'{FILTER} and $syslogtag == "lifecycle-batch:"'),
    "message": (FILTER, f'{FILTER} and $msg contains "BLOCK4_MISSING_MARKER"'),
}
TIMER_RULES = {
    "long-gap": "OnBootSec=1min\nOnUnitInactiveSec=12min\n",
    "wrong-calendar": "OnCalendar=*-*-* 07:43:00\n",
    "one-shot": "OnActiveSec=45min\n",
}
METRICS_RULES = {
    "precheck": "ExecStartPre=/usr/bin/test -e /run/lifecycle-metrics-ready\n",
    "exit": "ExecStart=\nExecStart=/usr/bin/false\n",
}
BACKUP_RULES = {
    "user": "User=nobody\n",
    "mount-check": "ExecStartPre=/usr/bin/mountpoint -q /backup/db\n",
    "script-path": "ExecStart=\nExecStart=/usr/bin/test -x /usr/local/bin/db-backup-disabled.sh\n",
}

def run(*args, check=True, **kwargs):
    return subprocess.run(args, text=True, check=check, **kwargs)

def output(*args):
    return run(*args, stdout=subprocess.PIPE).stdout.strip()

def require(condition):
    if not condition:
        raise RuntimeError("The lab did not satisfy a required validation.")

def setting(unit, name):
    return output("systemctl", "show", unit, "-p", name, "--value")

def active(*units):
    for unit in units:
        run("systemctl", "is-active", "--quiet", unit)

def db(sql):
    return output("runuser", "-u", "postgres", "--", "psql", "-XAt",
                  "-v", "ON_ERROR_STOP=1", "-d", "scanner", "-c", sql)

def worker_query():
    return output("runuser", "-u", "scanner-svc", "--", "psql", "-XwAt",
                  "-h", "/var/run/postgresql", "-U", "lifecycle_reader", "-d", "scanner",
                  "-v", "ON_ERROR_STOP=1", "-c", "SELECT count(*) FROM public.scan_results;")

def dropin(unit):
    return RUNTIME / f"{unit}.d/95-blind-drill.conf"

def write_dropin(unit, contents):
    path = dropin(unit)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as file:
        file.write(contents)

def marker():
    with REMOTE.open("rb") as file:
        file.seek(max(0, REMOTE.stat().st_size - 4096))
        found = re.findall(rb"check=([0-9a-f]{32})", file.read())
    return found[-1] if found else None

def delivered(previous=None, wait=0):
    for attempt in range(wait + 1):
        current = marker()
        if current and current != previous:
            with LOCAL.open("rb") as file:
                file.seek(max(0, LOCAL.stat().st_size - 32768))
                if current in file.read():
                    return True
        if attempt < wait:
            time.sleep(1)
    return False

def changed(text, old, new):
    require(text.count(old) == 1)
    return text.replace(old, new, 1)

def check_baseline(fresh=False):
    require(output("hostname", "-s") == "server")
    active(WORKER, METRICS, SENDER_SERVICE, RECEIVER_SERVICE, TIMER, "db-backup.timer")
    require(setting(BACKUP, "ActiveState") == "inactive")
    require(setting(BACKUP, "User") == "backup")
    for path in ("/srv/scanner", "/var/lib/postgresql", "/backup"):
        run("mountpoint", "-q", path)
    for path in (REPORT, LOCAL, REMOTE, SENDER, RECEIVER, IDENT):
        require(path.is_file() and not path.is_symlink())
    require(SENDER.read_text().count(SENDER_TO) == 1)
    require(SENDER.read_text().count(FILE_INPUT) == 1)
    require(RECEIVER.read_text().count(FILTER) == 1)
    require(IDENT.read_text().count(PEER) == 1)
    require(db("SELECT rolcanlogin FROM pg_roles WHERE rolname='lifecycle_reader';") == "t")
    require(db("SELECT count(*) FROM information_schema.role_table_grants WHERE grantee='lifecycle_reader' AND table_schema='public' AND table_name='scan_results' AND privilege_type='SELECT' AND is_grantable='NO';") == "1")
    require(int(worker_query()) > 0)
    run("runuser", "-u", "auditor", "--", "test", "-r", REPORT)
    require(delivered(marker(), wait=20) if fresh else delivered())
    require("OnUnitInactiveUSec=2min " in setting(TIMER, "TimersMonotonic"))
    for unit in (METRICS, BACKUP, TIMER):
        require(not os.path.lexists(dropin(unit)))
    for path in (TASKS_DROPIN, Path("/etc/lifecycle-lab/metrics.fail"),
                 Path(f"{LOCAL}.wrong-source"), Path("/run/lifecycle-metrics-ready"),
                 Path("/usr/local/bin/db-backup-disabled.sh")):
        require(not os.path.lexists(path))
    require(run("mountpoint", "-q", "/backup/db", check=False).returncode == 32)
    pid = int(setting(WORKER, "MainPID"))
    require(pid > 1)
    require(output("prlimit", "--pid", str(pid), "--nofile", "--noheadings", "--output", "SOFT,HARD").split() == ["256", "512"])
    require(setting(WORKER, "TasksMax") == "32")
    require(not output("ip", "netns", "exec", "office1", "ss", "-Hln", "sport", "=", ":5515"))
    return pid

def snapshot(picks, pid):
    STATE.mkdir(mode=0o700)
    for path in (SENDER, RECEIVER, IDENT):
        run("cp", "-a", "--", path, STATE / path.name)
    with (STATE / "acl").open("w") as file:
        run("getfacl", "-p", REPORT.parent, REPORT, stdout=file)
    (STATE / "manifest.json").write_text(json.dumps({"pid": pid, "nonce": secrets.token_hex(16), "picks": picks}))

def restore():
    manifest = json.loads((STATE / "manifest.json").read_text())
    picks = manifest["picks"]
    run("setfacl", f"--restore={STATE / 'acl'}")
    for path in (SENDER, RECEIVER, IDENT):
        run("cp", "-a", "--", STATE / path.name, path)
    if picks["postgres"] == "table-grant":
        db("GRANT SELECT ON TABLE public.scan_results TO lifecycle_reader;")
    if picks["postgres"] == "login":
        db("ALTER ROLE lifecycle_reader LOGIN;")
    require(db("SELECT pg_reload_conf();") == "t")
    for attempt in range(6):
        result = run("runuser", "-u", "scanner-svc", "--", "psql", "-XwAt",
                     "-h", "/var/run/postgresql", "-U", "lifecycle_reader", "-d", "scanner",
                     "-c", "SELECT 1;", check=False, stdout=subprocess.DEVNULL)
        if result.returncode == 0:
            break
        time.sleep(1)
    require(result.returncode == 0)
    for unit in (METRICS, BACKUP, TIMER):
        dropin(unit).unlink(missing_ok=True)
    if picks["metrics"] == "marker":
        Path("/etc/lifecycle-lab/metrics.fail").unlink(missing_ok=True)
    if picks["resources"] == "tasks" and TASKS_DROPIN.exists():
        run("systemctl", "set-property", "--runtime", WORKER, "TasksMax=32")
        TASKS_DROPIN.unlink()
    if picks["resources"].startswith("fd-"):
        pid = int(setting(WORKER, "MainPID"))
        if pid > 1:
            run("prlimit", "--pid", str(pid), "--nofile=256:512")
    run("systemctl", "daemon-reload")
    run("systemctl", "reset-failed", WORKER, METRICS, BACKUP)
    run("systemctl", "start", WORKER)
    run("systemctl", "restart", METRICS, RECEIVER_SERVICE, SENDER_SERVICE, TIMER)
    before = marker()
    require(delivered(before, wait=30))
    check_baseline()
    (STATE / "manifest.json").rename(STATE / "restored.json")

def apply(picks, pid):
    # Restart only the components that own the changed configuration.
    for path, pair in ((SENDER, SENDER_EDITS[picks["sender"]]),
                       (RECEIVER, RECEIVER_EDITS[picks["receiver"]])):
        path.write_text(changed(path.read_text(), *pair))
    validate(SENDER, RECEIVER, full=True)
    run("systemctl", "restart", RECEIVER_SERVICE, SENDER_SERVICE)
    if picks["access"] == "file-entry":
        run("setfacl", "-n", "-m", "u:auditor:---", REPORT)
    elif picks["access"] == "directory-entry":
        run("setfacl", "-n", "-m", "u:auditor:r--", REPORT.parent)
    else:
        run("setfacl", "-m", "m::w-", REPORT)
    if picks["postgres"] == "table-grant":
        db("REVOKE SELECT ON TABLE public.scan_results FROM lifecycle_reader;")
    elif picks["postgres"] == "login":
        db("ALTER ROLE lifecycle_reader NOLOGIN;")
    else:
        IDENT.write_text(changed(IDENT.read_text(), PEER, PEER.replace("scanner-svc", "lifecycle-svc")))
        require(db("SELECT pg_reload_conf();") == "t")
    if picks["resources"] == "tasks":
        run("systemctl", "set-property", "--runtime", WORKER, "TasksMax=2")
    else:
        limit = 3 if picks["resources"] == "fd-open" else 5
        run("prlimit", "--pid", str(pid), f"--nofile={limit}:512")
    if picks["metrics"] == "marker":
        Path("/etc/lifecycle-lab/metrics.fail").touch(exist_ok=False)
    else:
        write_dropin(METRICS, "[Service]\n" + METRICS_RULES[picks["metrics"]])
    write_dropin(TIMER, "[Timer]\nOnUnitInactiveSec=\n" + TIMER_RULES[picks["timer"]])
    write_dropin(BACKUP, "[Service]\n" + BACKUP_RULES[picks["backup"]])
    run("systemctl", "daemon-reload")
    run("systemctl", "restart", TIMER)
    require(run("systemctl", "restart", METRICS, check=False).returncode != 0)
    require(run("systemctl", "start", BACKUP, check=False).returncode != 0)
    active(WORKER, TIMER, SENDER_SERVICE, RECEIVER_SERVICE)
    require(run("runuser", "-u", "auditor", "--", "test", "-r", REPORT, check=False).returncode != 0)

def validate(sender, receiver, full=False):
    run("rsyslogd", "-N1", "-f", receiver)
    run("rsyslogd", "-N1", "-f", "/etc/rsyslog.conf" if full else sender)

def self_test():
    require(len(POOLS) == 8 and all(len(set(choices)) == 3 for choices in POOLS.values()))
    with tempfile.TemporaryDirectory() as work:
        # The installed daemon profile accepts only the real configuration paths.
        # Validate sample files with a temporary copy in syntax-only mode.
        validator = Path(work) / "rsyslogd"
        shutil.copy2(shutil.which("rsyslogd"), validator)
        for a in SENDER_EDITS.values():
            for b in RECEIVER_EDITS.values():
                sender, receiver = Path(work) / "sender.conf", Path(work) / "receiver.conf"
                sender.write_text('global(workDirectory="/var/spool/rsyslog")\n' + changed(SENDER.read_text(), *a))
                receiver.write_text(changed(RECEIVER.read_text(), *b))
                for path in (sender, receiver):
                    result = run(validator, "-N1", "-f", path, check=False,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    require(result.returncode == 0)
    require(set(TIMER_RULES) == set(POOLS["timer"]))
    require(set(BACKUP_RULES) == set(POOLS["backup"]))

class IncompleteRun(RuntimeError):
    pass

def prepare_run():
    """Archive a previous attempt only after acceptance or an operator restore."""
    previous = STATE / "manifest.json"
    if previous.is_file():
        verifier = STATE.parent / "verify.py"
        result = run(sys.executable, verifier, check=False, stdout=subprocess.PIPE,
                     stderr=subprocess.STDOUT, timeout=90)
        if result.returncode != 0:
            failed = [line for line in result.stdout.splitlines()
                      if line.startswith(("FAIL ", "PASS="))]
            details = "\n".join(failed) or result.stdout.strip()
            raise IncompleteRun(
                "Предыдущий прогон ещё не прошёл проверку. "
                "Его файлы и эталон сохранены.\n" + details
            )
    elif STATE.exists() and not (STATE / "restored.json").is_file():
        raise IncompleteRun("Найден незавершённый журнал прогона. Его файлы сохранены.")
    pid = check_baseline(fresh=not previous.is_file())
    archived = None
    if STATE.exists():
        archived = Path(f"{STATE}.{time.time_ns()}")
        STATE.rename(archived)
    return pid, archived

def main():
    parser = argparse.ArgumentParser(description="Слепое упражнение блока 4")
    parser.add_argument("action", choices=("apply", "prepare", "check", "restore", "self-test"))
    args = parser.parse_args()
    require(os.geteuid() == 0 and output("hostname", "-s") == "server")
    if args.action == "check":
        check_baseline(fresh=True)
        print("Эталон проверен. Поломки не внесены.")
        return
    if args.action == "self-test":
        self_test()
        print("Пул проверен: 8 групп, 24 варианта, 9 сочетаний конфигов rsyslog.")
        return
    with open("/run/lock/block4-blind-drill.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action in ("apply", "prepare"):
            pid, archived = prepare_run()
            if args.action == "prepare":
                if archived:
                    print(f"Предыдущий прогон сохранён: {archived}")
                print("Стенд готов к новому прогону. Поломки не внесены.")
                return
            picks = {group: secrets.choice(choices) for group, choices in POOLS.items()}
            snapshot(picks, pid)
        saved_out, saved_err = os.dup(1), os.dup(2)
        try:
            with (STATE / "operator.log").open("a") as diagnostics:
                os.dup2(diagnostics.fileno(), 1)
                os.dup2(diagnostics.fileno(), 2)
                if args.action == "apply":
                    try:
                        apply(picks, pid)
                    except (Exception, KeyboardInterrupt):
                        restore()
                        raise
                else:
                    restore()
        finally:
            os.dup2(saved_out, 1)
            os.dup2(saved_err, 2)
            os.close(saved_out)
            os.close(saved_err)
        if args.action == "apply":
            print("Внесено 8 неисправностей. Часть причин связана.")
            digest = hashlib.sha256((STATE / "manifest.json").read_bytes()).hexdigest()
            print(f"SHA-256 набора: {digest}")
            print("Тикет: на office1 перестали поступать свежие события scanner-worker.")
            print("Проверь также состояние служб, контрольных заданий и бэкапа.")
        else:
            print("Рабочее состояние и доставка восстановлены.")

if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except IncompleteRun as error:
        print(error, file=sys.stderr)
        sys.exit(1)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        print("Не удалось завершить операцию. Сведения для разбора: /root/Block4/break/.run/operator.log", file=sys.stderr)
        sys.exit(1)
