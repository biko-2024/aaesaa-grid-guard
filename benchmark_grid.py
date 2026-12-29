"""Synthetic & stress benchmarks evaluating grid anomaly detection strategies.

Includes two evaluations:
  1. Clean 4-scenario benchmark (Normal, Voltage Sag/Surge, Cable Cut, Overload)
  2. Stress benchmark with borderline/realistic anomalies (brownouts, gradual
     illegal-tap theft on LED poles, transient sags, normal EV load swings)
     comparing three detectors:
       - Thresholds-Only (hard physical limits only)
       - Welford-Only (rolling Z-score only)
       - Hybrid (rules + Welford Z-score)

Saves complete results to benchmark_results.json.
"""

from __future__ import annotations

import json
import random
import statistics
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from grid_anomaly_detector import HybridAnomalyDetector, SlidingWelford
from telemetry_simulator import SmartPoleSimulator, default_pole_fleet

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_JSON = BASE_DIR / "benchmark_results.json"

SCENARIO_PLAN = [
    ("normal", "Normal Operation", 20, "normal"),
    ("voltage_sag_surge", "Voltage Sag/Surge", 12, "Voltage Sag/Surge"),
    ("cable_cut", "Cable Cut / Outage", 12, "Sudden Outage / Cable Cut"),
    ("overload", "Overload / Power Theft Spike", 12, "Overload Spike"),
]


def _safe_div(num: float, den: float) -> float:
    return num / den if den > 0 else 0.0


def _compute_metrics(tp: int, fp: int, fn: int, tn: int) -> Dict[str, float]:
    precision = _safe_div(tp, tp + fp)
    recall = _safe_div(tp, tp + fn)
    f1 = _safe_div(2.0 * precision * recall, precision + recall)
    fpr = _safe_div(fp, fp + tn)
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "false_positive_rate": round(fpr, 4),
    }


def run_benchmark(seed: int = 42, warmup_steps: int = 25) -> Dict[str, object]:
    """Run clean 4-scenario evaluation on HybridAnomalyDetector."""
    sim = SmartPoleSimulator(csv_path=None, seed=seed)
    detector = HybridAnomalyDetector(alerts_csv=None, window_size=30, min_samples=5, z_threshold=3.5)
    clock = datetime(2026, 12, 29, 18, 0, 0)

    sim.set_scenario("normal")
    for _ in range(warmup_steps):
        clock += timedelta(seconds=3)
        detector.process_batch(sim.step(timestamp=clock, persist=False), persist=False)

    total_tp = total_fp = total_fn = total_tn = 0
    exact_type_hits = 0
    total_true_anomalies = 0
    latencies_ms: List[float] = []
    per_scenario: Dict[str, Dict[str, object]] = {}

    for scenario_code, scenario_name, steps, expected_label in SCENARIO_PLAN:
        sim.set_scenario(scenario_code)
        sc_tp = sc_fp = sc_fn = sc_tn = 0
        sc_exact = 0
        sc_latencies: List[float] = []

        for _ in range(steps):
            clock += timedelta(seconds=3)
            readings = sim.step(timestamp=clock, persist=False, include_ground_truth=True)
            for reading in readings:
                truth = str(reading["_scenario_label"])
                clean_reading = {k: v for k, v in reading.items() if k != "_scenario_label"}

                t0 = time.perf_counter()
                alert = detector.evaluate_reading(clean_reading, persist=False)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                latencies_ms.append(dt_ms)
                sc_latencies.append(dt_ms)

                is_fault = truth != "normal"
                if is_fault:
                    total_true_anomalies += 1
                    if alert is not None:
                        sc_tp += 1
                        total_tp += 1
                        if alert["anomaly_type"] == truth:
                            sc_exact += 1
                            exact_type_hits += 1
                    else:
                        sc_fn += 1
                        total_fn += 1
                else:
                    if alert is not None:
                        sc_fp += 1
                        total_fp += 1
                    else:
                        sc_tn += 1
                        total_tn += 1

        sc_metrics = _compute_metrics(sc_tp, sc_fp, sc_fn, sc_tn)
        sc_metrics["expected_anomaly_type"] = expected_label
        sc_metrics["exact_type_accuracy"] = (
            round(_safe_div(sc_exact, sc_tp + sc_fn), 4) if (sc_tp + sc_fn) > 0 else 1.0
        )
        sc_metrics["avg_latency_ms"] = round(statistics.mean(sc_latencies), 5)
        per_scenario[scenario_name] = sc_metrics

        sim.set_scenario("normal")
        for _ in range(5):
            clock += timedelta(seconds=3)
            detector.process_batch(sim.step(timestamp=clock, persist=False), persist=False)

    sorted_lat = sorted(latencies_ms)
    p95_idx = min(len(sorted_lat) - 1, int(0.95 * len(sorted_lat)))
    overall = _compute_metrics(total_tp, total_fp, total_fn, total_tn)
    overall["exact_type_accuracy"] = round(_safe_div(exact_type_hits, total_true_anomalies), 4)
    overall["samples_evaluated"] = len(latencies_ms)

    latency_summary = {
        "mean_ms": round(statistics.mean(latencies_ms), 5),
        "p95_ms": round(sorted_lat[p95_idx], 5),
        "max_ms": round(max(latencies_ms), 5),
    }

    return {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "seed": seed,
        "warmup_steps": warmup_steps,
        "detector_config": {
            "window_size": detector.window_size,
            "min_samples": detector.min_samples,
            "z_threshold": detector.z_threshold,
            "voltage_sag_limit_v": detector.voltage_sag_limit_v,
            "voltage_surge_limit_v": detector.voltage_surge_limit_v,
            "min_power_factor": detector.min_power_factor,
            "max_pole_load_kw": detector.max_pole_load_kw,
        },
        "overall": overall,
        "latency": latency_summary,
        "scenarios": per_scenario,
    }


def _make_thresholds_only_detector() -> Callable[[Dict[str, object]], bool]:
    """Static hard-limit baseline detector with no Welford Z-score."""

    def detect(reading: Dict[str, object]) -> bool:
        v = float(reading["voltage_v"])
        i = float(reading["current_a"])
        pf = float(reading["power_factor"])
        load = float(reading["load_kw"])
        if v < 20.0 or i <= 0.05:
            return True
        if v < 198.0 or v > 242.0:
            return True
        if load > 11.8:
            return True
        if 0.05 < pf < 0.80:
            return True
        return False

    return detect


def _make_welford_only_detector(
    window_size: int = 30,
    min_samples: int = 5,
    z_threshold: float = 3.5,
) -> Callable[[Dict[str, object]], bool]:
    """Pure statistical Z-score detector with no hard physical limits."""
    state: Dict[str, Tuple[SlidingWelford, SlidingWelford, SlidingWelford]] = {}

    def detect(reading: Dict[str, object]) -> bool:
        pole_id = str(reading["pole_id"])
        v = float(reading["voltage_v"])
        load = float(reading["load_kw"])
        pf = float(reading["power_factor"])
        if pole_id not in state:
            state[pole_id] = (
                SlidingWelford(window_size),
                SlidingWelford(window_size),
                SlidingWelford(window_size),
            )
        wv, wl, wp = state[pole_id]
        flagged = False
        if wv.n >= min_samples:
            if (
                abs(wv.z_score(v, min_std=1.5)) >= z_threshold
                or abs(wl.z_score(load, min_std=0.05)) >= z_threshold
                or wp.z_score(pf, min_std=0.02) <= -z_threshold
            ):
                flagged = True
        if not flagged:
            wv.update(v)
            wl.update(load)
            wp.update(pf)
        return flagged

    return detect


def _generate_stress_stream(seed: int = 101) -> Tuple[List[Dict[str, object]], List[Tuple[Dict[str, object], bool, str]]]:
    """Generate a realistic noisy stream including borderline faults & EV swings.

    Returns (warmup_readings, labeled_eval_readings).
    """
    rng = random.Random(seed)
    poles = default_pole_fleet()
    clock = datetime(2026, 12, 29, 20, 0, 0)

    def make_row(pole, v: float, load: float, pf: float, ts_str: str) -> Dict[str, object]:
        v = max(0.0, round(v, 2))
        load = max(0.0, round(load, 3))
        pf = round(max(0.0, min(0.99, pf)), 3)
        i = 0.0 if (v < 1.0 or load <= 0.0 or pf <= 0.0) else round((load * 1000.0) / (v * pf), 3)
        return {
            "timestamp": ts_str,
            "pole_id": pole.pole_id,
            "corridor": pole.corridor,
            "voltage_v": v,
            "current_a": i,
            "power_factor": pf,
            "load_kw": load,
        }

    # Warmup: 20 healthy steps with realistic grid noise
    warmup: List[Dict[str, object]] = []
    for _ in range(20):
        clock += timedelta(seconds=3)
        ts = clock.strftime("%Y-%m-%d %H:%M:%S")
        for pole in poles:
            base_load = pole.led_load_kw + pole.controller_kw + (pole.ev_nominal_kw if pole.has_ev_charger else 0.0)
            load_noise = rng.gauss(0.0, 0.25 if pole.has_ev_charger else 0.01)
            warmup.append(make_row(pole, 220.0 + rng.gauss(0.0, 3.0), base_load + load_noise, pole.nominal_pf + rng.gauss(0.0, 0.015), ts))

    eval_items: List[Tuple[Dict[str, object], bool, str]] = []
    for step in range(40):
        clock += timedelta(seconds=3)
        ts = clock.strftime("%Y-%m-%d %H:%M:%S")
        for pole in poles:
            base_load = pole.led_load_kw + pole.controller_kw + (pole.ev_nominal_kw if pole.has_ev_charger else 0.0)
            v = 220.0 + rng.gauss(0.0, 3.0)
            load = base_load + rng.gauss(0.0, 0.22 if pole.has_ev_charger else 0.01)
            pf = pole.nominal_pf + rng.gauss(0.0, 0.015)
            is_fault = False
            tag = "normal"

            # Normal realistic EV charging drift (slightly higher variance, NOT a fault)
            if pole.has_ev_charger and 4 <= step < 10 and pole.pole_id == "AA-BOL-03":
                load = base_load + rng.uniform(0.3, 0.9)  # Still well under 11 kW charger rating
                tag = "normal_ev_ramp"
            # Subtle illegal tap on LED-only pole (1.4-2.8 kW: misses hard 11.8kW threshold!)
            elif pole.pole_id == "AA-PIA-01" and 10 <= step < 22:
                load = rng.uniform(1.4, 2.8)
                pf = rng.uniform(0.84, 0.89)
                is_fault = True
                tag = "subthreshold_theft_tap"
            # Moderate voltage brownout around 190-203V (some below 198V, some Z-only borderline)
            elif pole.pole_id == "AA-4KL-01" and 14 <= step < 24:
                v = rng.uniform(191.0, 202.0)
                is_fault = True
                tag = "borderline_brownout"
            # Gradual ballast PF degradation around 0.72-0.83
            elif pole.pole_id == "AA-MEX-02" and 18 <= step < 28:
                pf = rng.uniform(0.72, 0.83)
                is_fault = True
                tag = "borderline_low_pf"
            # Full cable cut
            elif pole.pole_id == "AA-BOL-02" and 25 <= step < 32:
                v = 0.0
                load = 0.0
                pf = 0.0
                is_fault = True
                tag = "cable_cut"
            # Transient surge spike
            elif pole.pole_id == "AA-MEX-01" and step in (8, 20, 33):
                v = rng.uniform(245.0, 258.0)
                is_fault = True
                tag = "transient_surge"
            # EV pole real overload above 11.8 kW
            elif pole.pole_id == "AA-PIA-02" and 28 <= step < 35:
                load = rng.uniform(12.3, 14.8)
                pf = rng.uniform(0.81, 0.87)
                is_fault = True
                tag = "ev_overload"

            eval_items.append((make_row(pole, v, load, pf, ts), is_fault, tag))

    return warmup, eval_items


def run_stress_ablation(seed: int = 101) -> Dict[str, object]:
    """Compare Thresholds-Only, Welford-Only, and Hybrid on the stress stream."""
    warmup, eval_items = _generate_stress_stream(seed=seed)

    hybrid_det = HybridAnomalyDetector(alerts_csv=None, window_size=30, min_samples=5, z_threshold=3.5)
    detectors: Dict[str, Callable[[Dict[str, object]], bool]] = {
        "Thresholds-Only": _make_thresholds_only_detector(),
        "Welford-Only": _make_welford_only_detector(),
        "Hybrid (Rules + Welford)": lambda r: hybrid_det.evaluate_reading(r, persist=False) is not None,
    }

    ablation: Dict[str, Dict[str, object]] = {}
    for name, fn in detectors.items():
        for row in warmup:
            fn(row)

        tp = fp = fn_cnt = tn = 0
        missed_by_tag: Dict[str, int] = {}
        latencies: List[float] = []
        for row, is_fault, tag in eval_items:
            t0 = time.perf_counter()
            pred = fn(row)
            latencies.append((time.perf_counter() - t0) * 1000.0)
            if is_fault:
                if pred:
                    tp += 1
                else:
                    fn_cnt += 1
                    missed_by_tag[tag] = missed_by_tag.get(tag, 0) + 1
            else:
                if pred:
                    fp += 1
                else:
                    tn += 1

        metrics = _compute_metrics(tp, fp, fn_cnt, tn)
        metrics["avg_latency_ms"] = round(statistics.mean(latencies), 5)
        metrics["missed_by_tag"] = missed_by_tag
        ablation[name] = metrics

    return {
        "seed": seed,
        "warmup_samples": len(warmup),
        "eval_samples": len(eval_items),
        "fault_samples": sum(1 for _, is_f, _ in eval_items if is_f),
        "ablation": ablation,
    }


def main() -> None:
    results = run_benchmark()
    stress = run_stress_ablation()
    results["stress_benchmark"] = stress
    OUTPUT_JSON.write_text(json.dumps(results, indent=2), encoding="utf-8")

    overall = results["overall"]
    latency = results["latency"]

    print("\n=== AAESAA Smart Pole Grid Guard — Clean 4-Scenario Benchmark ===")
    print(f"Samples evaluated : {overall['samples_evaluated']}")
    print(f"Precision         : {overall['precision']:.4f}")
    print(f"Recall            : {overall['recall']:.4f}")
    print(f"F1 Score          : {overall['f1']:.4f}")
    print(f"Exact Type Acc.   : {overall['exact_type_accuracy']:.4f}")
    print(f"False Positive Rt : {overall['false_positive_rate']:.4f}")
    print(
        f"Latency (ms)      : mean={latency['mean_ms']:.5f}  "
        f"p95={latency['p95_ms']:.5f}  max={latency['max_ms']:.5f}"
    )
    print("\nPer-Scenario Breakdown:")
    print(f"{'Scenario':<30} {'Prec':>7} {'Rec':>7} {'F1':>7} {'TypeAcc':>8} {'FP':>4} {'FN':>4}")
    print("-" * 74)
    for name, metrics in results["scenarios"].items():
        if metrics["expected_anomaly_type"] == "normal":
            prec_s = rec_s = f1_s = "N/A"
        else:
            prec_s = f"{metrics['precision']:.4f}"
            rec_s = f"{metrics['recall']:.4f}"
            f1_s = f"{metrics['f1']:.4f}"
        print(
            f"{name:<30} "
            f"{prec_s:>7} "
            f"{rec_s:>7} "
            f"{f1_s:>7} "
            f"{metrics['exact_type_accuracy']:>8.4f} "
            f"{metrics['fp']:>4d} "
            f"{metrics['fn']:>4d}"
        )

    print(
        f"\n=== Stress Benchmark & Ablation ({stress['eval_samples']} noisy/borderline samples, "
        f"{stress['fault_samples']} fault samples) ==="
    )
    print(f"{'Detector':<28} {'Prec':>7} {'Rec':>7} {'F1':>7} {'FPR':>7} {'FP':>4} {'FN':>4} {'ms':>8}")
    print("-" * 82)
    for name, metrics in stress["ablation"].items():
        print(
            f"{name:<28} "
            f"{metrics['precision']:>7.4f} "
            f"{metrics['recall']:>7.4f} "
            f"{metrics['f1']:>7.4f} "
            f"{metrics['false_positive_rate']:>7.4f} "
            f"{metrics['fp']:>4d} "
            f"{metrics['fn']:>4d} "
            f"{metrics['avg_latency_ms']:>8.5f}"
        )

    print(f"\nSaved metrics to {OUTPUT_JSON}\n")


if __name__ == "__main__":
    main()
