"""Deliberately narrow, two-resistive-fixture IBIS reader for slew sensitivity.

Internal units are V, A, ohm, ps and pF. Positive currents enter the pad.
The component package and model selectors are never applied implicitly.
"""

from dataclasses import dataclass
from hashlib import sha256
import re

import numpy as np
from scipy.interpolate import PchipInterpolator

CORNER = {"typ": 0, "min": 1, "max": 2}
_PREFIX = {
    "": 1,
    "T": 1e12,
    "G": 1e9,
    "M": 1e6,
    "k": 1e3,
    "K": 1e3,
    "m": 1e-3,
    "u": 1e-6,
    "n": 1e-9,
    "p": 1e-12,
    "f": 1e-15,
}


def number(token):
    m = re.fullmatch(
        r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?)([TGMkKmunpf]?)(?:[VvAaSsFHC]|[Oo][Hh][Mm])?",
        token,
    )
    if m and np.isfinite(v := float(m[1]) * _PREFIX[m[2]]):
        return v
    raise ValueError("missing_or_unsupported_ibis_number:" + token)


def _key(key):
    return "_".join(key.lower().split())


def _one(rows, label):
    if len(rows) != 1:
        raise ValueError("missing_or_ambiguous_ibis:" + label)
    return rows[0]


def _fields(lines):
    result = {}
    rows = []
    for line in lines:
        name, *args = line.replace("=", " ").split()
        if name[0].isalpha():
            name = _key(name)
            if name in result or not args:
                raise ValueError("bad_ibis_field:" + name)
            result[name] = args
        else:
            rows.append([name, *args])
    return result, rows


def _curve(rows, col, waveform=False):
    if len(rows) < 2 or any(len(row) != 4 for row in rows):
        raise ValueError("invalid_ibis_triplets")
    # Explicit NA between two exact zeros carries no uncertain current.
    for i, row in enumerate(rows):
        if (
            not waveform
            and row[1 + col] == "NA"
            and 0 < i < len(rows) - 1
            and number(rows[i - 1][1 + col]) == number(rows[i + 1][1 + col]) == 0
        ):
            row[1 + col] = "0"
    x, y = np.array([[number(row[0]), number(row[1 + col])] for row in rows]).T
    if not waveform and np.all(np.diff(x) < 0):
        x, y = x[::-1], y[::-1]
    if np.any(np.diff(x) <= 0):
        raise ValueError("nonascending_ibis_table")
    return (x * 1e12 if waveform else x), y


def _triplet(args, col):
    if len(args) != 3:
        raise ValueError("invalid_ibis_triplet")
    return number(args[col])


@dataclass
class Fixture:
    ohm: float
    bias: float
    t: np.ndarray
    v: np.ndarray


@dataclass
class Terminal:
    name: str
    column: str
    kind: str
    vdd: float
    temperature: float
    pf: float
    thresholds: dict
    iv: dict
    fixtures: dict
    submodel: str | None

    def current(self, v, up=0.0, down=0.0):
        """Sum pin currents, without reversing the sign of the high-side tables."""
        if not np.all(np.isfinite(v)):
            raise ValueError("nonfinite_pin")
        result = np.zeros_like(v, dtype=float)
        for name, (x, y) in self.iv.items():
            weight = {"pullup": up, "pulldown": down}.get(name, 1.0)
            if np.any(v < x[0]) or np.any(v > x[-1]):
                raise ValueError("outside_ibis_table:" + name)
            result += weight * np.interp(v, x, y)
        return result


class Library:
    def __init__(self, data, expected_sha256):
        self.digest = sha256(data).hexdigest()
        if self.digest != expected_sha256:
            raise ValueError("ibis_digest_mismatch")
        self.sections = []
        self.index = {}
        for line in data.decode("latin1").splitlines():
            line = line.partition("|")[0].strip()
            if not line:
                continue
            if line.startswith("["):
                tag, sep, value = line[1:].partition("]")
                if not sep or _key(tag) == "comment_char":
                    raise ValueError("unsupported_ibis_section")
                tag = _key(tag)
                value = value.strip()
                if tag == "end":
                    break
                self.index.setdefault((tag, value), []).append(len(self.sections))
                self.sections.append((tag, value, []))
            elif self.sections:
                self.sections[-1][2].append(line)
        else:
            raise ValueError("missing_ibis_end")

    def single(self, tag):
        return _one([(head, body) for key, head, body in self.sections if key == tag], tag)

    def selector(self, name):
        i = _one(self.index.get(("model_selector", name), []), name)
        return [row.split()[0] for row in self.sections[i][2]]

    def _block(self, name, sub=False):
        key = "submodel" if sub else "model"
        i = _one(self.index.get((key, name), []), name)
        fields, rows = _fields(self.sections[i][2])
        if rows:
            raise ValueError("invalid_ibis_model")
        parts = {}
        for tag, head, body in self.sections[i + 1 :]:
            if tag in {
                "model",
                "submodel",
                "model_selector",
                "define_package_model",
                "component",
                "end_model",
            }:
                break
            if tag not in {
                "model_spec",
                "receiver_thresholds",
                "temperature_range",
                "voltage_range",
                "pullup_reference",
                "power_clamp_reference",
                "add_submodel",
                "pulldown",
                "pullup",
                "gnd_clamp",
                "power_clamp",
                "ramp",
                "rising_waveform",
                "falling_waveform",
            }:
                raise ValueError("unsupported_ibis_keyword:" + tag)
            parts.setdefault(tag, []).append((head, body))
            if len(parts[tag]) > 1 and not tag.endswith("_waveform"):
                raise ValueError("duplicate_ibis_section:" + tag)
        return fields, parts

    def terminal(self, name, column, *, driving):
        if column not in CORNER:
            raise ValueError("invalid_ibis_corner")
        col = CORNER[column]
        fields, parts = self._block(name)

        def head(key):
            return _triplet(_one(parts.get(key, []), key)[0].split(), col)

        def body(key):
            return _one(parts.get(key, []), key)[1]

        kind = _one(fields.get("model_type", []), "model_type").lower()
        if kind not in (("i/o", "output") if driving else ("i/o", "input")):
            raise ValueError("ibis_direction_mismatch")
        vdd = head("voltage_range")
        pf = _triplet(fields.get("c_comp", []), col) * 1e12
        if min(vdd, pf) <= 0 or any(
            head(k) != vdd for k in ("pullup_reference", "power_clamp_reference") if k in parts
        ):
            raise ValueError("unsupported_ibis_reference_or_capacitance")
        thresholds = {key: number(fields[key][0]) for key in ("vinl", "vinh") if key in fields}
        if "receiver_thresholds" in parts:
            for key, values in _fields(body("receiver_thresholds"))[0].items():
                if key.startswith("v"):
                    thresholds[key] = number(_one(values, key))
        iv = {}

        def add(key, rows, prefix=""):
            x, y = _curve([row.split() for row in rows], col)
            if key in ("pullup", "power_clamp"):
                x, y = vdd - x[::-1], y[::-1]
            iv[prefix + key] = (x, y)

        for key in ("gnd_clamp", "power_clamp"):
            if key in parts:
                add(key, body(key))
        sub = None
        if "add_submodel" in parts:
            entry = _one(body("add_submodel"), "add_submodel").split()
            if driving or len(entry) != 2 or entry[1].lower() != "non-driving":
                raise ValueError("unsupported_ibis_submodel")
            sub = entry[0]
            info, tables = self._block(sub, True)
            if [s.lower() for s in info.get("submodel_type", [])] != ["dynamic_clamp"] or set(
                tables
            ) != {"gnd_clamp", "power_clamp"}:
                raise ValueError("unsupported_ibis_dynamic_clamp")
            for key in tables:
                add(key, tables[key][0][1], "odt_")
        fixtures = {}
        if driving:
            for key in ("pullup", "pulldown"):
                add(key, body(key))
            for sign, key in [(1, "rising_waveform"), (-1, "falling_waveform")]:
                waves = []
                for _, lines in parts.get(key, []):
                    attrs, rows = _fields(lines)
                    if attrs.keys() - {"r_fixture", "v_fixture", "v_fixture_min", "v_fixture_max"}:
                        raise ValueError("unsupported_ibis_fixture")
                    r = number(_one(attrs.get("r_fixture", []), "R_fixture"))
                    bias = number(
                        _one(
                            attrs.get("v_fixture_" + column, attrs.get("v_fixture", [])),
                            "V_fixture",
                        )
                    )
                    t, v = _curve(rows, col, True)
                    if r <= 0 or sign * (v[-1] - v[0]) <= 0 or t[0] != 0:
                        raise ValueError("invalid_ibis_fixture")
                    waves.append(Fixture(r, bias, t, v))
                if len(waves) != 2:
                    raise ValueError("two_ibis_fixtures_required")
                fixtures[sign] = waves
        elif not iv:
            raise ValueError("missing_input_iv")
        return Terminal(
            name, column, kind, vdd, head("temperature_range"), pf, thresholds, iv, fixtures, sub
        )


@dataclass
class Edge:
    t: np.ndarray
    k: np.ndarray
    midpoint_ps: float
    fixtures: list
    max_condition: float


def _cross(t, v, level, sign):
    y = (v - level) * sign
    idx = np.flatnonzero((y[:-1] < 0) & (y[1:] >= 0))
    if len(idx) != 1 or np.any((y[:-1] > 0) & (y[1:] <= 0)):
        raise ValueError("ambiguous_fixture_crossing")
    i = idx[0]
    return float(t[i] - y[i] * (t[i + 1] - t[i]) / (y[i + 1] - y[i]))


def recover(driver, sign, step_ps=0.5, *, unit_box=False):
    """Two KCL equations per time instant. Optionally solve a unit-box sensitivity."""
    waves = driver.fixtures[sign]
    stop = min(w.t[-1] for w in waves)
    if not 16 <= stop / step_ps <= 50000:
        raise ValueError("ibis_fit_budget")
    t = np.linspace(0.0, stop, int(np.ceil(stop / step_ps)) + 1)
    rhs = []
    matrix = []
    stats = []
    for w in waves:
        f = PchipInterpolator(w.t, w.v, extrapolate=False)
        v = f(t)
        clamp = driver.current(v)
        matrix.append([driver.current(v, 1, 0) - clamp, driver.current(v, 0, 1) - clamp])
        rhs.append((w.bias - v) / w.ohm - driver.pf * f(t, 1) - clamp)

        def time(frac):
            return _cross(w.t, w.v, w.v[0] + (w.v[-1] - w.v[0]) * frac, sign)

        stats.append(
            dict(
                load_ohm=w.ohm,
                bias_v=w.bias,
                start_v=float(w.v[0]),
                end_v=float(w.v[-1]),
                mid_ps=time(0.5),
                transition_10_90_ps=time(0.9) - time(0.1),
                transition_20_80_ps=time(0.8) - time(0.2),
            )
        )
    m = np.moveaxis(np.array(matrix), -1, 0)
    cond = float(np.max(np.linalg.cond(m)))
    if not np.isfinite(cond) or cond > 1e5:
        raise ValueError("singular_ibis_fixtures")
    k = np.linalg.solve(m, np.array(rhs).T[:, :, None])[:, :, 0]
    if not np.isfinite(k).all() or np.abs(k).max() > 20:
        raise ValueError("ill_conditioned_drive_weights")
    if unit_box:
        k = _bounded_solution(m, np.array(rhs).T, k)
    return Edge(t, k, float(np.mean([s["mid_ps"] for s in stats])), stats, cond)


def _bounded_solution(m, rhs, k):
    """Compare the interior and all four constrained faces, without clipping the raw fit."""
    options = [k]
    for fixed in (0, 1):
        other = 1 - fixed
        a = m[:, :, other]
        denom = (a * a).sum(axis=1)
        for limit in (0.0, 1.0):
            candidate = np.empty_like(k)
            candidate[:, fixed] = limit
            b = rhs - limit * m[:, :, fixed]
            candidate[:, other] = np.clip((a * b).sum(axis=1) / denom, 0, 1)
            options.append(candidate)
    options = np.stack(options)
    errors = ((np.einsum("tij,ktj->kti", m, options) - rhs) ** 2).sum(axis=2)
    errors[0, np.any((k < 0) | (k > 1), axis=1)] = np.inf
    return options[errors.argmin(axis=0), np.arange(len(k))]
