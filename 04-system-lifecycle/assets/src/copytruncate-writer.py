import os
import time
with open('/var/lib/lifecycle-lab/copytruncate.log', 'a', buffering=1) as f:
    for n in range(1000):
        f.write(f'{time.time_ns()} line={n} fd={f.fileno()}\n')
        time.sleep(0.02)
