#!/usr/bin/python3
import json, os, subprocess, time
def emit(event):
    print('LIFECYCLE_CHECK ' + json.dumps({'event':event,'invocation':os.getenv('INVOCATION_ID'),
          'mono_ns':time.monotonic_ns(),'wall_ns':time.time_ns()}), flush=True)
emit('start')
delay_file='/etc/lifecycle-lab/check-delay-seconds'
try:
    with open(delay_file) as f: delay=float(f.read().strip())
except FileNotFoundError:
    delay=0
assert 0 <= delay <= 30
time.sleep(delay)
result=subprocess.run(['/usr/bin/python3','/opt/lifecycle-lab/worker.py','--check',
                       '--config','/etc/lifecycle-lab/worker.yaml'],timeout=20)
emit('end' if result.returncode == 0 else 'failure')
raise SystemExit(result.returncode)
