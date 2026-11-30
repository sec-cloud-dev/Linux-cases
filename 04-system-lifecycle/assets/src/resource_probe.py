#!/usr/bin/python3
import errno
import json
import mmap
import multiprocessing
import os
import pathlib
import resource
import sys
import threading
import time

def emit(event, **fields):
    print(json.dumps({'event':event,'pid':os.getpid(),'mono_ns':time.monotonic_ns(),**fields}),flush=True)

def group_path():
    for line in pathlib.Path('/proc/self/cgroup').read_text().splitlines():
        if line.startswith('0::'):
            return pathlib.Path('/sys/fs/cgroup'+line[3:])
    raise RuntimeError('cgroups v2 is required')

def values(path):
    return {line.split()[0]:int(line.split()[1]) for line in path.read_text().splitlines()}

def busy(deadline):
    x=1
    while time.monotonic()<deadline:
        for _ in range(2000): x=(x*1664525+1013904223)&0xffffffff

def cpu_test():
    group=group_path()
    before=values(group/'cpu.stat')['usage_usec']
    started=time.monotonic()
    children=[multiprocessing.Process(target=busy,args=(started+20,)) for _ in range(2)]
    for child in children: child.start()
    for child in children:
        child.join(25)
        assert child.exitcode==0,child.exitcode
    elapsed=time.monotonic()-started
    used=(values(group/'cpu.stat')['usage_usec']-before)/1e6
    ratio=used/elapsed
    emit('cpu',elapsed_seconds=elapsed,cpu_seconds=used,one_cpu_fraction=ratio,
         cpu_max=(group/'cpu.max').read_text().strip())
    assert .20<=ratio<=.65,ratio

def fd_test():
    soft,hard=resource.getrlimit(resource.RLIMIT_NOFILE)
    assert (soft,hard)==(64,128),(soft,hard)
    emit('fd_before',soft=soft,hard=hard,limits=pathlib.Path('/proc/self/limits').read_text())
    handles=[]
    try:
        while True: handles.append(os.open('/dev/null',os.O_RDONLY))
    except OSError as error:
        assert error.errno==errno.EMFILE,error
        emit('fd_refused',errno=error.errno,opened=len(handles),soft=soft,hard=hard)
    resource.setrlimit(resource.RLIMIT_NOFILE,(hard,hard))
    extra=os.open('/dev/null',os.O_RDONLY)
    emit('fd_after_explicit_raise',new_fd=extra,soft=resource.getrlimit(resource.RLIMIT_NOFILE)[0],hard=hard)
    os.close(extra)
    for handle in handles: os.close(handle)
    emit('fd_limits_after',limits=pathlib.Path('/proc/self/limits').read_text())
    time.sleep(8)

def tasks_test():
    group=group_path()
    parent=next(p for p in group.parents if p.name=='lifecycle-pids.slice')
    assert int((parent/'pids.max').read_text())==8
    assert int((group.parent/'pids.max').read_text())==16
    threads=[]
    def add():
        event=threading.Event()
        thread=threading.Thread(target=event.wait)
        thread.start()
        threads.append((thread,event))
    try:
        while int((parent/'pids.current').read_text())<8: add()
        time.sleep(.3)
        emit('tasks_full',parent_current=int((parent/'pids.current').read_text()),
             child_current=int((group.parent/'pids.current').read_text()),
             parent_max=(parent/'pids.max').read_text().strip(),
             child_max=(group.parent/'pids.max').read_text().strip())
        refused=False
        try: add()
        except RuntimeError as error:
            refused=True
            emit('tasks_refused',error=str(error),events=values(parent/'pids.events'))
        assert refused,'Creation unexpectedly succeeded'
        thread,event=threads.pop()
        event.set()
        thread.join(2)
        assert not thread.is_alive()
        time.sleep(.5)
        current=int((parent/'pids.current').read_text())
        emit('tasks_one_slot_free_without_retry',current=current)
        assert current==7,current
        add()
        current=int((parent/'pids.current').read_text())
        emit('tasks_retry_succeeded',current=current)
        assert current==8,current
    finally:
        for _,event in threads: event.set()
        for thread,_ in threads: thread.join(2)

def status():
    result={}
    for line in pathlib.Path('/proc/self/status').read_text().splitlines():
        key,_,rest=line.partition(':')
        if key in ('VmSize','VmRSS'): result[key+'_KiB']=int(rest.split()[0])
    result['minor_faults']=resource.getrusage(resource.RUSAGE_SELF).ru_minflt
    return result

def pages_test():
    before=status()
    length=64*1024*1024
    region=mmap.mmap(-1,length,flags=mmap.MAP_PRIVATE|mmap.MAP_ANONYMOUS,
                     prot=mmap.PROT_READ|mmap.PROT_WRITE)
    if hasattr(mmap,'MADV_NOHUGEPAGE'): region.madvise(mmap.MADV_NOHUGEPAGE)
    reserved=status()
    for offset in range(0,length,mmap.PAGESIZE): region[offset]=123
    written=status()
    emit('anonymous_pages',before=before,reserved=reserved,written=written,
         page_bytes=mmap.PAGESIZE,range_bytes=length)
    assert reserved['VmSize_KiB']-before['VmSize_KiB']>=64*1024
    assert reserved['VmRSS_KiB']-before['VmRSS_KiB']<16*1024
    assert written['VmRSS_KiB']-reserved['VmRSS_KiB']>=60*1024
    time.sleep(5)
    region.close()

def oom_test():
    group=group_path()
    assert int((group/'memory.max').read_text())==256*1024*1024
    assert int((group/'memory.swap.max').read_text())==0
    emit('oom_start',group=str(group),memory_max=(group/'memory.max').read_text().strip(),
         swap_max=(group/'memory.swap.max').read_text().strip(),events=values(group/'memory.events'))
    time.sleep(2)
    regions=[]
    for index in range(384):
        region=mmap.mmap(-1,1024*1024,flags=mmap.MAP_PRIVATE|mmap.MAP_ANONYMOUS,
                         prot=mmap.PROT_READ|mmap.PROT_WRITE)
        for offset in range(0,1024*1024,mmap.PAGESIZE): region[offset]=42
        regions.append(region)
        if index%16==0: emit('oom_filling',MiB=index+1)
        time.sleep(.05)
    raise RuntimeError('The bounded memcg OOM did not happen')

mode=sys.argv[1] if len(sys.argv)>1 else 'idle'
emit('probe_start',mode=mode,group=str(group_path()))
if mode=='cpu': cpu_test()
elif mode=='fd': fd_test()
elif mode=='tasks': tasks_test()
elif mode=='pages': pages_test()
elif mode=='oom': oom_test()
elif mode=='idle': time.sleep(10)
else: raise SystemExit('Unknown mode')
emit('probe_success',mode=mode)
