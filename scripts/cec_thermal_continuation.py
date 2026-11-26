"""Bounded typed numerical checkpoints for the unchanged nonlinear field solve.

No native handles, executable sparse objects or pickle payloads cross process
boundaries. Derived masks and CSR coefficients use bounded typed arrays bound
to their exact source/code/physical inputs. Keep one committed state plus one
atomic replacement. Every resume binds exact source geometry/code/parameters.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import zipfile

import numpy as np

MAX_ARRAY_BYTES = 512 * 1024**2
MAX_STORAGE_BYTES = 2 * 1024**3
MAX_METADATA_BYTES = 8 * 1024**2
MAX_ARRAYS = 4096


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode()).hexdigest()


def typed_identity(value):
    """Losslessly encode tuple-keyed layer-pair and other numerical contracts."""
    if type(value) is dict:
        pairs = [[typed_identity(key), typed_identity(child)] for key, child in value.items()]
        pairs.sort(key=lambda pair: json.dumps(pair[0], sort_keys=True, allow_nan=False))
        return {'mapping': pairs}
    if type(value) is tuple:
        return {'tuple': [typed_identity(child) for child in value]}
    if type(value) is list:
        return [typed_identity(child) for child in value]
    if isinstance(value, np.generic):
        return typed_identity(value.item())
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise ValueError('thermal_checkpoint_invalid_numerical_identity_value')


class Yield(RuntimeError):
    def __init__(self, progress):
        self.progress = progress
        super().__init__('thermal_numerical_work_unit_checkpointed')


def own_directory(directory):
    """Claim an empty numerical workspace before its bounded child packs."""
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    owner = directory / 'thermal-numerical-owner.json'
    if not owner.exists():
        if any(directory.iterdir()):
            raise ValueError('empty_owned_thermal_checkpoint_directory_required')
        owner.write_text(json.dumps(dict(schema=1, owner='cec_thermal_continuation')))
    elif owner.stat().st_size > 4096 or json.loads(owner.read_text()) != dict(schema=1, owner='cec_thermal_continuation'):
        raise ValueError('thermal_checkpoint_directory_owner_changed')
    return directory


class Store:
    def __init__(self, directory, identity):
        self.directory = own_directory(directory)
        self.identity = typed_identity(identity)
        self.manifest = self.directory / 'latest.json'
        self.revision = 0
        self.state = None
        self.progress = None
        self._clean_uncommitted()
        if self.manifest.exists():
            if self.manifest.stat().st_size > MAX_METADATA_BYTES:
                raise ValueError('thermal_checkpoint_manifest_oversized')
            meta = json.loads(self.manifest.read_text())
            if meta.get('schema') != 1 or digest(meta.get('identity')) != digest(self.identity):
                raise ValueError('thermal_checkpoint_source_code_or_parameters_changed')
            self.revision = meta['revision']
            if type(self.revision) is not int or not 1 <= self.revision <= 4096:
                raise ValueError('thermal_checkpoint_revision_invalid')
            path = self._path(meta['file'])
            if not path.is_file() or path.stat().st_size > MAX_ARRAY_BYTES + MAX_METADATA_BYTES:
                raise ValueError('thermal_checkpoint_pack_missing_or_oversized')
            if self._sha(path) != meta['sha256']:
                raise ValueError('thermal_checkpoint_pack_hash_mismatch')
            self.state = self._load(path)
            self.progress = meta['progress']
        self._storage_bound()

    def _path(self, name):
        path = (self.directory / name).resolve()
        if path.parent != self.directory or path.is_symlink():
            raise ValueError('thermal_checkpoint_path_outside_exact_workspace')
        return path

    @staticmethod
    def _sha(path):
        value = hashlib.sha256()
        with path.open('rb') as source:
            for chunk in iter(lambda: source.read(1024**2), b''):
                value.update(chunk)
        return value.hexdigest()

    def _storage_bound(self):
        if sum(path.stat().st_size for path in self.directory.rglob('*') if path.is_file()) > MAX_STORAGE_BYTES:
            raise ValueError('thermal_checkpoint_storage_budget_exceeded')

    def _clean_uncommitted(self):
        keep = None
        if self.manifest.exists() and self.manifest.stat().st_size <= MAX_METADATA_BYTES:
            keep = json.loads(self.manifest.read_text()).get('file')
        for path in self.directory.iterdir():
            if path.is_file() and (path.name.startswith('state-') or path.name.endswith('.tmp')) and path.name != keep:
                self._path(path.name).unlink()

    def _load(self, path):
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if (len(entries) > MAX_ARRAYS + 1
                    or len({row.filename for row in entries}) != len(entries)
                    or sum(row.file_size for row in entries) > MAX_ARRAY_BYTES + MAX_METADATA_BYTES):
                raise ValueError('thermal_checkpoint_uncompressed_budget_exceeded')
            # Validate declared NPY shapes BEFORE NumPy can allocate from an
            # adversarial header. Compressed ZIP lengths alone are insufficient.
            declared_bytes = 0
            for entry in entries:
                with archive.open(entry) as source:
                    version = np.lib.format.read_magic(source)
                    if version == (1, 0):
                        shape, _, dtype = np.lib.format.read_array_header_1_0(source)
                    elif version == (2, 0):
                        shape, _, dtype = np.lib.format.read_array_header_2_0(source)
                    else:
                        raise ValueError('thermal_checkpoint_unsupported_array_header')
                if (dtype.kind not in 'buif' or len(shape) > 8
                        or any(type(size) is not int or size < 0 for size in shape)):
                    raise ValueError('thermal_checkpoint_invalid_array_header_type_or_shape')
                size = math.prod(shape) * dtype.itemsize
                declared_bytes += size
                if (size > MAX_ARRAY_BYTES or declared_bytes > MAX_ARRAY_BYTES + MAX_METADATA_BYTES
                        or entry.filename == 'metadata.npy' and size > MAX_METADATA_BYTES):
                    raise ValueError('thermal_checkpoint_declared_shape_budget_exceeded')
        with np.load(path, allow_pickle=False) as archive:
            raw = archive['metadata']
            if raw.dtype != np.uint8 or raw.ndim != 1 or raw.nbytes > MAX_METADATA_BYTES:
                raise ValueError('thermal_checkpoint_typed_metadata_required')
            meta = json.loads(raw.tobytes().decode())
            descriptors = meta['arrays']
            if set(archive.files) != {'metadata', *descriptors}:
                raise ValueError('thermal_checkpoint_array_denominator_changed')
            arrays = {}
            total = 0
            for name, row in descriptors.items():
                arr = archive[name]
                total += arr.nbytes
                if (arr.dtype.kind not in 'buif' or arr.dtype.str != row['dtype']
                        or list(arr.shape) != row['shape'] or arr.nbytes != row['nbytes']
                        or total > MAX_ARRAY_BYTES or not np.all(np.isfinite(arr))
                        or hashlib.sha256(arr.tobytes()).hexdigest() != row['sha256']):
                    raise ValueError('thermal_checkpoint_array_type_shape_hash_or_finiteness_changed')
                arrays[name] = arr

            def unpack(value):
                if type(value) is dict:
                    if set(value) == {'array'}:
                        return arrays[value['array']]
                    if set(value) == {'string_integer_pairs'}:
                        info = value['string_integer_pairs']
                        values = unpack(info['values'])
                        labels = info['labels']
                        if (values.dtype.kind not in 'iu' or values.ndim != 2 or values.shape[1] != 2
                                or any(type(label) is not str for label in labels)
                                or np.any(values[:, 0] < 0) or np.any(values[:, 0] >= len(labels))):
                            raise ValueError('thermal_checkpoint_typed_cell_pairs_invalid')
                        return [(labels[int(index)], int(cell)) for index, cell in values]
                    if set(value) == {'dict'}:
                        return {unpack(k): unpack(v) for k, v in value['dict']}
                    if set(value) == {'tuple'}:
                        return tuple(unpack(v) for v in value['tuple'])
                    raise ValueError('thermal_checkpoint_unknown_typed_node')
                if type(value) is list:
                    return [unpack(v) for v in value]
                return value
            return unpack(meta['state'])

    def save(self, state, progress, *, yield_after=True):
        if self.revision >= 4096:
            raise ValueError('thermal_checkpoint_finite_revision_budget_exhausted')
        arrays, descriptors, total = {}, {}, 0

        def pack(value):
            nonlocal total
            if isinstance(value, np.ndarray):
                if value.dtype.kind not in 'buif' or not np.all(np.isfinite(value)):
                    raise ValueError('thermal_checkpoint_finite_numeric_array_required')
                arr = np.ascontiguousarray(value)
                total += arr.nbytes
                if total > MAX_ARRAY_BYTES or len(arrays) >= MAX_ARRAYS:
                    raise ValueError('thermal_checkpoint_array_budget_exceeded')
                name = 'a' + str(len(arrays))
                arrays[name] = arr
                descriptors[name] = dict(dtype=arr.dtype.str, shape=list(arr.shape), nbytes=arr.nbytes,
                                         sha256=hashlib.sha256(arr.tobytes()).hexdigest())
                return dict(array=name)
            if isinstance(value, np.generic):
                return pack(value.item())
            if type(value) is dict:
                return dict(dict=[[pack(k), pack(v)] for k, v in value.items()])
            if type(value) is tuple:
                return dict(tuple=[pack(v) for v in value])
            if type(value) is list:
                if len(value) >= 64 and all(type(row) is tuple and len(row) == 2
                        and type(row[0]) is str and type(row[1]) is int for row in value):
                    labels = list(dict.fromkeys(row[0] for row in value))
                    index = {label: i for i, label in enumerate(labels)}
                    values = np.array([(index[label], cell) for label, cell in value], dtype=np.int64)
                    return dict(string_integer_pairs=dict(labels=labels, values=pack(values)))
                return [pack(v) for v in value]
            if value is None or type(value) in (bool, int, str):
                return value
            if type(value) is float and math.isfinite(value):
                return value
            raise ValueError('thermal_checkpoint_unsupported_scalar_or_native_object')

        tree = pack(state)
        metadata = json.dumps(dict(schema=1, state=tree, arrays=descriptors), allow_nan=False).encode()
        if len(metadata) > MAX_METADATA_BYTES:
            raise ValueError('thermal_checkpoint_metadata_budget_exceeded')
        revision = self.revision + 1
        name = f'state-{revision:04d}.npz'
        temporary = self._path(name + '.tmp')
        # Numerical leaves own a short lease. Deflate level one is lossless and
        # avoids spending their remaining budget recompressing unchanged large
        # zero-filled fields; the same hard physical-storage cap still applies.
        with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_DEFLATED,
                             compresslevel=1, allowZip64=True) as archive:
            for key, value in dict(metadata=np.frombuffer(metadata, dtype=np.uint8), **arrays).items():
                with archive.open(key + '.npy', 'w', force_zip64=True) as target:
                    np.lib.format.write_array(target, value, allow_pickle=False)
        self._storage_bound()
        target = self._path(name)
        os.replace(temporary, target)
        receipt = dict(schema=1, identity=self.identity, revision=revision, file=name,
                       sha256=self._sha(target), progress=progress,
                       numeric_array_bytes=total, storage_limit_bytes=MAX_STORAGE_BYTES)
        temporary = self._path('latest.json.tmp')
        temporary.write_text(json.dumps(receipt, sort_keys=True, allow_nan=False))
        os.replace(temporary, self.manifest)
        self.revision, self.state, self.progress = revision, state, progress
        self._clean_uncommitted()
        self._storage_bound()
        progress_receipt = dict(progress, revision=revision, checkpoint_sha256=receipt['sha256'],
                                numeric_array_bytes=total, storage_limit_bytes=MAX_STORAGE_BYTES)
        if yield_after:
            raise Yield(progress_receipt)
        return progress_receipt
