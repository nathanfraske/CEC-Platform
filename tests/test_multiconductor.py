"""Check circuit normalization and the shared electrostatic field mesh."""

import numpy as np
import pytest

from cec_hf_channel import Section, field
from cec_multiconductor import delay_chain, extract, line_chain, scattering


def test_matched_line_matches_the_expected_phase_and_has_no_reflection():
    frequency = np.linspace(0.1e9, 6e9, 20)
    delay_ps, z0 = 110.0, 50.0
    delay = scattering(delay_chain(frequency, z0, [delay_ps]))
    np.testing.assert_allclose(delay[:, 0, 0], 0.0, atol=1e-14)
    np.testing.assert_allclose(delay[:, 1, 0], np.exp(-2j * np.pi * frequency * delay_ps * 1e-12))


def test_coupled_solves_agree_with_odd_mode_and_conserve_power():
    section = Section(((0.16, 4.05),), ((0.16, 4.05),), 0.035)
    capacitance, inductance = extract(section, ((0.0, 0.17), (0.29, 0.46)), step_mm=0.010)
    odd = np.array([1.0, -1.0])
    z_diff = 2 * np.sqrt((odd @ inductance @ odd) / (odd @ capacitance @ odd))
    expected, _ = field(section, 0.17, 0.12, step=0.008)
    assert z_diff == pytest.approx(expected, rel=0.028)
    response = scattering(
        line_chain(np.linspace(0.1e9, 7e9, 28), 42.0, capacitance, inductance, 50.0)
    )
    np.testing.assert_allclose(response, response.swapaxes(1, 2), atol=1e-12)
    np.testing.assert_allclose(
        response @ response.conj().swapaxes(1, 2),
        np.broadcast_to(np.eye(4), response.shape),
        atol=1e-12,
    )
