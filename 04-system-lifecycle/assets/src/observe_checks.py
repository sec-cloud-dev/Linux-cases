#!/usr/bin/python3
import datetime, json, pathlib, subprocess, sys, time
since=sys.argv[1]
output=pathlib.Path(sys.argv[2])
deadline=time.monotonic()+660
while time.monotonic()<deadline:
    raw=subprocess.check_output(['journalctl','-u','scanner-check.service','--since',since,'-o','json','--no-pager'],text=True)
    entries={}
    for line in raw.splitlines():
        message=json.loads(line).get('MESSAGE','')
        if not isinstance(message,str) or not message.startswith('LIFECYCLE_CHECK '): continue
        event=json.loads(message.removeprefix('LIFECYCLE_CHECK '))
        entries.setdefault(event['invocation'],{})[event['event']]=event
    runs=[r for r in entries.values() if 'start' in r and 'end' in r]
    runs.sort(key=lambda r:r['start']['mono_ns'])
    if len(runs)>=3:
        runs=runs[:3]
        for run in runs: assert (run['end']['mono_ns']-run['start']['mono_ns'])/1e9 >=30
        gaps=[(b['start']['mono_ns']-a['end']['mono_ns'])/1e9 for a,b in zip(runs,runs[1:])]
        assert all(119 <= gap <=135 for gap in gaps),gaps
        report={'runs':runs,'seconds_after_previous_completion':gaps}
        output.write_text(json.dumps(report,indent=2)+'\n')
        print(json.dumps(report,indent=2))
        raise SystemExit(0)
    time.sleep(1)
raise SystemExit('Three successful timed checks were not observed')
