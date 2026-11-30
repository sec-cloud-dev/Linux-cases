import json
import subprocess
data = json.loads(subprocess.check_output(['nft', '-j', 'list', 'ruleset']))
for item in data['nftables']:
    c = item.get('chain', {})
    if c.get('hook') not in ('input', 'output') or c.get('family') not in ('ip', 'inet'):
        continue
    args = [c['family'], c['table'], c['name']]
    current = subprocess.check_output(['nft', 'list', 'chain', *args], text=True)
    if 'lifecycle-rsyslog-5514' not in current:
        match = ('ip saddr 10.0.0.5 ip daddr 10.0.0.10 tcp dport 5514 ct state new,established'
                 if c['hook'] == 'input' else
                 'ip saddr 10.0.0.10 ip daddr 10.0.0.5 tcp sport 5514 ct state established')
        rule = ('insert rule ' + ' '.join(args) + ' ' + match +
                ' accept comment "lifecycle-rsyslog-5514"\n')
        subprocess.run(['nft', '-f', '-'], input=rule, text=True, check=True)
