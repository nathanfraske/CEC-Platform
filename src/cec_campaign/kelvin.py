"""Finite parallel transport for the existing exact Kelvin shard receiver.

Every native call gets its own killable sub-ten-second process. This module
does not decide physical outcomes: the existing fresh full-denominator join
receives every leg and the independent legacy observation. Nothing partial
is accepted and no geometry/native object is shared between processes.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from cec_pipeline.legacy import ROOT, bootstrap
from .identity import require, digest, observation_code_identity, inspection

bootstrap()

WORKERS = 2
PAIR_SECONDS = 45.0
NATIVE_SECONDS = 9.1
PROCESS_SECONDS = 9.7


def _call(stage, source, board_hint, output, deadline, extra=()):
    remaining = deadline - time.monotonic()
    require(remaining > 0.7, "kelvin_pair_checklist_deadline")
    lease = min(PROCESS_SECONDS, remaining)
    if Path(output).is_file():
        import cec_force_current as force
        import cec_force_sense_shards as shards
        prior=json.loads(Path(output).read_text())
        live_family=force._family(source,board_hint);live_code=force._code_identity()
        stable=(prior.get('source')==str(Path(source).resolve())
                and prior.get('source_family_before')==live_family and prior.get('source_family_after')==live_family
                and prior.get('code_before')==live_code and prior.get('code_after')==live_code)
        if stable:
            if stage=='assemble':
                require(prior.get('complete')is True and prior.get('identity_stable')is True
                    and prior.get('stop')is None
                    and prior.get('sharded_replay',{}).get('full_exact_coverage_join')is True,
                    'cached_kelvin_constituent_join_incomplete')
            else:
                selector=('manifest',)if stage=='manifest'else('legacy',)if stage=='legacy'else('leg',str(extra[3]),str(extra[5]))
                reference=prior if stage=='manifest'else json.loads(Path(extra[1]).read_text())
                shards._require(prior,reference,selector)
            return prior
    command = [sys.executable, str(ROOT / "scripts/cec_force_sense_shards.py"),
               stage, "--source", str(source), "--board-hint", board_hint,
               "--out", str(output), "--timeout-s", str(min(NATIVE_SECONDS, lease - 0.6)),
               *map(str, extra)]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=lease)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"kelvin_constituent_timeout:{output.name}") from exc
    require(result.returncode == 0,
            f"kelvin_constituent_failed:{output.name}:" + result.stderr[-1500:])
    require(output.is_file() and output.stat().st_size <= 64 * 1024**2,
            f"kelvin_constituent_output_missing_or_oversized:{output.name}")
    report = json.loads(output.read_text())
    if stage == "assemble":
        require(report.get("complete") is True and report.get("identity_stable") is True
                and report.get("stop") is None
                and report.get("sharded_replay", {}).get("full_exact_coverage_join") is True,
                f"kelvin_full_coverage_join_incomplete:{output.name}")
    else:
        # The independent join repeats these source/family/epoch checks.
        import cec_force_sense_shards as shards
        selector = ("manifest",) if stage == "manifest" else ("legacy",) if stage == "legacy" else (
            "leg", str(extra[3]), str(extra[5]))
        shards._require(report, report, selector)
    require(time.monotonic() <= deadline, "kelvin_pair_checklist_deadline")
    return report


def replay_pair(source, candidate, *, board_hint, evidence_dir=None, source_cache=None):
    """Two native workers total, one finite pair lease, no whole-board retry.

    Worker files are retained with the gate when a directory is supplied.
    Only the independent assembler can upgrade shards into a complete replay.
    Its returned failed/unknown physical cuts remain failed/unknown.
    """
    if evidence_dir is None:
        with tempfile.TemporaryDirectory(prefix="cec-kelvin-pair-") as temporary:
            return _replay_pair(source, candidate, board_hint, Path(temporary),source_cache)
    directory = Path(evidence_dir)
    # A killed finite coordinator can resume its already-completed native
    # constituents. Every constituent is checked against its current full
    # family, code, selector and complete denominator before reuse.
    directory.mkdir(parents=True, exist_ok=source_cache is not None)
    return _replay_pair(source, candidate, board_hint, directory,source_cache)


def _replay_pair(source, candidate, board_hint, directory,source_cache=None):
    import cec_force_sense_shards as shards
    import cec_force_sense_evidence as evidence

    started = time.monotonic()
    deadline = started + PAIR_SECONDS
    paths = [Path(source).resolve(strict=True), Path(candidate).resolve(strict=True)]
    cached=None;cache_path=None;cache_meta=None
    if source_cache is not None:
        import cec_force_current as force
        from .authority import environment_identity
        identity=dict(source=str(paths[0]),source_family=force._family(paths[0],board_hint),
                      board_hint=board_hint,code=force._code_identity(),
                      observation_code=observation_code_identity(),environment=environment_identity())
        key=digest(identity);cache_path=Path(source_cache)/(key+'.json')
        cache_meta=cache_path.with_suffix('.receipt.json')
        if cache_path.is_file()and cache_meta.is_file():
            receipt=json.loads(cache_meta.read_text())
            require(receipt.get('identity')==identity and receipt.get('sha256')==inspection.sha(cache_path),
                    'cached_kelvin_source_evidence_changed')
            cached=json.loads(cache_path.read_text())
            require(cached.get('complete')is True and cached.get('identity_stable')is True
                    and cached.get('stop')is None
                    and cached.get('sharded_replay',{}).get('full_exact_coverage_join')is True
                    and cached.get('source_family_before')==identity['source_family']
                    and cached.get('source_family_after')==identity['source_family']
                    and cached.get('code_before')==identity['code']and cached.get('code_after')==identity['code'],
                    'complete_exact_cached_kelvin_source_join_required')
            cached=dict(cached,source_observation_reused=True)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        def batch(requests):
            pending = [pool.submit(_call, *request) for request in requests]
            try:
                return [future.result() for future in pending]
            finally:
                for future in pending:
                    future.cancel()

        manifests = [directory / f"{side}-manifest.json" for side in ("source", "candidate")]
        indices=[1]if cached is not None else[0,1]
        prepared = batch([("manifest", paths[index], board_hint, manifests[index], deadline)for index in indices])
        requests, leg_files, legacy_files = [], {}, {}
        for index,report in zip(indices,prepared):
            path=paths[index];manifest=manifests[index]
            shards._require(report, report, ("manifest",))
            legs = report["shard_inventory"]["legs"]
            require(type(legs) is list and len(legs) <= 2 * evidence.MAX_INPUTS,
                    "bounded_full_kelvin_manifest_required")
            files = []
            for ordinal, leg in enumerate(legs):
                output = directory / f"{index}-leg-{ordinal:03d}.json"
                files.append(output)
                requests.append(("leg", path, board_hint, output, deadline,
                                 ("--manifest", manifest, "--input-ref", leg["input_ref"],
                                  "--leg", leg["leg"])))
            leg_files[index]=files
            legacy = directory / f"{index}-legacy.json"
            legacy_files[index]=legacy
            requests.append(("legacy", path, board_hint, legacy, deadline,
                             ("--manifest", manifest)))
        batch(requests)
        joins = []
        for index in indices:
            path=paths[index]
            extra = ["--manifest", manifests[index], "--legacy-report", legacy_files[index]]
            for leg in leg_files[index]:
                extra.extend(("--leg-report", leg))
            joins.append(("assemble", path, board_hint, directory / f"{index}-joined.json",
                          deadline, extra))
        result = batch(joins)
        if cached is not None:result=[cached,*result]
        elif cache_path is not None:
            cache_path.parent.mkdir(parents=True,exist_ok=True)
            # Full source joins only. Partial source shards never enter this
            # immutable cache and no candidate evidence is cached as source.
            data=json.dumps(result[0],sort_keys=True,allow_nan=False)
            temporary=cache_path.with_suffix('.'+str(os.getpid())+'.tmp')
            temporary.write_text(data);os.replace(temporary,cache_path)
            meta=dict(identity=identity,sha256=inspection.sha(cache_path))
            temporary=cache_meta.with_suffix('.'+str(os.getpid())+'.tmp')
            temporary.write_text(json.dumps(meta,sort_keys=True));os.replace(temporary,cache_meta)
    require(time.monotonic() <= deadline, "kelvin_pair_checklist_deadline")
    return result
