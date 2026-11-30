#!/usr/bin/python3
import os, sys, time
wall = time.monotonic()
cpu = time.process_time()
deadline = wall + float(sys.argv[1])
while time.monotonic() < deadline:
    sum(x*x for x in range(1000))
print(f'pid={os.getpid()} nice={os.nice(0)} wall={time.monotonic()-wall:.2f} cpu={time.process_time()-cpu:.2f}', flush=True)
