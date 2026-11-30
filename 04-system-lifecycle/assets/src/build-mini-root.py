import os
from pathlib import Path
import re
import shutil
import subprocess

root = Path('/srv/lifecycle-root')
for d in ('bin', 'usr/bin', 'app', 'data', 'tmp'):
    (root / d).mkdir(parents=True, exist_ok=True)
os.chmod(root / 'tmp', 0o1777)
files = set()
for name, dst in [('sh', '/bin/sh'), ('cat', '/bin/cat'), ('sleep', '/bin/sleep'),
                  ('uname', '/bin/uname'), ('date', '/bin/date')]:
    src = shutil.which(name)
    if not src:
        raise SystemExit(f'missing program: {name}')
    target = root / dst.lstrip('/')
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, target, follow_symlinks=True)
    files.add(dst)
    result = subprocess.run(['ldd', src], text=True, capture_output=True, check=True)
    for dep in re.findall(r'(/[^\s()]+)', result.stdout):
        source = Path(dep)
        if not source.is_file():
            continue
        target = root / dep.lstrip('/')
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target, follow_symlinks=True)
        files.add(dep)
(root / 'data/marker').write_text('marker from /srv/lifecycle-root/data/marker\n')
(root / 'app/mini.sh').write_text('''#!/bin/sh
set -eu
trap 'printf "mini stopping pid=%s\\n" "$$"; exit 0' TERM INT
printf 'mini pid=%s parent=%s kernel=%s marker=' "$$" "$PPID" "$(/bin/uname -r)"
/bin/cat /data/marker
while :; do
    printf 'mini pid=%s time=%s\\n' "$$" "$(/bin/date -u +%FT%TZ)"
    /bin/sleep 2 &
    wait "$!" || true
done
''')
os.chmod(root / 'app/mini.sh', 0o755)
print('\n'.join(sorted(files)))
