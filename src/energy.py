from itertools import accumulate

import numpy as np
import pandas as pd

from src.config import Columns as Col
from src.emissions import get_emissions_data
from src.equipment import Equipment, EquipmentLibrary, PerformanceCurves, validate_equipment
from src.loads import StandardLoad
from src.metadata import Metadata
from utils.interp import interp_vector, multi_interp_vector
from utils.logging_config import get_logger
from utils.units import cop_h_to_cop_c

logger = get_logger(__name__)


def _raise_on_equipment_errors(e: Equipment, modes: tuple[str, ...]):
    """Raise a ValueError with the first validation error of `e` for the given modes, if any."""
    errors = [i for i in validate_equipment(e, modes) if i.severity == "error"]
    if errors:
        raise ValueError(errors[0].message)


def _equipment_data_validation(library: EquipmentLibrary, scenario_ids: list[str]):
    """Ensure all equipment in the selected scenarios have complete data for the calculations."""

    for scenario_id in scenario_ids:
        scen = library.get_scenario(scenario_id)

        # wwhp checks
        if scen.hr_wwhp:
            hr_wwhp = library.get_equipment(scen.hr_wwhp)
            _raise_on_equipment_errors(hr_wwhp, ("heating",))

            hr_wwhp_supply_t = scen.hr_wwhp_h_supply_t
            if (
                hr_wwhp_supply_t < hr_wwhp.performance_heating.constraints["min_temp_C"]
                or hr_wwhp_supply_t > hr_wwhp.performance_heating.constraints["max_temp_C"]
            ):
                raise ValueError(
                    f"Supply water temperature {hr_wwhp_supply_t} is outside the bounds of the provided performance data for equipment '{hr_wwhp.eq_id}'."
                )

            if scen.hr_wwhp_performance_model not in [
                "fixed_COP",
                "interpolate_HHWST",
                "performance_curves",
            ]:
                raise ValueError(
                    f"HR WWHP scenario '{scen.eq_scen_id}' has unrecognized performance calculation model: '{scen.hr_wwhp_performance_model}'."
                )

            if scen.hr_eac_rejection_control and scen.hr_eac_rejection_control not in [
                "max_heat_rejection",
                "min_turndown",
            ]:
                raise ValueError(
                    f"HR WWHP scenario '{scen.eq_scen_id}' has unrecognized balancing heat rejection control model: '{scen.hr_eac_rejection_control}'."
                )
            if scen.hr_eac_recovery_control and scen.hr_eac_recovery_control not in [
                "max_heat_recovery",
                "min_turndown",
            ]:
                raise ValueError(
                    f"HR WWHP scenario '{scen.eq_scen_id}' has unrecognized balancing heat recovery control model: '{scen.hr_eac_recovery_control}'."
                )
            if scen.hr_eac_rejection_cap_W < 0 or scen.hr_eac_recovery_cap_W < 0:
                raise ValueError(
                    f"HR WWHP scenario '{scen.eq_scen_id}' requires "
                    f"balancing heat recovery and rejection capacity to be non-negative."
                )
            if scen.tes_loop:
                raise ValueError(
                    f"Equipment scenario '{scen.eq_scen_id}' cannot have both TES and HR WWHP enabled."
                )

        if scen.awhp:
            # awhp heating checks
            awhp_h = library.get_equipment(scen.awhp)
            # cooling curves are only checked when the scenario uses the AWHP for cooling
            _raise_on_equipment_errors(
                awhp_h, ("heating", "cooling") if scen.awhp_use_cooling else ("heating",)
            )

            awhp_h_supply_t = scen.awhp_h_supply_t
            if (
                awhp_h_supply_t < awhp_h.performance_heating.constraints["min_temp_C"]
                or awhp_h_supply_t > awhp_h.performance_heating.constraints["max_temp_C"]
            ):
                raise ValueError(
                    f"Supply water temperature {awhp_h_supply_t} is outside the bounds of the provided performance data for equipment '{awhp_h.eq_id}'."
                )

            if scen.awhp_sizing_mode is None:
                raise ValueError(f"AWHP scenario '{scen.eq_scen_id}' requires 'awhp_sizing_mode'.")

            if scen.awhp_sizing_value is None:
                raise ValueError(f"AWHP scenario '{scen.eq_scen_id}' requires 'awhp_sizing_value'.")

            if scen.awhp_redundancy is None:
                raise ValueError(f"AWHP scenario '{scen.eq_scen_id}' requires 'awhp_redundancy'.")

            if scen.awhp_sizing_mode in [
                "integer_sizing_peak_load",
                "fractional_sizing_peak_load",
            ]:
                if not (0.0 <= scen.awhp_sizing_value <= 1.0):
                    raise ValueError(
                        f"AWHP scenario '{scen.eq_scen_id}' requires "
                        f"'awhp_sizing_value' between 0 and 1 for peak load percentage sizing."
                    )

            elif scen.awhp_sizing_mode == "fixed_num_units":
                if scen.awhp_sizing_value < 0:
                    raise ValueError(
                        f"AWHP scenario '{scen.eq_scen_id}' requires "
                        f"'awhp_sizing_value' to be non-negative for num_of_units mode."
                    )

            else:
                raise ValueError(
                    f"AWHP scenario '{scen.eq_scen_id}' has unrecognized sizing mode: '{scen.awhp_sizing_mode}'."
                )

            if scen.awhp_redundancy < 0:
                raise ValueError(
                    f"AWHP scenario '{scen.eq_scen_id}' requires "
                    f"'awhp_redundancy' greater than or equal to 0."
                )

            if scen.awhp_performance_model not in [
                "fixed_COP",
                "interpolate_HHWST_fixed",
                "interpolate_HHWST_reset",
                "performance_curves",
            ]:
                raise ValueError(
                    f"AWHP scenario '{scen.eq_scen_id}' has unrecognized performance calculation model: '{scen.awhp_performance_model}'."
                )

            # awhp cooling checks (equipment data already checked above)
            if scen.awhp_use_cooling and scen.awhp_sizing_priority is None:
                raise ValueError(
                    f"AWHP scenario '{scen.eq_scen_id}' requires 'awhp_sizing_priority'."
                )

        # boiler checks
        backup_heating = library.get_equipment(scen.backup_heating)
        if backup_heating.fuel == "natural_gas":
            _raise_on_equipment_errors(backup_heating, ("heating",))

        # tes checks
        if scen.tes_loop and scen.tes_loop not in ["heating", "cooling", "awhp_driver"]:
            raise ValueError(
                f"Equipment scenario '{scen.eq_scen_id}' has unrecognized TES loop selection: '{scen.tes_loop}'."
            )
        if scen.tes_loop:
            if scen.tes_sizing_mode not in ["load_leveling_factor", "fixed_Wh"]:
                raise ValueError(
                    f"Equipment scenario '{scen.eq_scen_id}' has unrecognized TES sizing mode: '{scen.tes_sizing_mode}'."
                )
            if scen.tes_sizing_value < 0:
                raise ValueError(
                    f"Equipment scenario '{scen.eq_scen_id}' requires "
                    f"'tes_sizing_value' to be non-negative."
                )
            if scen.tes_control not in ["load_leveling", "awhp_priority_hrs", "tank_priority_hrs"]:
                raise ValueError(
                    f"Equipment scenario '{scen.eq_scen_id}' has unrecognized TES control model: '{scen.tes_control}'."
                )
            if scen.tes_oat_reset_dT and scen.tes_oat_reset_dT < 0:
                raise ValueError(
                    f"Equipment scenario '{scen.eq_scen_id}' requires "
                    f"'tes_oat_reset_dT' to be non-negative."
                )
            if not (0 <= scen.tes_peak_period_start <= 23):
                raise ValueError(
                    f"Equipment scenario '{scen.eq_scen_id}' requires "
                    f"'tes_peak_period_start' hour value between 0 and 23."
                )
            if not (0 <= scen.tes_peak_period_end <= 23):
                raise ValueError(
                    f"Equipment scenario '{scen.eq_scen_id}' requires "
                    f"'tes_peak_period_end' hour value between 0 and 23."
                )


def _heat_recovery_plr_curve(e: Equipment, performance: PerformanceCurves) -> pd.DataFrame:
    """Heat recovery COP vs part-load ratio (PLR)."""
    cap = e.performance_heating.capacity_W
    cop = performance.cop[0]
    return pd.DataFrame({"cap": cap, "cop": cop})


def _heating_supply_temp_performance(
    e: Equipment, supply_t: np.ndarray, t_out: np.ndarray, perf_model: str
) -> PerformanceCurves:
    """Heat pump performance data (COP, capacity, operating constraints) interpolated based on supply water temperature"""
    # extract list of supply temperatures
    equip_supply_temps_str = list(e.performance_heating.leaving_supply_t.keys())
    equip_supply_temps = np.array(equip_supply_temps_str, dtype="float")

    if perf_model == "interpolate_HHWST_reset":
        # define reset bounds
        supply_temp_lim = [
            max(equip_supply_temps),
            min(equip_supply_temps),
        ]  # highest HHWST at lowest OAT
        t_out_lim = [np.nan, 20]
        # set low limit to the minimum operating OAT at the lowest supply temperature
        t_out_lim[0] = e.performance_heating.leaving_supply_t[
            min(equip_supply_temps_str, key=float)
        ].constraints["min_temp_C"]
        logger.debug(
            f"AWHP heating water supply temperature reset: "
            f"HHWST {supply_temp_lim[0]}°C at OAT {t_out_lim[0]}°C, "
            f"HHWST {supply_temp_lim[1]}°C at OAT {t_out_lim[1]}°C."
        )

        supply_t = interp_vector(
            t_out_lim, supply_temp_lim, t_out
        )  # creates an array of HHWST at every OAT
        logger.debug(
            f"AWHP heating water supply temperature array: "
            f"length {len(supply_t)} ({np.sum(np.isnan(supply_t))} NaNs), "
            f"minimum {np.nanmin(supply_t):.1f}°C, "
            f"maximum {np.nanmax(supply_t):.1f}°C."
        )

    else:  # edit later when fixed COP/curves are added; for now, this is for fixed HHWST
        logger.debug(f"Equipment {e.eq_id} heating water supply temperature: {supply_t[0]}°C")

    interp_perf = PerformanceCurves()

    # extract performance data into separate lists
    cops = [e.performance_heating.leaving_supply_t[t].cop for t in equip_supply_temps_str]
    if e.eq_type == "heat_pump":  # only COP needed for WWHPs
        caps = [
            e.performance_heating.leaving_supply_t[t].capacity_W for t in equip_supply_temps_str
        ]
        constraints = {
            "min": [
                e.performance_heating.leaving_supply_t[t].constraints["min_temp_C"]
                for t in equip_supply_temps_str
            ],
            "max": [
                e.performance_heating.leaving_supply_t[t].constraints["max_temp_C"]
                for t in equip_supply_temps_str
            ],
        }

    # interpolate and store results
    interp_perf.cop = np.array(
        [interp_vector(equip_supply_temps, x, supply_t) for x in zip(*cops, strict=False)]
    ).T
    if e.eq_type == "heat_pump":
        if not all(caps):  # in case fixed capacity is used
            interp_perf.capacity_W = e.capacity_W
        else:
            interp_perf.capacity_W = np.array(
                [interp_vector(equip_supply_temps, x, supply_t) for x in zip(*caps, strict=False)]
            ).T
        interp_perf.constraints = {
            "min_temp_C": interp_vector(equip_supply_temps, constraints["min"], supply_t),
            "max_temp_C": interp_vector(equip_supply_temps, constraints["max"], supply_t),
        }
    else:
        # for WWHPs
        interp_perf.capacity_W = np.array(e.performance_heating.capacity_W)

    return interp_perf


def _per_unit_heating_capacity_W(
    e: Equipment, t_out: np.ndarray, performance: PerformanceCurves, perf_model: str
) -> np.ndarray:
    """Per-unit thermal capacity [W] vs outdoor temperature."""
    if isinstance(performance.capacity_W, np.ndarray):
        if perf_model == "interpolate_HHWST_fixed":
            cap_h = interp_vector(
                e.performance_heating.t_out_C,
                performance.capacity_W[0],
                t_out,
            )
        elif perf_model == "interpolate_HHWST_reset":
            cap_h = multi_interp_vector(
                e.performance_heating.t_out_C,
                performance.capacity_W,
                t_out,
            )
    else:  # fallback to fixed capacity
        cap_h = np.full_like(t_out, fill_value=float(performance.capacity_W), dtype=float)

    cap_h = _capacity_constraints(t_out, cap_h, performance, "heating")
    return cap_h


def _per_unit_heating_cop(
    e: Equipment, t_out: np.ndarray, performance: PerformanceCurves, perf_model: str
) -> np.ndarray:
    """Per-unit COP vs outdoor temperature."""
    if perf_model == "interpolate_HHWST_fixed":
        return interp_vector(
            e.performance_heating.t_out_C,
            performance.cop[0],
            t_out,
        )
    elif perf_model == "interpolate_HHWST_reset":
        return multi_interp_vector(
            e.performance_heating.t_out_C,
            performance.cop,
            t_out,
        )


def _per_unit_cooling_capacity_W(
    e: Equipment, t_out: np.ndarray, performance: PerformanceCurves
) -> np.ndarray:
    """Per-unit thermal capacity [W] vs outdoor temperature."""
    if isinstance(performance.capacity_W, list):
        cap_c = interp_vector(
            e.performance_cooling.t_out_C,
            performance.capacity_W,
            t_out,
        )
    else:  # fallback to fixed capacity
        cap_c = np.full_like(t_out, fill_value=float(e.capacity_W), dtype=float)

    cap_c = _capacity_constraints(t_out, cap_c, performance, "cooling")

    return cap_c


def _per_unit_cooling_cop(
    e: Equipment, t_out: np.ndarray, performance: PerformanceCurves
) -> np.ndarray:
    """Per-unit COP vs outdoor temperature."""
    return interp_vector(
        e.performance_cooling.t_out_C,
        performance.cop,
        t_out,
    )


def _constant_heating_efficiency(e: Equipment) -> float | None:
    return float(e.performance_heating.efficiency)


def _constant_cooling_efficiency(e: Equipment) -> float | None:
    if e.performance and e.performance_cooling.efficiency is not None:
        return float(e.performance_cooling.efficiency)
    return None


def _capacity_constraints(
    t_out: np.ndarray,
    cap: np.ndarray,
    performance: PerformanceCurves,
    load_type: str,
) -> np.ndarray:
    """Per-unit thermal capacity [W] vs outdoor temperature, limited by OAT constraints."""
    temps = np.asarray(t_out, dtype=float)
    high_t = np.nonzero(temps > performance.constraints["max_temp_C"])
    low_t = np.nonzero(temps < performance.constraints["min_temp_C"])

    logger.debug(
        f"{len(high_t[0])} hours above AWHP {load_type} operating limit; "
        f"{len(low_t[0])} hours below AWHP {load_type} operating limit "
    )

    # replace capacities where temps are outside the HP's operating bounds with 0
    np.put(cap, high_t[0], [0])
    np.put(cap, low_t[0], [0])

    return cap


def _awhp_reference_capacity(
    e: Equipment,
    performance: PerformanceCurves,
    supply_t: float,
    load_type: str,
) -> float:
    """AWHP reference capacity [W] for sizing."""

    cap_type = {"heating": np.ndarray, "cooling": list}

    if isinstance(performance.capacity_W, cap_type[load_type]):
        if load_type == "heating":
            ref_temp_C = 0.0  # Conservative outdoor temperature for sizing

            # closest supply temperature to input (for reset, this defaults to the lowest)
            awhp_h_supply_temps_str = list(e.performance_heating.leaving_supply_t.keys())
            awhp_h_supply_temps = np.array(awhp_h_supply_temps_str, dtype=float)
            ref_supply_temp = awhp_h_supply_temps_str[
                np.argmin(np.abs(awhp_h_supply_temps - supply_t))
            ]

        elif load_type == "cooling":
            ref_temp_C = 30.0  # Conservative outdoor temperature for sizing
            ref_supply_temp = supply_t

        ref_capacity_W = e.performance[load_type].leaving_supply_t[ref_supply_temp].capacity_W

        cap_ref = interp_vector(
            e.performance[load_type].t_out_C,
            ref_capacity_W,
            np.array([ref_temp_C]),
        )[0]
    else:
        cap_ref = float(e.capacity_W)

    return cap_ref


def update_TES_charge(previous_charge: float, i: tuple[float], tes_size: float) -> float:
    """
    Calculate the TES charge [W] at the current timestep, given the previous charge, maximum charge,
    and the following values in the current hour:
    - i[0]: the loop (HHW or CHW) load
    - i[1]: the minimum charge, determined by the OAT-based reset
    - i[2]: the AWHP capacity, constrained by the control strategy
    - i[3]: the
    """
    delta = i[2] - i[0]  # available TES delta = HP capacity - hourly load
    if np.isnan(i[0]):
        # if nan load: carry forward previous tank charge
        charge = previous_charge
    else:
        # each hour: charge = previous charge + available delta, limited by 0 and max size
        charge = np.clip(previous_charge + delta, 0, tes_size)
        # load remaining after TES is loop load plus charge delta (if delta is -ve, this decreases load & vice versa)
        rem_load = i[0] + charge - previous_charge
        # if new charge is less than min. AND rem_load is less than awhp cap, add the extra capacity
        if charge < i[1] and rem_load < i[3]:
            deficit = i[1] - charge
            available_hp = i[3] - rem_load
            charge += min(deficit, available_hp)

    return charge


def loads_to_site_energy(
    load: StandardLoad,
    library: EquipmentLibrary,
    scenario_ids: str | list[str],
    detail: bool = True,
) -> pd.DataFrame:
    """
    Convert hourly heating/cooling loads to site energy (kWh_electricity and kWh_gas)
    using the selected equipment scenarios from the EquipmentLibrary.
    """
    # --- normalize input ---
    if isinstance(scenario_ids, str):
        scenario_ids = [scenario_ids]

    logger.info(
        f"Starting loads_to_site_energy: {len(scenario_ids)} scenarios, "
        f"{len(load.df)} hours, detail={detail}"
    )

    # ---- input data validation ----
    _equipment_data_validation(library, scenario_ids)

    results = []

    for scenario_id in scenario_ids:
        logger.info(f"Processing scenario: {scenario_id}")

        # ---- pull inputs ----
        df = load.df.copy()  # index = timestamp
        temps = df[Col.T_OUT_C.value].to_numpy()

        df[Col.HHW_W.value] = df[Col.HEATING_W.value]
        df[Col.CHW_W.value] = df[Col.COOLING_W.value]

        # Remainders in W_th
        df[Col.HHW_REM_W.value] = df[Col.HHW_W.value].copy()
        df[Col.CHW_REM_W.value] = df[Col.CHW_W.value].copy()

        # Outputs
        df[Col.ELEC_WH.value] = 0.0
        df[Col.GAS_WH.value] = 0.0

        # detail columns (create lazily; safer to pre-create as NaN for clarity)
        if detail:
            for c in [
                # TES
                Col.TES_OPERATE_AWHP.value,
                Col.TES_CHARGE_WH.value,
                Col.TES_CHARGE_DELTA_W.value,
                # HR WWHP
                Col.HR_HHW_W.value,
                Col.HR_CHW_W.value,
                Col.HR_COP_H.value,
                Col.HR_EAC_H_W.value,
                Col.HR_EAC_C_W.value,
                Col.ELEC_HR_WH.value,
                # AWHP Heating
                Col.AWHP_HHW_W.value,
                Col.AWHP_COP_H.value,
                Col.AWHP_CAP_H_W.value,
                Col.AWHP_NUM.value,
                Col.AWHP_NUM_R.value,
                Col.ELEC_AWHP_H_WH.value,
                Col.HHW_REM_W_NG_MODE.value,
                # Boiler
                Col.BOILER_NUM.value,
                Col.BOILER_HHW_W.value,
                Col.BOILER_EFF.value,
                Col.BOILER_EQ_CALC.value,
                Col.BOILER_CAP_W.value,
                Col.GAS_BOILER_WH.value,
                Col.BOILER_HHW_W_NG_MODE.value,
                Col.GAS_BOILER_WH_NG_MODE.value,
                Col.FUEL_SWITCHING.value,
                # Resistance heater
                Col.RES_HHW_W.value,
                Col.ELEC_RES_WH.value,
                # AWHP Cooling
                Col.AWHP_CHW_W.value,
                Col.AWHP_COP_C.value,
                Col.AWHP_CAP_C_W.value,
                Col.AWHP_NUM_C.value,
                Col.ELEC_AWHP_C_WH.value,
                # Electric chiller
                Col.CHILLER_CHW_W.value,
                Col.CHILLER_COP.value,
                Col.ELEC_CHILLER_WH.value,
            ]:
                df[c] = np.nan

        # ---- scenario ----
        scen = library.get_scenario(scenario_id)

        if scen.fuel_switching:
            df[Col.FUEL_SWITCHING.value] = True
        else:
            df[Col.FUEL_SWITCHING.value] = False

        # ---- awhp performance data ----
        # first step to allow TES operation
        if scen.awhp:
            awhp_h = library.get_equipment(scen.awhp)
            awhp_h_performance_model = scen.awhp_performance_model
            awhp_h_supply_t = np.array([scen.awhp_h_supply_t])

            awhp_sizing_priority = scen.awhp_sizing_priority if scen.awhp_use_cooling else "heating"
            awhp_sizing_mode = scen.awhp_sizing_mode
            awhp_sizing_value = scen.awhp_sizing_value

            awhp_h_performance = _heating_supply_temp_performance(
                awhp_h, awhp_h_supply_t, temps, awhp_h_performance_model
            )
            # print(awhp_h_performance)

            awhp_cap_h = _per_unit_heating_capacity_W(
                awhp_h, temps, awhp_h_performance, awhp_h_performance_model
            )

            if scen.awhp_use_cooling:
                awhp_c = library.get_equipment(scen.awhp)

                # we don't have any HPs with >1 CHWST, this can be edited later to match HHWST if needed
                # this extracts the first value and uses that performance data
                awhp_c_supply_t = next(iter(awhp_c.performance_cooling.leaving_supply_t.keys()))
                logger.debug(f"AWHP cooling water supply temperature: {awhp_c_supply_t}°C")

                awhp_c_performance = awhp_c.performance_cooling.leaving_supply_t[awhp_c_supply_t]
                awhp_cap_c = _per_unit_cooling_capacity_W(awhp_c, temps, awhp_c_performance)
                # print(awhp_c_performance)

        # =========================
        # Phase 1 - Load shifting with TES (optional)
        # =========================
        tes_loop = scen.tes_loop
        if tes_loop and scen.awhp:
            logger.debug("Phase 1: TES load shifting")

            if (awhp_sizing_mode == "fixed_num_units") or (
                awhp_sizing_mode in ["integer_sizing_peak_load", "fractional_sizing_peak_load"]
                and awhp_sizing_value != 1
            ):
                logger.warning(
                    "TES sizing and control logic assumes the AWHP is sized for 100% of peak load. "
                    "The current AWHP sizing selection will result in inaccurate TES capacity and operation."
                )

            # ---- sizing ----
            df_loads = load.df.copy()
            df_loads["date"] = df_loads.index.date

            if tes_loop == "awhp_driver":
                logger.debug(f"TES sizing priority = AWHP sizing basis, {awhp_sizing_priority}")
                if awhp_sizing_priority in ["heating", "cooling"]:
                    tes_loop = awhp_sizing_priority

                elif awhp_sizing_priority == "larger":
                    load_ref = {
                        "heating": df[Col.HHW_W.value].max(),
                        "cooling": df[Col.CHW_W.value].max(),
                    }
                    tes_loop = max(load_ref, key=load_ref.get)
                    logger.debug(f"Dominant load = {tes_loop}")

            if tes_loop == "heating":
                tes_sizing_load = Col.HEATING_W.value
                tes_remaining_load = Col.HHW_REM_W.value
                tes_awhp_performance = awhp_h_performance
                tes_awhp_cap = awhp_cap_h
                oat_constraint = "min"

            elif tes_loop == "cooling":
                tes_sizing_load = Col.COOLING_W.value
                tes_remaining_load = Col.CHW_REM_W.value
                tes_awhp_performance = awhp_c_performance
                tes_awhp_cap = awhp_cap_c
                oat_constraint = "max"

            # correct for conditions where if temp is nan, capacity interpolates to nan - set to zero
            tes_awhp_cap = np.where(np.isnan(tes_awhp_cap), 0, tes_awhp_cap)

            # find peak load day (day with largest total load)
            df_loads_oat_constraints = df_loads[
                (df_loads["t_out_C"].to_numpy() >= tes_awhp_performance.constraints["min_temp_C"])
                & (df_loads["t_out_C"].to_numpy() <= tes_awhp_performance.constraints["max_temp_C"])
            ]  # first filter out hours where HP doesn't operate

            df_peak = (
                df_loads_oat_constraints.groupby("date")
                .agg(
                    total_Wh=(tes_sizing_load, "sum"),
                    num_hrs=(tes_sizing_load, "size"),
                    min_oat=("t_out_C", "min"),
                    min_oat_timestamp=("t_out_C", "idxmin"),
                    max_oat=("t_out_C", "max"),
                    max_oat_timestamp=("t_out_C", "idxmax"),
                )
                .sort_values(by="total_Wh", ascending=False)
            )
            df_peak["min_oat_idx"] = df_loads.index.get_indexer(df_peak["min_oat_timestamp"])
            df_peak["max_oat_idx"] = df_loads.index.get_indexer(df_peak["max_oat_timestamp"])
            # use full day to size - filter out any days with less than 24 hrs
            df_peak = df_peak[df_peak["num_hrs"] == 24]

            # using index to determine peak oat and capacity to allow for HHWST reset control logic condition
            peak_oat = temps[df_peak[f"{oat_constraint}_oat_idx"].iloc[0]]
            peak_cap = tes_awhp_cap[df_peak[f"{oat_constraint}_oat_idx"].iloc[0]]

            peak_date = df_peak.head(n=1).index[0]
            df_peak_date = df_loads.loc[(df_loads["date"] == peak_date)].copy()

            # load leveling AWHP size = average of peak day loads
            tes_awhp_size = df_peak.iloc[0]["total_Wh"] / 24
            tes_awhp_num = tes_awhp_size / peak_cap
            tes_awhp_cap_avail = tes_awhp_cap * tes_awhp_num

            if scen.tes_sizing_mode == "fixed_Wh":
                TES_size = scen.tes_sizing_value

            elif scen.tes_sizing_mode == "load_leveling_factor":
                # TES delta = AWHP capacity - hourly load (discharging if load > AWHP cap, charging otherwise)
                df_peak_date["TES_charge_delta"] = tes_awhp_size - df_peak_date[tes_sizing_load]
                df_peak_date["TES_charging"] = np.where(
                    df_peak_date["TES_charge_delta"] > 0, df_peak_date["TES_charge_delta"], 0
                )
                df_peak_date["TES_discharging"] = np.where(
                    df_peak_date["TES_charge_delta"] < 0, df_peak_date["TES_charge_delta"], 0
                )
                # print(df_peak_date)

                df_TES_sums = df_peak_date[["TES_charging", "TES_discharging"]].agg("sum")
                TES_size = df_TES_sums["TES_charging"] * scen.tes_sizing_value

                if abs(df_TES_sums["TES_charging"] + df_TES_sums["TES_discharging"]) > 1:
                    logger.error(
                        f"Error in TES sizing: peak day charging ({df_TES_sums["TES_charging"]:,.0f} Wh) "
                        f"does not match peak day discharging ({df_TES_sums["TES_discharging"]:,.0f} Wh)"
                    )

            logger.debug(
                f"TES sizing: loop={tes_loop}, mode={scen.tes_sizing_mode}, value={scen.tes_sizing_value}, "
                f"peak day={peak_date} with {oat_constraint} OAT={peak_oat:.1f}°C, "
                f"TES capacity={TES_size:,.2f} Wh, with load leveling AWHP capacity={tes_awhp_size:,.2f} W ({tes_awhp_num:.2f} units)"
            )

            # ---- control ----
            tes_control = scen.tes_control
            logger.debug(f"TES control: {tes_control}")
            df[Col.TES_OPERATE_AWHP.value] = np.full_like(temps, True)  # for load leveling

            if tes_control in ["awhp_priority_hrs", "tank_priority_hrs"]:
                if tes_control == "awhp_priority_hrs":
                    # prioritize AWHP during provided hours
                    condition_on_peak = True
                    condition_off_peak = False
                elif tes_control == "tank_priority_hrs":
                    # prioritize tank during provided hours
                    condition_on_peak = False
                    condition_off_peak = True

                start_hr = scen.tes_peak_period_start
                end_hr = scen.tes_peak_period_end
                if end_hr < start_hr:  # e.g. 4pm - 2am
                    hr_condition = (df.index.hour >= start_hr) + (df.index.hour <= end_hr)
                else:  # e.g. 4pm - 9pm or 4pm - 4pm
                    hr_condition = (df.index.hour >= start_hr) & (df.index.hour <= end_hr)
                df[Col.TES_OPERATE_AWHP.value] = np.where(
                    hr_condition,
                    condition_on_peak,
                    condition_off_peak,
                )
                logger.debug(f"TES control priority period: hour {start_hr} to {end_hr}")

            # operating capacity = available capacity, set to 0 where constrained by control logic
            tes_awhp_cap_op = df[Col.TES_OPERATE_AWHP.value].to_numpy() * tes_awhp_cap_avail

            # define OAT-based charge limits
            if scen.tes_oat_reset_dT:
                if tes_loop == "heating":
                    oat_lim = [peak_oat, peak_oat + scen.tes_oat_reset_dT]
                    charge_lim = [1, 0]
                    # from 100% charge at the min. temp on the peak day
                    # to 0% charge at the min. temp + the provided range

                elif tes_loop == "cooling":
                    oat_lim = [peak_oat - scen.tes_oat_reset_dT, peak_oat]
                    charge_lim = [0, 1]
                    # from 100% charge at the max. temp on the peak day
                    # to 0% charge at the max. temp - the provided range

                logger.debug(
                    f"TES minimum charge reset: {charge_lim[0]*100}% charge at {oat_lim[0]:.1f}°C,"
                    f" {charge_lim[1]*100}% charge at {oat_lim[1]:.1f}°C"
                )

                min_tes_charge = interp_vector(oat_lim, charge_lim, temps) * TES_size
            else:
                # if no min charge reset, set to 0
                min_tes_charge = np.full_like(temps, 0)
            # print(pd.DataFrame(data = {"oat": temps, "min_frac": min_tes_charge / TES_size}).sort_values("oat").head(n=25))

            TES_charge = list(
                accumulate(
                    zip(
                        df[tes_sizing_load].to_numpy()[1:],  # loop (HHW or CHW) load
                        min_tes_charge[1:],  # minimum charge, determined by the OAT-based reset
                        tes_awhp_cap_op[1:],  # AWHP capacity, constrained by the control strategy
                        tes_awhp_cap_avail[1:],  # available AWHP capacity
                        strict=True,
                    ),
                    lambda total, element, tes_size=TES_size: update_TES_charge(
                        total, element, tes_size
                    ),
                    initial=TES_size,  # assume tank starts full
                )
            )
            df[Col.TES_CHARGE_WH.value] = TES_charge
            # delta = current - previous hour
            df[Col.TES_CHARGE_DELTA_W.value] = (
                TES_charge
                - df[Col.TES_CHARGE_WH.value].shift(1, fill_value=TES_charge[0]).to_numpy()
            )
            # update remaining load
            df[tes_remaining_load] += df[Col.TES_CHARGE_DELTA_W.value].to_numpy()
            # set to 0 if the value is very small to avoid very small sizing in subsequent calcs
            df[tes_remaining_load] = np.where(
                df[tes_remaining_load] > 1e-4, df[tes_remaining_load], 0
            )

            # debugging
            df_print = df.copy()[
                [
                    "t_out_C",
                    tes_sizing_load,
                    tes_remaining_load,
                    "TES_charge_Wh",
                    "TES_charge_delta_W",
                ]
            ]
            # df_print["hr"] = df_print.index.hour
            df_print["min_charge"] = min_tes_charge
            df_print["awhp_cap_op"] = tes_awhp_cap_op
            df_print["awhp_cap_avail"] = tes_awhp_cap_avail
            # print(
            #     df_print.loc[df.index.date == peak_date]
            # )  # .loc[(df.index.date == peak_date)] # .head(n=24) # - pd.Timedelta(days=5) #- delta 30*11+12 days is 2001-01-14 in denver

            # warning for any hours where AWHP would go over calculated load leveling size
            df_unmet = df.loc[
                # check if remaining load > calculated available AWHP capacity
                ((df[tes_remaining_load].to_numpy() - tes_awhp_cap_avail) > 1e-3)
                # filter out hours where HP wouldn't operate
                & (df["t_out_C"].to_numpy() >= tes_awhp_performance.constraints["min_temp_C"])
                & (df["t_out_C"].to_numpy() <= tes_awhp_performance.constraints["max_temp_C"])
            ]
            max_unmet_awhp_cap = df_unmet[tes_remaining_load].max()
            max_unmet_awhp_cap_diff = 100 * (max_unmet_awhp_cap - tes_awhp_size) / tes_awhp_size
            if len(df_unmet) > 0:
                logger.warning(
                    f"AWHP will exceed calculated load leveling capacity for {len(df_unmet)} hours. "
                    f"Maximum capacity will be {max_unmet_awhp_cap_diff:.1f}% larger = {max_unmet_awhp_cap:,.2f} W. "
                    f"Consider increasing the minimum charge reset temperature range."
                )
            # print(df_unmet)

            logger.debug("Phase 1 complete")

        # =========================
        # Phase 2 - HR WWHP (optional)
        # =========================
        if scen.hr_wwhp:
            logger.debug(f"Phase 2: HR WWHP using equipment '{scen.hr_wwhp}'")
            hr_wwhp = library.get_equipment(scen.hr_wwhp)

            hr_wwhp_h_performance_model = scen.hr_wwhp_performance_model
            logger.debug(f"HR WWHP performance calculation model: {hr_wwhp_h_performance_model}")

            hr_wwhp_supply_t = np.array([scen.hr_wwhp_h_supply_t])

            hr_wwhp_h_performance = _heating_supply_temp_performance(
                hr_wwhp, hr_wwhp_supply_t, temps, hr_wwhp_h_performance_model
            )

            plr_curve = _heat_recovery_plr_curve(hr_wwhp, hr_wwhp_h_performance)

            plr_curve = plr_curve.sort_values(by="cap", ascending=False).reset_index(drop=True)
            plr_curve["cap_h_to_cap_c"] = 1 - (
                1 / plr_curve["cop"]
            )  # conversion factor cooling capacity from heating_capacity
            plr_curve["cap_c"] = (
                plr_curve["cap"] * plr_curve["cap_h_to_cap_c"]
            )  # cooling capacity from heating capacity
            plr_curve["cop_c"] = cop_h_to_cop_c(
                plr_curve["cop"]
            )  # convert heating COP → cooling COP

            num_units = 1
            least_waste_heat = plr_curve.loc[plr_curve["cop"].idxmax()]
            max_cap_h = num_units * plr_curve["cap"].max()  # max heating capacity allowed by unit
            min_cap_h = plr_curve["cap"].min()  # min heating capacity allowed by unit

            # Simultaneous load potential (using least-waste-heat factor)
            heating_dominant = (
                df[Col.HHW_REM_W.value].to_numpy() * least_waste_heat["cap_h_to_cap_c"]
                >= df[Col.CHW_REM_W.value].to_numpy()
            )  # heating dominant if heat rejectable from HHW is greater than CHW

            # simult_base: no exhaust air coil - smaller of HHW and heat recoverable from CHW
            simult_base = np.minimum(
                df[Col.HHW_REM_W.value].to_numpy(),
                df[Col.CHW_REM_W.value].to_numpy() / least_waste_heat["cap_h_to_cap_c"],
            )

            # Simult_max: exhaust air coil used up to its full capacity
            simult_max = np.where(
                heating_dominant,
                # if heating dominant, simult load = smaller of HHW vs heat recoverable from CHW + EAHR capacity
                np.minimum(
                    df[Col.HHW_REM_W.value].to_numpy(),
                    (df[Col.CHW_REM_W.value].to_numpy() + scen.hr_eac_recovery_cap_W)
                    / least_waste_heat["cap_h_to_cap_c"],
                ),
                # if cooling dominant, simult load = smaller of HHW + EAHR capacity vs heat recoverable from CHW
                np.minimum(
                    df[Col.CHW_REM_W.value].to_numpy() / least_waste_heat["cap_h_to_cap_c"],
                    df[Col.HHW_REM_W.value].to_numpy() + scen.hr_eac_rejection_cap_W,
                ),
            )

            # simult_min: exhaust air coil used only to reach the HR WWHP min turndown
            simult_min = np.where(
                simult_base >= min_cap_h,
                simult_base,
                np.minimum(simult_max, min_cap_h),
            )

            simult_h = np.where(
                heating_dominant,
                # Heating dominant hours follow the heat recovery control
                simult_max if scen.hr_eac_recovery_control == "max_heat_recovery" else simult_min,
                # Cooling dominant hours follow the heat rejection control
                simult_max if scen.hr_eac_rejection_control == "max_heat_rejection" else simult_min,
            )

            # Actual HR WWHP heating output (within capacity limits)
            hr_out_h = np.where(
                np.minimum(max_cap_h, simult_h) >= min_cap_h,
                np.minimum(max_cap_h, simult_h),
                0.0,
            )

            # Interpolate COP at part load
            hr_cop_h = interp_vector(plr_curve["cap"], plr_curve["cop"], hr_out_h)

            # Cooling served derived from heating & COP
            hr_out_c = np.where(hr_cop_h > 0, hr_out_h * (1 - (1 / hr_cop_h)), 0.0)

            # Split total HRC output into building loads and exhaust air coil loads
            hr_hhw = np.minimum(hr_out_h, df[Col.HHW_REM_W.value].to_numpy())
            hr_chw = np.minimum(hr_out_c, df[Col.CHW_REM_W.value].to_numpy())
            eac_h = hr_out_h - hr_hhw
            eac_c = hr_out_c - hr_chw

            hr_hhw_no_eac = np.minimum(max_cap_h, simult_base)
            hr_hhw_no_eac = np.where(hr_hhw_no_eac >= min_cap_h, hr_hhw_no_eac, 0.0)

            eac_h_coverage = (
                100 * np.nansum(eac_h) / np.nansum(hr_out_h) if np.nansum(hr_out_h) > 0 else 0.0
            )
            eac_c_coverage = (
                100 * np.nansum(eac_c) / np.nansum(hr_out_c) if np.nansum(hr_out_c) > 0 else 0.0
            )

            logger.debug(
                f"Balancing heat rejection: control={scen.hr_eac_rejection_control}, "
                f"capacity={scen.hr_eac_rejection_cap_W:.1f} W, "
                f"covers {eac_h_coverage:.1f}% of HR WWHP heating"
            )
            logger.debug(
                f"Balancing heat recovery: control={scen.hr_eac_recovery_control}, "
                f"capacity={scen.hr_eac_recovery_cap_W:.1f} W, "
                f"covers {eac_c_coverage:.1f}% of HR WWHP cooling"
            )
            logger.debug(
                f"EAC effect on HR WWHP heating (no coil -> with coil): "
                f"{np.nansum(hr_hhw_no_eac) / 1000:.0f} -> {np.nansum(hr_hhw) / 1000:.0f} kWh"
            )

            # Electricity use
            elec_hr = np.where(hr_cop_h > 0, hr_out_h / hr_cop_h, 0.0)

            # add refrigerant information
            hr_wwhp_refrigerant = hr_wwhp.refrigerant if hr_wwhp.refrigerant else "Unknown"
            num_hours = len(df)  # Use actual data length (handles leap years)
            hr_wwhp_refrigerant_weight_kg = (
                (hr_wwhp.refrigerant_weight_g * 0.001) / num_hours
                if hr_wwhp.refrigerant_weight_g
                else 0.0
            )

            # GWP in kgCO2e/kgRefrig * weightRefrig in kg = kgCO2e Emissions (potential)
            hr_wwhp_refrigerant_gwp_kg = (  #! this is not effective emissions, just potential if leaked
                hr_wwhp.refrigerant_gwp * hr_wwhp_refrigerant_weight_kg
                if hr_wwhp.refrigerant_gwp
                else 0.0
            )

            if hr_wwhp_refrigerant_gwp_kg == 0:
                if hr_wwhp_refrigerant_weight_kg == 0:
                    logger.warning("HR WWHP refrigerant charge is 0.")
                else:
                    logger.warning("HR WWHP refrigerant GWP is 0.")

            # Apply results
            df[Col.MAX_CAP_H_HR_W.value] = max_cap_h  #! remove
            df[Col.MIN_CAP_H_HR_W.value] = min_cap_h  #! remove
            df[Col.SIMULT_H_HR_W.value] = simult_h  #! remove
            df[Col.HR_HHW_W.value] = hr_hhw
            df[Col.HR_CHW_W.value] = hr_chw
            df[Col.HR_COP_H.value] = hr_cop_h
            df[Col.HR_EAC_H_W] = eac_h
            df[Col.HR_EAC_C_W] = eac_c
            df[Col.ELEC_HR_WH.value] = elec_hr
            df[Col.ELEC_WH.value] += elec_hr
            df[Col.HHW_REM_W.value] -= hr_hhw
            df[Col.CHW_REM_W.value] -= hr_chw
            df[Col.HR_WWHP_REFRIGERANT.value] = hr_wwhp_refrigerant
            df[Col.HR_WWHP_REFRIGERANT_WEIGHT_KG.value] = hr_wwhp_refrigerant_weight_kg
            df[Col.HR_WWHP_REFRIGERANT_GWP.value] = hr_wwhp_refrigerant_gwp_kg

            hr_coverage_heating = (
                (np.nansum(hr_hhw) / np.nansum(df[Col.HHW_W.value])) * 100
                if np.nansum(df[Col.HHW_W.value]) > 0
                else 0
            )
            hr_coverage_cooling = (
                (np.nansum(hr_chw) / np.nansum(df[Col.CHW_W.value])) * 100
                if np.nansum(df[Col.CHW_W.value]) > 0
                else 0
            )
            logger.debug(
                f"Phase 2 complete: HR WWHP covers {hr_coverage_heating:.1f}% of heating load"
                f" and {hr_coverage_cooling:.1f}% of cooling load"
            )

        # =========================
        # Phase 3 - AWHP Heating
        # =========================
        if scen.awhp:
            logger.debug(f"Phase 3: AWHP Heating using equipment '{scen.awhp}'")

            logger.debug(f"AWHP performance calculation model: {awhp_h_performance_model}")

            awhp_cop_h = _per_unit_heating_cop(
                awhp_h, temps, awhp_h_performance, awhp_h_performance_model
            )

            # --- Sizing Logic ---
            redundancy = scen.awhp_redundancy

            # Determine reference capacity
            if awhp_sizing_priority == "heating":
                sizing_load = Col.HHW_REM_W.value
                cap_ref = _awhp_reference_capacity(
                    awhp_h, awhp_h_performance, awhp_h_supply_t, "heating"
                )

            elif awhp_sizing_priority == "cooling":
                sizing_load = Col.CHW_REM_W.value
                cap_ref = _awhp_reference_capacity(
                    awhp_c, awhp_c_performance, awhp_c_supply_t, "cooling"
                )

            elif awhp_sizing_priority == "larger" and awhp_sizing_mode in [
                "integer_sizing_peak_load",
                "fractional_sizing_peak_load",
            ]:
                cap_ref = {
                    Col.HHW_REM_W.value: _awhp_reference_capacity(
                        awhp_h, awhp_h_performance, awhp_h_supply_t, "heating"
                    ),
                    Col.CHW_REM_W.value: _awhp_reference_capacity(
                        awhp_c, awhp_c_performance, awhp_c_supply_t, "cooling"
                    ),
                }
                num = {
                    Col.HHW_REM_W.value: float(df[Col.HHW_REM_W.value].max())
                    * awhp_sizing_value
                    / cap_ref[Col.HHW_REM_W.value],
                    Col.CHW_REM_W.value: float(df[Col.CHW_REM_W.value].max())
                    * awhp_sizing_value
                    / cap_ref[Col.CHW_REM_W.value],
                }
                sizing_load = max(num, key=num.get)
                cap_ref = cap_ref[sizing_load]

                logger.debug(f"{sizing_load} drives AWHP sizing.")

            # Determine number of units
            if awhp_sizing_mode in [
                "integer_sizing_peak_load",
                "fractional_sizing_peak_load",
            ]:
                # Fraction of peak load at reference temperature
                peak_load_W = float(df[sizing_load].max())
                target_load_W = peak_load_W * awhp_sizing_value

                if awhp_sizing_mode == "integer_sizing_peak_load":
                    awhp_num = np.ceil(target_load_W / cap_ref)
                    awhp_num = int(max(1, awhp_num))  # Ensure at least one unit
                else:
                    awhp_num = target_load_W / cap_ref

            elif awhp_sizing_mode == "fixed_num_units":
                awhp_num = np.ceil(awhp_sizing_value)
                awhp_num = int(max(1, awhp_num))  # Ensure at least one unit

            awhp_num = max(awhp_num, 0)

            # --- Redundancy Logic ---
            awhp_num_r = awhp_num + redundancy

            logger.debug(
                f"AWHP sizing: priority={awhp_sizing_priority}, mode={awhp_sizing_mode}, value={awhp_sizing_value}, "
                f"units={awhp_num:.2f}, with {redundancy} redundant = {awhp_num_r:.2f} total"
            )

            # capacity calculations use the original sizing number
            cap_total_h_W = awhp_cap_h * awhp_num
            served_h_W = np.minimum(df[Col.HHW_REM_W.value].to_numpy(), cap_total_h_W)
            elec_h_Wh = served_h_W / awhp_cop_h

            if scen.fuel_switching:
                df[Col.HHW_REM_W_NG_MODE.value] = df[Col.HHW_REM_W.value].to_numpy()
                # store remaining HHW load before it gets updated (in case there is heat recovery preceding)

            # add refrigerant information
            awhp_refrigerant = awhp_h.refrigerant if awhp_h.refrigerant else "Unknown"
            num_hours = len(df)  # Use actual data length (handles leap years)
            total_awhp_refrigerant_weight_kg = (
                awhp_h.refrigerant_weight_g
                * 0.001
                * awhp_num_r
                / num_hours  # emissions calculations use the redundancy sizing number
                if awhp_h.refrigerant_weight_g
                else 0.0
            )

            total_awhp_refrigerant_gwp_kg = (
                awhp_h.refrigerant_gwp * total_awhp_refrigerant_weight_kg
                if awhp_h.refrigerant_gwp
                else 0.0
            )

            if total_awhp_refrigerant_gwp_kg == 0:
                if total_awhp_refrigerant_weight_kg == 0:
                    logger.warning("AWHP refrigerant charge is 0.")
                else:
                    logger.warning("AWHP refrigerant GWP is 0.")

            df[Col.AWHP_HHW_W.value] = served_h_W
            df[Col.AWHP_CAP_H_W.value] = cap_total_h_W
            df[Col.AWHP_COP_H.value] = awhp_cop_h
            df[Col.ELEC_AWHP_H_WH.value] = elec_h_Wh
            df[Col.ELEC_WH.value] += elec_h_Wh
            df[Col.HHW_REM_W.value] -= served_h_W
            df[Col.AWHP_NUM.value] = float(awhp_num)
            df[Col.AWHP_NUM_R.value] = float(awhp_num_r)
            df[Col.AWHP_REFRIGERANT.value] = awhp_refrigerant
            df[Col.AWHP_REFRIGERANT_WEIGHT_KG.value] = total_awhp_refrigerant_weight_kg
            df[Col.AWHP_REFRIGERANT_GWP.value] = total_awhp_refrigerant_gwp_kg

            awhp_h_coverage = (
                (np.nansum(served_h_W) / np.nansum(df[Col.HHW_W.value])) * 100
                if np.nansum(df[Col.HHW_W.value]) > 0
                else 0
            )
            logger.debug(f"Phase 3 complete: AWHP covers {awhp_h_coverage:.1f}% of heating load")

        # =========================
        # Phase 4 - Boiler (optional)
        # =========================
        backup_heating = library.get_equipment(scen.backup_heating)
        if backup_heating.fuel == "natural_gas":
            eff = _constant_heating_efficiency(backup_heating)
            logger.debug(f"Phase 4: Boiler '{backup_heating.eq_id}' with efficiency={eff}")

            boiler_served_W = df[Col.HHW_REM_W].to_numpy()
            gas_Wh = boiler_served_W / eff

            if scen.fuel_switching:
                # create intermediate columns to store boiler HHW and gas usage if AWHP did not operate (i.e., NG mode)
                df[Col.BOILER_HHW_W_NG_MODE.value] = df[Col.HHW_REM_W_NG_MODE.value]
                gas_Wh_NG_mode = df[Col.HHW_REM_W_NG_MODE.value] / eff
                df[Col.GAS_BOILER_WH_NG_MODE.value] = gas_Wh_NG_mode

            df[Col.BOILER_HHW_W.value] = boiler_served_W
            df[Col.GAS_BOILER_WH.value] = gas_Wh
            df[Col.BOILER_EFF.value] = eff
            df[Col.GAS_WH.value] += gas_Wh
            df[Col.HHW_REM_W.value] -= boiler_served_W
            # boiler sizing information
            df[Col.BOILER_EQ_CALC.value] = backup_heating.eq_calc_type
            df[Col.BOILER_CAP_W.value] = backup_heating.capacity_W

            if scen.fuel_switching:
                logger.debug("Phase 4 complete")
                # boiler coverage calculation would be incorrect for fuel switching so skipped here
            else:
                boiler_coverage = (
                    (np.nansum(df[Col.BOILER_HHW_W.value]) / np.nansum(df[Col.HHW_W.value])) * 100
                    if np.nansum(df[Col.HHW_W.value]) > 0
                    else 0
                )
                logger.debug(
                    f"Phase 4 complete: Boiler covers {boiler_coverage:.1f}% of heating load"
                )

        # =========================
        # Phase 5 - Electric resistance (if heating remains)
        # =========================
        remaining_h_W = df[Col.HHW_REM_W.value].to_numpy()
        if np.any(remaining_h_W > 1e-9):
            elec_res_Wh = remaining_h_W  # COP = 1

            # log warning if any heating remains
            remaining_kWh = np.nansum(remaining_h_W) / 1000
            elec_res_coverage = (
                (np.nansum(remaining_h_W) / np.nansum(df[Col.HHW_W.value])) * 100
                if np.nansum(df[Col.HHW_W.value]) > 0
                else 0
            )
            logger.warning(
                f"Phase 5: Electric resistance backup required - "
                f"{remaining_kWh:.1f} kWh ({elec_res_coverage:.1f}% of heating load) unmet by HR/AWHP/Boiler"
            )
            if np.nansum(df[Col.GAS_BOILER_WH.value]) != 0:
                logger.warning("Both gas and electric backup heating equipment are being used.")

            resheater_peak_served_W = np.nanmax(elec_res_Wh)
            # sizing logic
            if backup_heating.eq_calc_type == "generic":
                # generic equipment - do not account for space, electric capacity, etc.
                resheater_num = 0
            else:
                # specific equipment model
                resheater_cap = backup_heating.capacity_W
                resheater_num = np.ceil(resheater_peak_served_W / resheater_cap)
                resheater_num = max(resheater_num, 1)  # ensure at least one unit

                logger.debug(f"Electric resistance heater sizing: {resheater_num:.0f} units")

            df[Col.RES_HHW_W.value] = remaining_h_W
            df[Col.ELEC_RES_WH.value] = elec_res_Wh
            df[Col.ELEC_WH.value] += elec_res_Wh
            df[Col.HHW_REM_W.value] = 0.0

        # =========================
        # Phase 6 - AWHP Cooling
        # =========================
        if scen.awhp and scen.awhp_use_cooling:
            logger.debug(f"Phase 6: AWHP Cooling with {awhp_num:.2f} units")

            awhp_cop_c = _per_unit_cooling_cop(awhp_c, temps, awhp_c_performance)

            # assuming that AWHPs all have 50% turndown (2 compressors)
            awhp_turndown = 0.5
            num_compressors = awhp_num / awhp_turndown
            # calculate number of "compressors" used to serve heating load
            num_compressors_h = np.maximum(
                0, np.ceil(num_compressors * df[Col.AWHP_HHW_W.value] / df[Col.AWHP_CAP_H_W.value])
            )
            num_compressors_h[np.isnan(num_compressors_h)] = (
                0  # for hours where AWHP heating capacity is 0
            )
            # remaining compressors can serve cooling load
            num_compressors_c = np.maximum(0, num_compressors - num_compressors_h)
            awhp_num_c = (
                num_compressors_c * awhp_turndown
            )  # number of compressors available to operate in cooling

            cap_total_c_W = awhp_cap_c * awhp_num_c
            served_c_W = np.minimum(df[Col.CHW_REM_W.value].to_numpy(), cap_total_c_W)

            # Compute electricity only where cooling is served
            elec_c_Wh = served_c_W / awhp_cop_c
            df[Col.AWHP_CHW_W.value] = served_c_W
            df[Col.AWHP_CAP_C_W.value] = cap_total_c_W
            df[Col.AWHP_COP_C.value] = awhp_cop_c
            df[Col.ELEC_AWHP_C_WH.value] = elec_c_Wh
            df[Col.ELEC_WH.value] += elec_c_Wh
            df[Col.CHW_REM_W.value] -= served_c_W
            df[Col.AWHP_NUM_C] = awhp_num_c

            awhp_c_coverage = (
                (np.nansum(served_c_W) / np.nansum(df[Col.CHW_W.value])) * 100
                if np.nansum(df[Col.CHW_W.value]) > 0
                else 0
            )
            logger.debug(f"Phase 6 complete: AWHP covers {awhp_c_coverage:.1f}% of cooling load")

        # =========================
        # Phase 7 - Electric chiller fallback
        # =========================
        if df[Col.CHW_REM_W.value].sum() > 1e-9:
            remaining_c_kWh = df[Col.CHW_REM_W.value].sum() / 1000
            chiller_cop = 5.0  # default
            if scen.chiller:
                logger.debug(
                    f"Phase 7: Chiller '{scen.chiller}' handling {remaining_c_kWh:.1f} kWh remaining cooling"
                )
                chl = library.get_equipment(scen.chiller)
                # prefer explicit efficiency (treat as COP for chiller), otherwise try COP curve
                eff = _constant_cooling_efficiency(chl)
                if eff and eff > 0:
                    chiller_cop = eff
                else:
                    logger.warning(
                        f"Phase 7: Using default chiller COP={chiller_cop} for {remaining_c_kWh:.1f} kWh - no chiller specified"
                    )
                    cop_curve = _per_unit_cooling_cop(chl, temps)  # could be array
                    if not np.isnan(cop_curve).all():
                        # if a curve exists, use the hourly values
                        served_W = df[Col.CHW_REM_W.value].to_numpy()
                        elec_Wh = served_W / cop_curve
                        df[Col.CHILLER_CHW_W.value] = served_W
                        df[Col.ELEC_CHILLER_WH.value] = elec_Wh
                        df[Col.ELEC_WH.value] += elec_Wh
                        df[Col.CHILLER_COP.value] = cop_curve
                        df[Col.CHW_REM_W.value] = 0.0
                        # finalize and return
                        cols = _finalize_columns(df, detail)
                        return df[cols]

            # scalar COP path
            served_W = df[Col.CHW_REM_W.value].to_numpy()
            elec_Wh = served_W / chiller_cop

            chl_peak_served_W = np.nanmax(served_W)
            # sizing logic
            if chl.eq_calc_type == "generic":
                # generic equipment - do not account for refrigerant, space, electric capacity, etc.
                chl_num = 0
            else:
                # specific equipment model
                # assumes fixed capacity, edit for curves later
                chl_cap = chl.capacity_W
                chl_num = np.ceil(chl_peak_served_W / chl_cap)
                chl_num = max(chl_num, 1)  # ensure at least one unit

                logger.debug(f"Chiller sizing: {chl_num:.0f} units")

            # add refrigerant information
            chiller_refrigerant = chl.refrigerant if chl.refrigerant else "Unknown"
            num_hours = len(df)  # Use actual data length (handles leap years)

            chiller_refrigerant_weight_kg = (
                chl.refrigerant_weight_g * 0.001 * chl_num / num_hours
                if chl.refrigerant_weight_g
                else 0.0
            )

            chiller_refrigerant_gwp_kg = (
                chl.refrigerant_gwp * chiller_refrigerant_weight_kg if chl.refrigerant_gwp else 0.0
            )

            # this will produce a warning if generic equipment is used
            if chiller_refrigerant_gwp_kg == 0:
                if chiller_refrigerant_weight_kg == 0:
                    logger.warning("Chiller refrigerant charge is 0.")
                else:
                    logger.warning("Chiller refrigerant GWP is 0.")

            if detail:
                df[Col.CHILLER_CHW_W.value] = served_W
                df[Col.ELEC_CHILLER_WH.value] = elec_Wh
                df[Col.CHILLER_COP.value] = chiller_cop

            df[Col.ELEC_WH.value] += elec_Wh
            df[Col.CHW_REM_W.value] = 0.0
            df[Col.CHILLER_REFRIGERANT.value] = chiller_refrigerant
            df[Col.CHILLER_REFRIGERANT_WEIGHT_KG.value] = chiller_refrigerant_weight_kg
            df[Col.CHILLER_REFRIGERANT_GWP.value] = chiller_refrigerant_gwp_kg

            chl_coverage = (
                (np.nansum(served_W) / np.nansum(df[Col.CHW_W.value])) * 100
                if np.nansum(df[Col.CHW_W.value]) > 0
                else 0
            )
            logger.debug(f"Phase 7 complete: Chiller covers {chl_coverage:.1f}% of cooling load")

            df = df.round(4)

        # ---- finalize ----
        cols = _finalize_columns(df, detail)

        df = df[cols]
        df[Col.EQ_SCEN_ID.value] = scenario_id  # tag scenario
        df[Col.EQ_SCEN_NAME.value] = library.get_scenario(scenario_id).eq_scen_name

        logger.info(f"Completed loads_to_site for {scenario_id}")

        results.append(df)

    return pd.concat(results, axis=0, ignore_index=False)


def _finalize_columns(df: pd.DataFrame, detail: bool) -> list[str]:
    """Return a clean column order for output."""
    base = [
        Col.T_OUT_C.value,
        Col.HEATING_W.value,
        Col.COOLING_W.value,
        Col.ELEC_WH.value,
        Col.GAS_WH.value,
    ]
    if not detail:
        return base

    detail_cols = [
        Col.HHW_W.value,
        Col.CHW_W.value,
        Col.TES_OPERATE_AWHP.value,
        Col.TES_CHARGE_WH.value,
        Col.TES_CHARGE_DELTA_W.value,
        Col.HR_HHW_W.value,
        Col.HR_CHW_W.value,
        Col.HR_COP_H.value,
        Col.MAX_CAP_H_HR_W.value,
        Col.MIN_CAP_H_HR_W.value,
        Col.SIMULT_H_HR_W.value,
        Col.HR_EAC_H_W.value,
        Col.HR_EAC_C_W.value,
        Col.ELEC_HR_WH.value,
        Col.HR_WWHP_REFRIGERANT.value,
        Col.HR_WWHP_REFRIGERANT_WEIGHT_KG.value,
        Col.HR_WWHP_REFRIGERANT_GWP.value,
        Col.AWHP_NUM.value,
        Col.AWHP_NUM_R.value,
        Col.AWHP_CAP_H_W.value,
        Col.AWHP_COP_H.value,
        Col.AWHP_HHW_W.value,
        Col.ELEC_AWHP_H_WH.value,
        Col.AWHP_REFRIGERANT.value,
        Col.AWHP_REFRIGERANT_WEIGHT_KG.value,
        Col.AWHP_REFRIGERANT_GWP.value,
        Col.BOILER_NUM.value,
        Col.BOILER_EFF.value,
        Col.BOILER_HHW_W.value,
        Col.BOILER_HHW_W_NG_MODE.value,
        Col.BOILER_EQ_CALC.value,
        Col.BOILER_CAP_W.value,
        Col.GAS_BOILER_WH.value,
        Col.GAS_BOILER_WH_NG_MODE.value,
        Col.FUEL_SWITCHING.value,
        Col.RES_HHW_W.value,
        Col.ELEC_RES_WH.value,
        Col.AWHP_NUM_C.value,
        Col.AWHP_CAP_C_W.value,
        Col.AWHP_COP_C.value,
        Col.AWHP_CHW_W.value,
        Col.ELEC_AWHP_C_WH.value,
        Col.CHILLER_COP.value,
        Col.CHILLER_CHW_W.value,
        Col.ELEC_CHILLER_WH.value,
        Col.CHILLER_REFRIGERANT.value,
        Col.CHILLER_REFRIGERANT_WEIGHT_KG.value,
        Col.CHILLER_REFRIGERANT_GWP.value,
    ]
    # only include those that actually exist
    detail_cols = [c for c in detail_cols if c in df.columns]
    return base + detail_cols


def site_to_source(
    df_loads: pd.DataFrame,
    metadata: Metadata,
) -> pd.DataFrame:
    """
    Convert site energy data (from loads_to_site) into source emissions
    using StandardEmissions data and user EmissionsScenario settings.
    """

    logger.info(
        f"Starting site_to_source: {len(df_loads)} rows of site energy data, "
        f"{len(metadata.list_emission_scenarios())} emission scenarios"
    )

    results = []

    for em_scen_id in metadata.list_emission_scenarios():
        logger.debug(
            f"Processing emission scenario: {em_scen_id}, year={metadata[em_scen_id].year}"
        )

        em_scen = metadata[em_scen_id]
        annual_refrig_leakage_percent = float(em_scen.annual_refrig_leakage_percent)
        gas_emissions_rate = float(em_scen.ng_emission_rate_gCO2e_per_kWh)

        # extract date components from loads (keep original year for timestamp reconstruction)
        base = df_loads.copy()
        base[Col.YEAR.value] = base.index.year  # Keep original load data year
        base[Col.MONTH.value] = base.index.month
        base[Col.DAY.value] = base.index.day
        base[Col.HOUR.value] = base.index.hour
        base[Col.DOY.value] = base.index.dayofyear

        if em_scen.elec_emission_source in [
            "Marginal (Cambium, Long-run)",
            "Marginal (Cambium, Short-run)",
            "Average (Cambium)",
        ]:
            emissions_data = get_emissions_data(metadata[em_scen_id])
            logger.debug(
                f"Cambium grid emissions: Loaded {len(emissions_data.df)} emission data rows"
            )

            # collapse emissions to month-hour averages
            emissions_data.df[Col.MONTH.value] = emissions_data.df.index.month
            emissions_data.df[Col.HOUR.value] = emissions_data.df.index.hour
            group_cols = [Col.MONTH.value, Col.HOUR.value]

            if em_scen.elec_emission_source == "Average (Cambium)":
                # all rates are in gCO2e/kWh
                if em_scen.emission_type == "Combustion only":
                    emissions_data.df[Col.ELEC_EMISSIONS_RATE_G_PER_KWH] = emissions_data.df[
                        Col.AER_LOAD_CO2E_C.value
                    ]
                elif em_scen.emission_type == "Includes pre-combustion":
                    emissions_data.df[Col.ELEC_EMISSIONS_RATE_G_PER_KWH] = (
                        emissions_data.df[Col.AER_LOAD_CO2E_C.value]
                        + emissions_data.df[Col.AER_LOAD_CO2E_P.value]
                    )
                else:
                    raise ValueError(f"Invalid emissions_type: {em_scen.emission_type}")

                df_em = (
                    emissions_data.df.groupby(group_cols)[
                        [
                            Col.ELEC_EMISSIONS_RATE_G_PER_KWH,
                            Col.AER_LOAD_CO2E_C.value,
                            Col.AER_LOAD_CO2E_P.value,
                            Col.AER_LOAD_CO2E.value,
                        ]
                    ]
                    .mean()
                    .reset_index()
                )
            else:
                if em_scen.elec_emission_source == "Marginal (Cambium, Long-run)":
                    shortrun_weighting = 0
                elif em_scen.elec_emission_source == "Marginal (Cambium, Short-run)":
                    shortrun_weighting = 1
                emissions_data.df[Col.SHORTRUN_WEIGHTING.value] = shortrun_weighting

                # all rates are in gCO2e/kWh
                if em_scen.emission_type == "Combustion only":
                    emissions_data.df[Col.ELEC_EMISSIONS_RATE_G_PER_KWH] = (
                        emissions_data.df[Col.LRMER_CO2E_C.value] * (1 - shortrun_weighting)
                    ) + (emissions_data.df[Col.SRMER_CO2E_C.value] * shortrun_weighting)
                elif em_scen.emission_type == "Includes pre-combustion":
                    emissions_data.df[Col.ELEC_EMISSIONS_RATE_G_PER_KWH] = (
                        (
                            emissions_data.df[Col.LRMER_CO2E_C.value]
                            + emissions_data.df[Col.LRMER_CO2E_P.value]
                        )
                        * (1 - shortrun_weighting)
                    ) + (
                        (
                            emissions_data.df[Col.SRMER_CO2E_C.value]
                            + emissions_data.df[Col.SRMER_CO2E_P.value]
                        )
                        * shortrun_weighting
                    )
                else:
                    raise ValueError(f"Invalid emissions_type: {em_scen.emission_type}")

                df_em = (
                    emissions_data.df.groupby(group_cols)[
                        [
                            Col.ELEC_EMISSIONS_RATE_G_PER_KWH,
                            Col.LRMER_CO2E_C.value,
                            Col.LRMER_CO2E_P.value,
                            Col.LRMER_CO2E.value,
                            Col.SRMER_CO2E_C.value,
                            Col.SRMER_CO2E_P.value,
                            Col.SRMER_CO2E.value,
                            Col.SHORTRUN_WEIGHTING.value,
                        ]
                    ]
                    .mean()
                    .reset_index()
                )

            # expand loads with this year's emissions
            merged = base.merge(df_em, on=[Col.MONTH.value, Col.HOUR.value], how="left")

            nan_count = merged[Col.ELEC_EMISSIONS_RATE_G_PER_KWH].isna().sum()
            if nan_count > 0:
                logger.warning(f"Merge produced {nan_count} rows with missing emission rates")

            # Note: Keep original load data year (already extracted above) for timestamp
            # reconstruction. This avoids Feb 29 errors when leap year load data is
            # used with non-leap emission scenario years. Emissions are still correct
            # because they're matched by month+hour pattern.

        elif em_scen.elec_emission_source == "Constant (User-provided)":
            elec_avg_emission_rate = em_scen.elec_avg_emission_rate_gCO2e_per_kWh
            if elec_avg_emission_rate is not None and elec_avg_emission_rate >= 0:
                logger.debug(f"Constant grid emissions rate: {elec_avg_emission_rate} gCO2e/kWh")

                merged = base.copy()
                merged[Col.ELEC_EMISSIONS_RATE_G_PER_KWH] = float(elec_avg_emission_rate)
            else:
                raise ValueError("Provide a valid input value for constant grid emissions rate.")

        else:
            raise ValueError(f"Invalid elec_emissions_source: {em_scen.elec_emission_source}")

        ## fuel switching logic
        emissions_intensity_HP = (
            merged[Col.ELEC_EMISSIONS_RATE_G_PER_KWH.value] / merged[Col.AWHP_COP_H.value]
        )
        emissions_intensity_NG = gas_emissions_rate / merged[Col.BOILER_EFF.value]
        NG_mode = (
            merged[Col.FUEL_SWITCHING.value].to_numpy()  # only evaluate if fuel switching is true
            & (
                emissions_intensity_HP > emissions_intensity_NG
            )  # disable HP if electricity emissions intensity is higher
        )

        # print number of fuel switching hours
        df_fuel_switching = merged.copy()
        df_fuel_switching["NG_mode"] = NG_mode
        df_fuel_switching = (
            df_fuel_switching[
                [Col.EQ_SCEN_ID.value, Col.EQ_SCEN_NAME.value, Col.FUEL_SWITCHING.value, "NG_mode"]
            ]
            .groupby([Col.EQ_SCEN_ID.value, Col.EQ_SCEN_NAME.value, Col.FUEL_SWITCHING.value])
            .agg(NG_mode_hours=("NG_mode", "sum"), total_hours=("NG_mode", "size"))
            .reset_index()
        )
        logger.debug(f"Fuel switching operation:\n {df_fuel_switching}")

        # update AWHP and electricity total
        merged.loc[NG_mode, Col.ELEC_WH.value] -= merged[Col.ELEC_AWHP_H_WH.value][NG_mode]
        merged.loc[NG_mode, Col.ELEC_AWHP_H_WH.value] = 0.0
        merged.loc[NG_mode, Col.AWHP_HHW_W.value] = 0.0

        # update boiler and gas total
        merged.loc[NG_mode, Col.GAS_WH.value] += (
            merged[Col.GAS_BOILER_WH_NG_MODE.value][NG_mode]
            - merged[Col.GAS_BOILER_WH.value][NG_mode]
        )
        # boilers are the only gas consuming equipment, but this logic included for consistency
        merged.loc[NG_mode, Col.BOILER_HHW_W.value] = merged[Col.BOILER_HHW_W_NG_MODE.value][
            NG_mode
        ]
        merged.loc[NG_mode, Col.GAS_BOILER_WH.value] = merged[Col.GAS_BOILER_WH_NG_MODE.value][
            NG_mode
        ]

        ## boiler sizing, after gas has been updated
        # determine peak boiler load for each equipment scenario
        df_peak_hhw = (
            merged[[Col.EQ_SCEN_ID.value, Col.BOILER_HHW_W.value]]
            .groupby([Col.EQ_SCEN_ID.value])
            .max()
            .reset_index()
        )
        df_peak_hhw = df_peak_hhw.rename(columns={"boiler_hhw_W": "boiler_peak_hhw_W"})
        final_df = merged.merge(df_peak_hhw, on=[Col.EQ_SCEN_ID.value], how="left")

        specific_scen = final_df[Col.BOILER_EQ_CALC.value] == "specific"
        final_df.loc[~specific_scen, Col.BOILER_NUM.value] = (
            0.0  # 0 for generic equipment - do not account for space, electricaL capacity, etc.
        )
        final_df.loc[specific_scen, Col.BOILER_NUM.value] = np.maximum(
            1,
            np.ceil(
                final_df["boiler_peak_hhw_W"][specific_scen]
                / final_df[Col.BOILER_CAP_W.value][specific_scen]
            ),
        )
        final_df = final_df.drop(
            [
                Col.BOILER_HHW_W_NG_MODE.value,
                Col.GAS_BOILER_WH_NG_MODE.value,
                Col.BOILER_EQ_CALC.value,
                Col.FUEL_SWITCHING.value,
                "boiler_peak_hhw_W",
            ],
            axis=1,
        )

        ## emissions calculations
        # electricity emissions
        final_df[Col.ELEC_EMISSIONS_KG_CO2E.value] = (
            final_df[Col.ELEC_WH.value]
            * final_df[Col.ELEC_EMISSIONS_RATE_G_PER_KWH.value]
            / 1_000_000  #! make cleaner
        )

        # gas emissions
        if Col.GAS_WH.value in final_df.columns:
            final_df[Col.GAS_EMISSIONS_KG_CO2E.value] = (
                gas_emissions_rate * final_df[Col.GAS_WH.value] / 1_000_000
            )
        else:
            final_df[Col.GAS_EMISSIONS_KG_CO2E.value] = 0.0

        # refrigerant emissions
        refrig_cols = [
            Col.HR_WWHP_REFRIGERANT_GWP.value,
            Col.AWHP_REFRIGERANT_GWP.value,
            Col.CHILLER_REFRIGERANT_GWP.value,
        ]

        existing_refrig_cols = [c for c in refrig_cols if c in final_df.columns]

        if existing_refrig_cols:
            # Compute the total refrigerant emissions inventory by summing available columns
            final_df[Col.TOTAL_REFRIG_GWP_KG.value] = final_df[existing_refrig_cols].sum(axis=1)
        else:
            # If none exist, default to zero
            final_df[Col.TOTAL_REFRIG_GWP_KG.value] = 0.0

        final_df[Col.TOTAL_REFRIG_EMISSIONS_KG_CO2E.value] = (
            final_df[Col.TOTAL_REFRIG_GWP_KG.value] * annual_refrig_leakage_percent
        )

        # DEBUGGING CODE TO IDENTIFY BAD TIMESTAMPS
        # # 1. Build the same argument you pass into to_datetime
        # arg = merged[["year", "month", "day", "hour"]].copy()  # adjust cols as needed

        # # 2. Try converting with errors="coerce" to get NaT for bad rows
        # ts = pd.to_datetime(arg, errors="coerce")

        # # 3. Find the rows that failed
        # bad_rows = merged[ts.isna()]

        # print(bad_rows[["year", "month", "day", "hour"]].head())

        final_df[Col.TIMESTAMP.value] = pd.to_datetime(
            final_df[[Col.YEAR.value, Col.MONTH.value, Col.DAY.value, Col.HOUR.value]]
        )

        final_df = final_df.drop(
            columns=[Col.MONTH.value, Col.DAY.value, Col.DOY.value, Col.HOUR.value]
        ).set_index(Col.TIMESTAMP.value)

        final_df[Col.TOTAL_EMISSIONS_KG_CO2E.value] = (
            final_df[Col.ELEC_EMISSIONS_KG_CO2E.value]
            + final_df[Col.GAS_EMISSIONS_KG_CO2E.value]
            + final_df[Col.TOTAL_REFRIG_EMISSIONS_KG_CO2E.value]
        )

        final_df[Col.EM_SCEN_ID.value] = em_scen_id  # tag scenario

        results.append(final_df)

        total_emissions_kg = final_df[Col.TOTAL_EMISSIONS_KG_CO2E.value].sum()
        logger.info(
            f"Completed site_to_source for {em_scen_id}, "
            f"total emissions={total_emissions_kg:.0f} kg CO2e"
        )

    return pd.concat(results, axis=0, ignore_index=False)
