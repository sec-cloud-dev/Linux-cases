#!/usr/bin/env python3
"""Read-only acceptance checks for the current Block 4 recording."""
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import re
import subprocess
import sys
import time

RUN = Path(__file__).resolve().parent / ".run"
REPORT = Path("/srv/scanner/reports/scanner.log")
LOCAL = Path("/srv/scanner/logs/worker.log")
REMOTE = Path("/var/lib/lifecycle-lab/receiver/worker-remote.log")
BACKUPS = Path("/backup/db")
WORKER = "scanner-worker.service"
TIMER = "scanner-check.timer"
METRICS = "scanner-metrics.service"
SENDER = "rsyslog.service"
RECEIVER = "lifecycle-log-receiver.service"
BACKUP = "db-backup.service"
DROPINS = Path("/run/systemd/system")

def output(*args):
    result = subprocess.run(args, text=True, capture_output=True, timeout=12)
    if result.returncode:
        raise RuntimeError(result.stderr.strip().splitlines()[-1]
                           if result.stderr.strip() else f"{args[0]}: код {result.returncode}")
    return result.stdout.strip()

def need(value, message):
    if not value:
        raise RuntimeError(message)

def setting(unit, name):
    return output("systemctl", "show", unit, "-p", name, "--value")

def active(unit):
    need(setting(unit, "ActiveState") == "active", f"{unit} не активен")

def no_drill_dropin(unit):
    path = DROPINS / f"{unit}.d/95-blind-drill.conf"
    need(not os.path.lexists(path), f"остался учебный drop-in у {unit}")

def same_file(path):
    path = Path(path)
    need(path.read_bytes() == (RUN / path.name).read_bytes(), f"{path} отличается от эталона")

def permissions():
    expected = (RUN / "acl").read_text().strip()
    actual = output("getfacl", "-p", REPORT.parent, REPORT)
    need(actual == expected, "ACL каталога или файла отличается от эталона")
    output("runuser", "-u", "auditor", "--", "ls", "-1", REPORT.parent)
    output("runuser", "-u", "auditor", "--", "head", "-c", "1", REPORT)
    return "ACL совпадает, аудитор видит каталог и читает отчёт"

def postgres():
    same_file("/etc/postgresql/16/main/pg_ident.conf")
    sql = """SELECT current_user, count(*) FROM public.scan_results;
             SELECT NOT has_table_privilege(current_user,'public.scan_results','INSERT')
                AND NOT has_table_privilege(current_user,'public.scan_results','UPDATE')
                AND NOT has_table_privilege(current_user,'public.scan_results','DELETE');"""
    answer = output("runuser", "-u", "scanner-svc", "--", "psql", "-XwAt",
                    "-h", "/var/run/postgresql", "-U", "lifecycle_reader", "-d", "scanner",
                    "-v", "ON_ERROR_STOP=1", "-c", sql).splitlines()
    need(len(answer) == 2 and answer[0].startswith("lifecycle_reader|")
         and int(answer[0].split("|", 1)[1]) > 0 and answer[1] == "t",
         "запрос воркера или права на таблицу отличаются от штатных")
    return f"вход от имени воркера, SELECT, строк: {answer[0].split('|', 1)[1]}"

def resources():
    active(WORKER)
    pid = int(setting(WORKER, "MainPID"))
    need(pid > 1, "у воркера отсутствует MainPID")
    soft, hard = output("prlimit", "--pid", str(pid), "--nofile",
                        "--noheadings", "--output", "SOFT,HARD").split()
    need((soft, hard) == ("256", "512"), f"живой PID {pid}: NOFILE={soft}:{hard}")
    need(setting(WORKER, "TasksMax") == "32", "TasksMax воркера отличается от 32")
    path = Path("/run/systemd/system.control") / f"{WORKER}.d/50-TasksMax.conf"
    need(not os.path.lexists(path), "осталось временное переопределение TasksMax")
    return f"PID {pid}, NOFILE=256:512, TasksMax=32"

def metrics():
    no_drill_dropin(METRICS)
    need(not Path("/etc/lifecycle-lab/metrics.fail").exists(), "остался файл отказа метрик")
    active(METRICS)
    need(setting(METRICS, "Result") == "success", "последний запуск метрик без успеха")
    return "штатный запуск, active, Result=success"

def sender():
    same_file("/etc/rsyslog.d/40-lifecycle.conf")
    active(SENDER)
    sockets = output("ss", "-Htn", "dst", "10.0.0.10")
    need(any("ESTAB" in line and "10.0.0.5:" in line and "10.0.0.10:5514" in line
             for line in sockets.splitlines()), "TCP от 10.0.0.5 до 10.0.0.10:5514 не установлен")
    return "конфиг совпадает, TCP 10.0.0.5 → 10.0.0.10:5514 установлен"

def recent_ids(path, pid, since):
    with path.open("rb") as file:
        file.seek(max(0, path.stat().st_size - 32768))
        lines = file.read().decode(errors="replace").splitlines()
    pattern = re.compile(rf"^(\S+) pid={pid} check=([a-f0-9]{{32}}) OK rows=")
    found = {}
    for line in lines:
        match = pattern.match(line.strip())
        if match:
            timestamp = datetime.fromisoformat(match[1])
            if timestamp >= since:
                found[match[2]] = match[1]
    return found

def receiver(since):
    same_file("/etc/lifecycle-lab/receiver.conf")
    active(RECEIVER)
    listener = output("ip", "netns", "exec", "office1", "ss", "-Hltn", "sport", "=", ":5514")
    need("10.0.0.10:5514" in listener, "приёмник не слушает 10.0.0.10:5514")
    pid = int(setting(WORKER, "MainPID"))
    need(pid > 1, "у воркера отсутствует MainPID")
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        local = recent_ids(LOCAL, pid, since)
        remote = recent_ids(REMOTE, pid, since)
        for token, stamp in reversed(remote.items()):
            if token in local:
                return f"один новый check={token} в обоих файлах, {stamp}"
        time.sleep(1)
    raise RuntimeError("с начала проверки нет общего свежего check= за 25 секунд")

def timer():
    no_drill_dropin(TIMER)
    active(TIMER)
    need(setting(TIMER, "Unit") == "scanner-check.service", "таймер запускает другой юнит")
    rules = setting(TIMER, "TimersMonotonic")
    need("OnBootUSec=1min " in rules and "OnUnitInactiveUSec=2min " in rules
         and not setting(TIMER, "TimersCalendar"), "расписание отличается от штатного")
    need(setting(TIMER, "SubState") == "waiting", "таймер сейчас не ожидает срабатывания")
    return "OnBootSec=1min, OnUnitInactiveSec=2min, waiting"

def backup(started):
    no_drill_dropin(BACKUP)
    active("db-backup.timer")
    need(setting(BACKUP, "User") == "backup", "задание запущено от другого пользователя")
    need("argv[]=/usr/bin/sudo -n /usr/local/bin/db-backup.sh ;" in setting(BACKUP, "ExecStart"),
         "команда запуска бэкапа отличается от штатной")
    need(setting(BACKUP, "Result") == "success" and setting(BACKUP, "ExecMainStatus") == "0",
         "задание бэкапа завершилось ошибкой")
    output("findmnt", "-M", "/backup", "-n")
    logs = output("journalctl", "-u", BACKUP, "--since", f"@{int(started)}", "--no-pager", "-o", "cat")
    for match in reversed(re.findall(r"(?m)^(?:\[db-backup\] )?OK: (/backup/db/[0-9][0-9_.-]+)$", logs)):
        path = Path(match)
        done = path / ".complete"
        if path.parent == BACKUPS and done.is_file() and done.stat().st_mtime >= started:
            return f"новая готовая копия {path.name}/.complete"
    raise RuntimeError("после начала прогона нет успешного запуска юнита с новой копией .complete")

def main():
    if os.geteuid() != 0:
        print("Запусти проверку от root на server.", file=sys.stderr)
        return 2
    if output("hostname", "-s") != "server":
        print("Проверка предназначена для стенда server.", file=sys.stderr)
        return 2
    manifest = RUN / "manifest.json"
    if not manifest.is_file():
        print("Нет активного прогона и его эталона. Сначала нужен break.py apply.", file=sys.stderr)
        return 2
    print(f"SHA-256 набора: {sha256(manifest.read_bytes()).hexdigest()}", flush=True)
    since = datetime.now(timezone.utc)
    checks = [
        ("Права доступа", permissions),
        ("PostgreSQL", postgres),
        ("Ресурсы воркера", resources),
        ("Метрики", metrics),
        ("Отправитель rsyslog", sender),
        ("Таймер проверки", timer),
        ("Бэкап", lambda: backup(manifest.stat().st_mtime)),
        ("Приёмник и доставка", lambda: receiver(since)),
    ]
    failed = 0
    for label, check in checks:
        try:
            print(f"PASS {label} — {check()}", flush=True)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            failed += 1
            print(f"FAIL {label} — {error}", flush=True)
    print(f"PASS={len(checks) - failed} FAIL={failed}", flush=True)
    return 1 if failed else 0

if __name__ == "__main__":
    sys.exit(main())
