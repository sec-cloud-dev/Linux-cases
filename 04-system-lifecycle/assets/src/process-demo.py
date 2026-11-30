#!/usr/bin/python3
import os
import subprocess
import time

child = os.fork()
if child == 0:
    os._exit(23)
time.sleep(1)
subprocess.run(['ps', '-o', 'pid,ppid,stat,cmd', '-p', str(child)], check=True)
reaped, status = os.waitpid(child, 0)
print('waitpid:', reaped, 'exit:', os.waitstatus_to_exitcode(status), flush=True)
assert not os.path.exists(f'/proc/{child}')

read_fd, write_fd = os.pipe()
parent = os.fork()
if parent == 0:
    os.close(read_fd)
    child = os.fork()
    if child == 0:
        os.close(write_fd)
        time.sleep(5)
        print('orphan:', os.getpid(), 'new parent:', os.getppid(), flush=True)
        time.sleep(1)
        os._exit(0)
    os.write(write_fd, str(child).encode())
    os.close(write_fd)
    os._exit(0)
os.close(write_fd)
orphan = int(os.read(read_fd, 64))
os.close(read_fd)
os.waitpid(parent, 0)
time.sleep(1)
subprocess.run(['ps', '-o', 'pid,ppid,stat,cmd', '-p', str(orphan)], check=True)
time.sleep(7)
if os.path.exists(f'/proc/{orphan}/stat'):
    subprocess.run(['ps', '-o', 'pid,ppid,stat,cmd', '-p', str(orphan)])
