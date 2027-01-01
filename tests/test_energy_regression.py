"""Tier 2 regression tests for src/energy.py.

Runs loads_to_site_energy() with real equipment library data and a small
synthetic load (24 hours), covering four distinct equipment configurations.
Layers:
  2a — Physics invariant checks: energy balance holds regardless of inputs.
  2b — Snapshot regression: full output must match the committed CSV snapshot.
  2c — Emissions snapshot: site_to_source() with a constant grid rate (no
       Cambium dependency), including a fuel-switching scenario.

To seed or update snapshots after a deliberate change:
    pytest -m regression --snapshot-update
Then review the diff with: git diff tests/__snapshots__/
"""

import numpy as np
import pandas as pd
import pytest

from src import paths
from src.config import Columns as Col
from src.emissions import EmissionScenario
from src.energy import loads_to_site_energy, site_to_source
from src.equipment import (
    EquipmentLibrary,
    EquipmentScenario,
    duplicate_equipment,
    load_library,
    scale_performance,
)
from src.loads import StandardLoad
from src.metadata import Metadata

# ---------------------------------------------------------------------------
# Scenario IDs — one per distinct equipment configuration
# ---------------------------------------------------------------------------
SCENARIOS = [
    "eq_scenario_3",  # AWHP + boiler backup + cooling
    "eq_scenario_4",  # AWHP + electric resistance backup + cooling
    "eq_scenario_5",  # HR-WWHP + AWHP + cooling + electric resistance backup
    "eq_scenario_10",  # HR-WWHP only (no AWHP) + boiler backup, no AWHP cooling
]

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def library():
    return load_library(paths.EQUIPMENT_JSON)


@pytest.fixture(scope="module")
def synthetic_load():
    """24-hour synthetic load covering cold, mild, warm, and hot OAT conditions.

    Deliberately spans the AWHP operating limits (-15°C to +35°C heating,
    +5°C to +45°C cooling) so that capacity-constraint zeroing is exercised.
    """
    t_out = np.array(
        [
            -20.0,
            -15.0,
            -10.0,
            -5.0,  # below and at AWHP heating min
            0.0,
            4.4,
            10.0,
            15.0,  # normal AWHP heating range
            20.0,
            25.0,
            28.0,
            30.0,  # mild — simultaneous H+C possible
            35.0,
            36.0,
            40.0,
            45.0,  # warm — above AWHP heating max
            -10.0,
            -5.0,
            0.0,
            5.0,  # repeat cold block
            10.0,
            15.0,
            20.0,
            25.0,  # repeat mild block
        ]
    )

    # Heating load: peaks when cold, tapers to zero above ~25°C
    heating_W = np.clip((-t_out + 25) * 10_000, 0, None).astype(float)
    # Cooling load: zero when cold, builds above 15°C
    cooling_W = np.clip((t_out - 15) * 8_000, 0, None).astype(float)

    df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2025-01-01", periods=24, freq="h"),
            "t_out_C": t_out,
            "heating_W": heating_W,
            "cooling_W": cooling_W,
        }
    )
    return StandardLoad(df)


# ---------------------------------------------------------------------------
# Layer 2a — Physics invariant checks
# ---------------------------------------------------------------------------


@pytest.mark.regression
@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_all_heating_load_served(scenario_id, library, synthetic_load):
    df = loads_to_site_energy(load=synthetic_load, library=library, scenario_ids=[scenario_id])

    heating_served = (
        df[Col.HR_HHW_W.value].fillna(0)
        + df[Col.AWHP_HHW_W.value].fillna(0)
        + df[Col.BOILER_HHW_W.value].fillna(0)
        + df[Col.RES_HHW_W.value].fillna(0)
    )
    assert np.allclose(heating_served, df[Col.HHW_W.value], atol=1.0), (
        f"[{scenario_id}] Heating load not fully served. "
        f"Max gap: {abs(heating_served - df[Col.HHW_W.value]).max():.2f} W"
    )


@pytest.mark.regression
@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_all_cooling_load_served(scenario_id, library, synthetic_load):
    df = loads_to_site_energy(load=synthetic_load, library=library, scenario_ids=[scenario_id])

    cooling_served = (
        df[Col.HR_CHW_W.value].fillna(0)
        + df[Col.AWHP_CHW_W.value].fillna(0)
        + df[Col.CHILLER_CHW_W.value].fillna(0)
    )
    assert np.allclose(cooling_served, df[Col.CHW_W.value], atol=1.0), (
        f"[{scenario_id}] Cooling load not fully served. "
        f"Max gap: {abs(cooling_served - df[Col.CHW_W.value]).max():.2f} W"
    )


@pytest.mark.regression
@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_electricity_components_sum_to_total(scenario_id, library, synthetic_load):
    df = loads_to_site_energy(load=synthetic_load, library=library, scenario_ids=[scenario_id])

    elec_sum = (
        df[Col.ELEC_HR_WH.value].fillna(0)
        + df[Col.ELEC_AWHP_H_WH.value].fillna(0)
        + df[Col.ELEC_RES_WH.value].fillna(0)
        + df[Col.ELEC_AWHP_C_WH.value].fillna(0)
        + df[Col.ELEC_CHILLER_WH.value].fillna(0)
    )
    assert np.allclose(elec_sum, df[Col.ELEC_WH.value], atol=1.0), (
        f"[{scenario_id}] Component electricity does not sum to total. "
        f"Max gap: {abs(elec_sum - df[Col.ELEC_WH.value]).max():.4f} Wh"
    )


@pytest.mark.regression
@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_no_negative_energy(scenario_id, library, synthetic_load):
    df = loads_to_site_energy(load=synthetic_load, library=library, scenario_ids=[scenario_id])

    assert (df[Col.ELEC_WH.value] >= -1e-9).all(), f"[{scenario_id}] Negative electricity detected"
    assert (
        df[Col.GAS_WH.value] >= -1e-9
    ).all(), f"[{scenario_id}] Negative gas consumption detected"


@pytest.mark.regression
@pytest.mark.parametrize("recovery_control", ["min_turndown", "max_heat_recovery"])
@pytest.mark.parametrize("rejection_control", ["min_turndown", "max_heat_rejection"])
def test_exhaust_air_coil(library, synthetic_load, recovery_control, rejection_control):
    """Exhaust air coil stays within capacity and keeps the HR WWHP energy balance."""
    lib = EquipmentLibrary(**library.model_dump())  # copy library

    # new scenario with 10 kW exhaust air coil
    scen = lib.get_scenario("eq_scenario_5").model_dump()
    scen.update(
        eq_scen_id="eac",
        hr_eac_rejection_cap_W=1e5,
        hr_eac_recovery_cap_W=1e5,
        hr_eac_recovery_control=recovery_control,
        hr_eac_rejection_control=rejection_control,
    )
    lib.add_equipment_scenario(EquipmentScenario(**scen))

    df = loads_to_site_energy(load=synthetic_load, library=lib, scenario_ids=["eac"])
    eac_h = df[Col.HR_EAC_H_W.value]
    eac_c = df[Col.HR_EAC_C_W.value]

    # coil check
    assert eac_h.sum() > 0, "Exhaust air coil is not operating in rejection mode"
    assert eac_c.sum() > 0, "Exhaust air coil is not operating in recovery mode"
    assert eac_h.max() <= 1e5 + 1e-5, (
        f"Exhaust air coil is operating over its maximum capacity in rejection mode. "
        f"Max gap: {eac_h.max() - 1e5:.2f} W"
    )
    assert eac_c.max() <= 1e5 + 1e-5, (
        f"Exhaust air coil is operating over its maximum capacity in recovery mode. "
        f"Max gap: {eac_c.max() - 1e5:.2f} W"
    )

    # HR WWHP energy balance
    assert np.allclose(
        df[Col.HR_HHW_W.value] + eac_h,
        df[Col.HR_CHW_W.value] + eac_c + df[Col.ELEC_HR_WH.value],
        atol=1.0,
    ), "HR WWHP heating and cooling loads are not balanced."

    hr_out_h = df[Col.HR_HHW_W.value] + eac_h
    min_cap = min(lib.get_equipment(scen["hr_wwhp"]).performance_heating.capacity_W)

    if recovery_control == "min_turndown":
        assert np.allclose(
            hr_out_h[eac_c > 1.0], min_cap
        ), "HR WWHP is operating over its minimum capacity during exhaust air coil recovery mode with min_turndown control."
    else:
        assert (
            hr_out_h[eac_c > 1.0] > min_cap
        ).any(), "HR WWHP never operates over its minimum capacity during exhaust air coil recovery mode with max_recovery control."

    if rejection_control == "min_turndown":
        assert np.allclose(
            hr_out_h[eac_h > 1.0], min_cap
        ), "HR WWHP is operating over its minimum capacity during exhaust air coil rejection mode with min_turndown control."
    else:
        assert (
            hr_out_h[eac_h > 1.0] > min_cap
        ).any(), "HR WWHP never operates over its minimum capacity during exhaust air coil rejection mode with max_rejection control."


# ---------------------------------------------------------------------------
# Layer 2b — Snapshot regression
# ---------------------------------------------------------------------------


@pytest.mark.regression
@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_scenario_output_snapshot(snapshot, scenario_id, library, synthetic_load):
    """Full output DataFrame must match committed snapshot.

    On first run this creates the snapshot. On subsequent runs it compares.
    To update after a deliberate change: pytest -m regression --snapshot-update
    """
    df = loads_to_site_energy(load=synthetic_load, library=library, scenario_ids=[scenario_id])
    assert snapshot == df.to_csv()


# ---------------------------------------------------------------------------
# Layer 2c — Emissions snapshot
# ---------------------------------------------------------------------------

EMISSION_COLUMNS = [
    Col.ELEC_WH.value,
    Col.GAS_WH.value,
    Col.ELEC_EMISSIONS_KG_CO2E.value,
    Col.GAS_EMISSIONS_KG_CO2E.value,
    Col.TOTAL_REFRIG_EMISSIONS_KG_CO2E.value,
    Col.TOTAL_EMISSIONS_KG_CO2E.value,
]


@pytest.mark.regression
@pytest.mark.parametrize("scenario_id", [*SCENARIOS, "eq_scenario_18"])  # 18: fuel switching
def test_emissions_output_snapshot(snapshot, scenario_id, library, synthetic_load):
    """Hourly energy (after fuel switching) and emissions at a constant 600 g/kWh grid rate.

    600 g/kWh makes the AWHP dirtier than the 90 % boiler in cold hours, so
    eq_scenario_18 exercises fuel switching.
    """
    metadata = Metadata.create(
        emission_settings=[
            EmissionScenario(
                em_scen_id="em_const",
                em_scen_name="constant 600",
                elec_emission_source="Constant (User-provided)",
                elec_avg_emission_rate_gCO2e_per_kWh=600.0,
                emission_type="Includes pre-combustion",
                annual_refrig_leakage_percent=0.05,
                ng_emission_rate_gCO2e_per_kWh=239.2,
                year=2025,
            )
        ]
    )
    site = loads_to_site_energy(load=synthetic_load, library=library, scenario_ids=[scenario_id])
    out = site_to_source(site, metadata=metadata)
    assert snapshot == out[EMISSION_COLUMNS].round(4).to_csv()


# ---------------------------------------------------------------------------
# Layer 2d — Custom equipment copies
# ---------------------------------------------------------------------------


@pytest.mark.regression
@pytest.mark.parametrize("scenario_id", ["eq_scenario_5"])  # HR-WWHP + AWHP + cooling
def test_unmodified_custom_copy_matches_library_equipment(scenario_id, library, synthetic_load):
    """A duplicated but unedited AWHP / HR-WWHP must give the same results as the original."""
    custom_library = EquipmentLibrary(**library.model_dump())
    scenario = custom_library.get_scenario(scenario_id)
    existing_ids = [e.eq_id for e in custom_library.equipment]

    hr_copy = duplicate_equipment(custom_library.get_equipment(scenario.hr_wwhp), existing_ids)
    awhp_copy = duplicate_equipment(custom_library.get_equipment(scenario.awhp), existing_ids)
    custom_library.add_equipment(hr_copy)
    custom_library.add_equipment(awhp_copy)
    custom_library.add_equipment_scenario(
        scenario.model_copy(update={"hr_wwhp": hr_copy.eq_id, "awhp": awhp_copy.eq_id})
    )

    df_original = loads_to_site_energy(
        load=synthetic_load, library=library, scenario_ids=[scenario_id]
    )
    df_copy = loads_to_site_energy(
        load=synthetic_load, library=custom_library, scenario_ids=[scenario_id]
    )
    pd.testing.assert_frame_equal(df_original, df_copy)


@pytest.mark.regression
def test_halving_awhp_heating_cop_doubles_its_heating_electricity(library, synthetic_load):
    """COP-only scaling keeps sizing and delivered heat; heat pump heating electricity is heat / COP."""
    scenario_id = "eq_scenario_4"  # AWHP heating + cooling, electric resistance backup
    custom_library = EquipmentLibrary(**library.model_dump())
    scenario = custom_library.get_scenario(scenario_id)
    existing_ids = [e.eq_id for e in custom_library.equipment]
    awhp = duplicate_equipment(custom_library.get_equipment(scenario.awhp), existing_ids)
    custom_library.add_equipment(scale_performance(awhp, "heating", cop_factor=0.5))
    custom_library.add_equipment_scenario(scenario.model_copy(update={"awhp": awhp.eq_id}))

    df_original = loads_to_site_energy(
        load=synthetic_load, library=library, scenario_ids=[scenario_id]
    )
    df_scaled = loads_to_site_energy(
        load=synthetic_load, library=custom_library, scenario_ids=[scenario_id]
    )
    pd.testing.assert_series_equal(
        df_scaled[Col.ELEC_AWHP_H_WH.value], 2 * df_original[Col.ELEC_AWHP_H_WH.value]
    )
    pd.testing.assert_series_equal(
        df_scaled[Col.ELEC_AWHP_C_WH.value], df_original[Col.ELEC_AWHP_C_WH.value]
    )
