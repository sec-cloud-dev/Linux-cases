#!/usr/bin/python3
import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('--config', default='/etc/lifecycle-lab/worker.yaml')
parser.add_argument('--check', action='store_true')
args = parser.parse_args()
stop = False
reload_pending = False
wake = threading.Event()
log_handle = None

def on_stop(signum, frame):
    global stop
    stop = True
    wake.set()

def on_reload(signum, frame):
    global reload_pending
    reload_pending = True
    wake.set()

def load_config():
    config = json.loads(Path(args.config).read_text())
    if not 1 <= float(config['interval']) <= 3600:
        raise ValueError('interval must be 1..3600')
    if not Path(config['report']).is_absolute():
        raise ValueError('report must be absolute')
    return config

def reopen(config):
    global log_handle
    new = None
    if config.get('log_file'):
        new = open(config['log_file'], 'a', buffering=1)
    if log_handle:
        log_handle.close()
    log_handle = new

def emit(message, error=False):
    line = f'{datetime.now(timezone.utc).isoformat()} pid={os.getpid()} {message}'
    print(line, file=sys.stderr if error else sys.stdout, flush=True)
    if log_handle:
        print(line, file=log_handle, flush=True)

def check(config):
    token = uuid.uuid4().hex
    try:
        with open(config['report'], 'rb') as report:
            report.seek(0, 2)
            size = report.tell()
            report.seek(max(0, size - 1024))
            report.read(1024)
        result = subprocess.run(
            ['/usr/bin/psql', '-X', '-v', 'ON_ERROR_STOP=1', '-At',
             '-c', 'SELECT count(*) FROM public.scan_results;'],
            capture_output=True, text=True, timeout=5, check=True)
        emit(f'check={token} OK rows={int(result.stdout.strip())} report_bytes={size}')
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        emit(f'check={token} ERROR {error}', error=True)
        return 1

signal.signal(signal.SIGTERM, on_stop)
signal.signal(signal.SIGINT, on_stop)
signal.signal(signal.SIGHUP, on_reload)
config = load_config()
reopen(config)
if args.check:
    sys.exit(check(config))
child = subprocess.Popen(['/usr/bin/sleep', 'infinity'])
emit(f'START child={child.pid} interval={config["interval"]}')
try:
    while not stop:
        check(config)
        wake.wait(float(config['interval']))
        wake.clear()
        if reload_pending and not stop:
            reload_pending = False
            try:
                new_config = load_config()
                reopen(new_config)
                config = new_config
                emit(f'RELOAD interval={config["interval"]}')
            except (OSError, ValueError) as error:
                emit(f'RELOAD_ERROR {error}', error=True)
finally:
    child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
    emit('STOP')
    if log_handle:
        log_handle.close()
