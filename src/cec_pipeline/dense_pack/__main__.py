"""Frontier placement workbench: explicit policies, authentic geometry, no release side effects."""
import argparse,json
from pathlib import Path
from .workbench import observe,compare,profile
from .frontier import templates,materialize
from .relationships import extract_native,evaluate_relationships
def main():
    ap=argparse.ArgumentParser(description=__doc__);sub=ap.add_subparsers(dest='cmd',required=True)
    for cmd in ('observe','profile','compare','relationships','templates','apply'):
        p=sub.add_parser(cmd);p.add_argument('first');p.add_argument('second');p.add_argument('--out')
        if cmd=='apply':p.add_argument('--directory',required=True)
        if cmd=='profile':p.add_argument('--children')
    p=sub.add_parser('rank');p.add_argument('first');p.add_argument('--out')
    a=ap.parse_args();load=lambda f:json.loads(Path(f).read_text())
    if a.cmd=='rank':
        from .selection import rank
        res=rank(load(a.first))
    elif a.cmd=='observe':res=observe(a.first,a.second)
    elif a.cmd=='profile':res=profile(a.first,a.second,a.children)
    elif a.cmd=='compare':res=compare(load(a.first),load(a.second))
    elif a.cmd=='templates':res=templates(a.first,load(a.second))
    elif a.cmd=='relationships':res=evaluate_relationships(extract_native(a.first),load(a.second))
    else:res=materialize(a.first,a.directory,load(a.second))
    msg=json.dumps(res,indent=2,allow_nan=False)+'\n'
    if a.out:Path(a.out).write_text(msg)
    else:print(msg,end='')
if __name__=='__main__':main()
