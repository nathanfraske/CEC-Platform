"""Emit explicit per-source-pad resistance-probe plans, never solve or edit CAD.

A common-potential bank can hide a weak individual approach. These normalized
excitations expose that geometry without inventing per-pin operating loads,
ratings, sharing assumptions, acceptance thresholds or a new job framework.
"""
from copy import deepcopy
import argparse
import hashlib
import json
from pathlib import Path

import cec_native_copper_field as field


def make_plans(plan, *, normalized_current_A, authority, result_directory):
    """Return native-identity-bound plans; no defaults and no filesystem writes."""
    parent=field.validate_plan(plan)
    field.positive(normalized_current_A, 'normalized_probe_current_A')
    if type(authority) is not str or not authority.strip():
        raise ValueError('explicit_normalized_probe_authority_required')
    if type(result_directory) is not str or not Path(result_directory).is_absolute():
        raise ValueError('absolute_probe_result_directory_required')
    result={}
    paths=set()
    for electrode in parent['source_electrodes']:
        digest=hashlib.sha256(json.dumps(electrode,sort_keys=True,
            separators=(',',':'),allow_nan=False).encode()).hexdigest()[:20]
        name='probe-'+digest
        output=str(Path(result_directory)/(name+'-result.json'))
        if output in paths or output==parent['output']:
            raise ValueError('distinct_probe_result_paths_required')
        paths.add(output)
        child=deepcopy(parent)
        child.update(source_electrodes=[deepcopy(electrode)],
            approved_current_A=normalized_current_A, output=output,
            current_authority=(f'Normalized {normalized_current_A:g} A resistance probe ONLY; '
                'not a per-pin operating requirement, rating or sharing assumption. '
                f'Parent bank requirement remains {parent["approved_current_A"]:g} A '
                f'under its authority ({parent["current_authority"]}). '
                f'Explicit diagnostic authority: {authority}'))
        result[name]=field.validate_plan(child)
    return result


def main(argv=None):
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('plan',type=Path)
    cli.add_argument('--output-directory',required=True,type=Path)
    cli.add_argument('--normalized-current-A',required=True,type=float)
    cli.add_argument('--authority',required=True)
    args=cli.parse_args(argv)
    raw=args.plan.read_bytes();parent=field.validate_plan(json.loads(raw))
    source=field.process._validate_pin(parent['source'])
    destination=args.output_directory
    plans=make_plans(parent,normalized_current_A=args.normalized_current_A,
        authority=args.authority,result_directory=str(destination))
    import cec_force_current as force
    protected=force._protected_paths(source)|{str(args.plan.resolve()),parent['output']}
    for name,plan in plans.items():
        for path in (destination/(name+'-plan.json'),Path(plan['output'])):
            force._check_output(path,protected,candidate_directory=source.parent)
            if path.exists():raise ValueError('probe_outputs_must_be_new')
    if destination.exists():raise ValueError('probe_plan_directory_must_be_new')
    if args.plan.read_bytes()!=raw or field.process.pin(source)!=parent['source']:
        raise ValueError('source_or_parent_plan_changed_before_probe_generation')
    destination.mkdir(parents=True,exist_ok=False)
    for name,plan in plans.items():
        with (destination/(name+'-plan.json')).open('x') as stream:
            json.dump(plan,stream,indent=2,allow_nan=False);stream.write('\n')
    manifest=dict(parent_source=parent['source'],parent_plan_sha256=hashlib.sha256(raw).hexdigest(),
        normalized_current_A=args.normalized_current_A,authority=args.authority,
        plans={name:dict(pad_uuid=plan['source_electrodes'][0]['uuid'],output=plan['output'])
            for name,plan in plans.items()},
        no_CAD_writes=True,no_solutions_or_qualification=True,
        producer_sha256=field.process._hash(__file__))
    if args.plan.read_bytes()!=raw or field.process.pin(source)!=parent['source']:
        raise ValueError('source_or_parent_plan_changed_during_probe_generation')
    with (destination/'probe-plans.json').open('x') as stream:
        json.dump(manifest,stream,indent=2);stream.write('\n')
    print(json.dumps(dict(plans=len(plans),directory=str(destination),CAD_writes=False)))


if __name__=='__main__':
    main()
