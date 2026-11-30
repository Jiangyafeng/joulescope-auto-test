"""
功耗与能耗统计分析模块 (PowerAnalyzer)。
负责：
1. 单阶段电流 (均值/最大/最小/标准差/P95/P99)、电压、功率、电荷量 (mC/mAh) 与能耗 (mJ/mWh) 精确计算。
2. 多轮测试数据按阶段聚合统计（计算轮间均值、轮间极值、轮间标准差）。
3. 多固件版本横向对比分析（相对基线固件计算差值 ΔmA、变化率 Δ% 与能耗变化）。
兼容标准库纯 Python 运行与 numpy 加速运行。
"""

from __future__ import annotations

import math
from collections import OrderedDict
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from .js220_driver import SampleChunk
from .models import StageMetrics, TestSessionResult, TestStage


def _mean(vals: Sequence[float]) -> float:
    return sum(vals) / len(vals) if vals else 0.0


def _std(vals: Sequence[float]) -> float:
    if len(vals) <= 1:
        return 0.0
    m = _mean(vals)
    return math.sqrt(sum((x - m) ** 2 for x in vals) / len(vals))


def _percentile(vals: Sequence[float], pct: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    k = (len(s) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(s[int(k)])
    return float(s[f] * (c - k) + s[c] * (k - f))


class PowerAnalyzer:
    """ESP32 分阶段电流与能耗计算分析器。"""

    @staticmethod
    def compute_stage_metrics(
        chunk: SampleChunk,
        stage: TestStage,
        firmware_version: str,
        round_idx: int,
        stage_idx: int,
        start_time_iso: Optional[str] = None,
    ) -> StageMetrics:
        """根据采集到的时序数据块计算单阶段完整功耗指标。"""
        if start_time_iso is None:
            start_time_iso = datetime.now().isoformat(timespec="seconds")

        cur = [float(x) for x in chunk.current_mA]
        volt = [float(x) for x in chunk.voltage_V]
        pwr = [float(x) for x in chunk.power_mW]
        ts = [float(x) for x in chunk.timestamps_s]

        if not cur:
            return StageMetrics(
                firmware_version=firmware_version,
                round_idx=round_idx,
                stage_idx=stage_idx,
                stage_name=stage.name,
                description=stage.description,
                uart_cmd=stage.uart_cmd,
                start_time_iso=start_time_iso,
                duration_s=0.0,
                sample_count=0,
                expected_avg_mA=stage.expected_avg_mA,
                pass_status="N/A",
            )

        if len(ts) >= 2 and (ts[-1] - ts[0]) > 0:
            dt_mean = (ts[-1] - ts[0]) / max(1, len(ts) - 1)
            actual_duration_s = float((ts[-1] - ts[0]) + dt_mean)
        else:
            actual_duration_s = float(stage.duration_s)

        avg_i = _mean(cur)
        std_i = _std(cur)
        p95_i = _percentile(cur, 95.0)
        p99_i = _percentile(cur, 99.0)

        ds_max_i = max(cur)
        ds_min_i = min(cur)
        max_i = max(ds_max_i, chunk.raw_max_current_mA) if chunk.raw_max_current_mA is not None else ds_max_i
        min_i = min(ds_min_i, chunk.raw_min_current_mA) if chunk.raw_min_current_mA is not None else ds_min_i

        avg_v = _mean(volt)
        min_v = min(volt)
        max_v = max(volt)

        avg_p = _mean(pwr)
        max_p = max(pwr)

        # 电荷量与能量积分:
        # 1 mA * 1 s = 1 mC; 1 mAh = 3600 mC
        # 1 mW * 1 s = 1 mJ; 1 mWh = 3600 mJ
        charge_mC = avg_i * actual_duration_s
        charge_mAh = charge_mC / 3600.0
        energy_mJ = avg_p * actual_duration_s
        energy_mWh = energy_mJ / 3600.0

        deviation_pct: Optional[float] = None
        pass_status = "N/A"
        if stage.expected_avg_mA is not None and stage.expected_avg_mA > 0:
            deviation_pct = ((avg_i - stage.expected_avg_mA) / stage.expected_avg_mA) * 100.0
            if abs(deviation_pct) <= stage.tolerance_pct:
                pass_status = "PASS"
            else:
                pass_status = "WARN"

        sample_cnt = chunk.raw_sample_count if chunk.raw_sample_count > 0 else len(cur)

        return StageMetrics(
            firmware_version=firmware_version,
            round_idx=round_idx,
            stage_idx=stage_idx,
            stage_name=stage.name,
            description=stage.description,
            uart_cmd=stage.uart_cmd,
            start_time_iso=start_time_iso,
            duration_s=round(actual_duration_s, 4),
            sample_count=int(sample_cnt),
            avg_current_mA=round(avg_i, 4),
            max_current_mA=round(max_i, 4),
            min_current_mA=round(min_i, 4),
            std_current_mA=round(std_i, 4),
            p95_current_mA=round(p95_i, 4),
            p99_current_mA=round(p99_i, 4),
            avg_voltage_V=round(avg_v, 4),
            min_voltage_V=round(min_v, 4),
            max_voltage_V=round(max_v, 4),
            avg_power_mW=round(avg_p, 4),
            max_power_mW=round(max_p, 4),
            charge_mC=round(charge_mC, 4),
            charge_mAh=round(charge_mAh, 6),
            energy_mJ=round(energy_mJ, 4),
            energy_mWh=round(energy_mWh, 6),
            expected_avg_mA=stage.expected_avg_mA,
            deviation_pct=round(deviation_pct, 2) if deviation_pct is not None else None,
            pass_status=pass_status,
        )

    @staticmethod
    def aggregate_multi_round(
        metrics_list: List[StageMetrics],
    ) -> List[Dict[str, Any]]:
        """将多轮测试的阶段指标按 stage_idx / stage_name 聚合，生成汇总统计表。"""
        grouped: "OrderedDict[str, List[StageMetrics]]" = OrderedDict()
        for m in metrics_list:
            key = f"{m.stage_idx}:{m.stage_name}"
            grouped.setdefault(key, []).append(m)

        aggregated: List[Dict[str, Any]] = []
        for _, items in grouped.items():
            first = items[0]
            avgs = [x.avg_current_mA for x in items]
            maxs = [x.max_current_mA for x in items]
            mins = [x.min_current_mA for x in items]
            p95s = [x.p95_current_mA for x in items]
            volts = [x.avg_voltage_V for x in items]
            pwrs = [x.avg_power_mW for x in items]
            charges_mah = [x.charge_mAh for x in items]
            energies_mj = [x.energy_mJ for x in items]
            energies_mwh = [x.energy_mWh for x in items]
            durs = [x.duration_s for x in items]

            mean_avg_i = _mean(avgs)
            expected = first.expected_avg_mA
            dev_pct = (
                round(((mean_avg_i - expected) / expected) * 100.0, 2)
                if expected is not None and expected > 0
                else None
            )

            aggregated.append(
                {
                    "firmware_version": first.firmware_version,
                    "stage_idx": first.stage_idx,
                    "stage_name": first.stage_name,
                    "description": first.description,
                    "uart_cmd": first.uart_cmd,
                    "rounds_count": len(items),
                    "avg_duration_s": round(_mean(durs), 3),
                    "avg_current_mA": round(mean_avg_i, 4),
                    "round_std_mA": round(_std(avgs), 4),
                    "max_current_mA": round(max(maxs), 4),
                    "min_current_mA": round(min(mins), 4),
                    "p95_current_mA": round(_mean(p95s), 4),
                    "avg_voltage_V": round(_mean(volts), 4),
                    "avg_power_mW": round(_mean(pwrs), 4),
                    "charge_mAh": round(_mean(charges_mah), 6),
                    "energy_mJ": round(_mean(energies_mj), 4),
                    "energy_mWh": round(_mean(energies_mwh), 6),
                    "expected_avg_mA": expected,
                    "deviation_pct": dev_pct,
                }
            )
        return aggregated

    @staticmethod
    def compare_firmwares(
        sessions: List[TestSessionResult],
        baseline_index: int = 0,
    ) -> List[Dict[str, Any]]:
        """
        对比多个固件版本的测试会话结果。
        以 sessions[baseline_index] 作为基准固件 (Baseline)，计算各阶段的电流与能耗变化。
        """
        if not sessions:
            return []

        base_idx = max(0, min(baseline_index, len(sessions) - 1))
        base_session = sessions[base_idx]

        session_aggs: List[Dict[str, Dict[str, Any]]] = []
        stage_order: List[str] = []

        for sess in sessions:
            agg_list = sess.aggregated_stages or PowerAnalyzer.aggregate_multi_round(sess.stage_metrics)
            stage_map: Dict[str, Dict[str, Any]] = {}
            for row in agg_list:
                sname = row["stage_name"]
                stage_map[sname] = row
                if sname not in stage_order:
                    stage_order.append(sname)
            session_aggs.append(stage_map)

        base_map = session_aggs[base_idx]
        comparison_rows: List[Dict[str, Any]] = []

        for sname in stage_order:
            base_row = base_map.get(sname)
            base_i = base_row["avg_current_mA"] if base_row else None
            base_e = base_row["energy_mWh"] if base_row else None
            desc = base_row.get("description", "") if base_row else ""
            cmd = base_row.get("uart_cmd", "") if base_row else ""

            row_entry: Dict[str, Any] = {
                "stage_name": sname,
                "description": desc,
                "uart_cmd": cmd,
                "baseline_firmware": base_session.firmware_version,
                "baseline_avg_mA": base_i,
                "baseline_energy_mWh": base_e,
                "firmwares": [],
            }

            for idx, sess in enumerate(sessions):
                cur_row = session_aggs[idx].get(sname)
                if not cur_row:
                    row_entry["firmwares"].append(
                        {
                            "firmware_version": sess.firmware_version,
                            "session_id": sess.session_id,
                            "avg_current_mA": None,
                            "max_current_mA": None,
                            "min_current_mA": None,
                            "energy_mWh": None,
                            "delta_mA": None,
                            "delta_pct": None,
                            "energy_delta_pct": None,
                            "trend": "N/A",
                        }
                    )
                    continue

                cur_i = cur_row["avg_current_mA"]
                cur_e = cur_row["energy_mWh"]
                if not desc and cur_row.get("description"):
                    row_entry["description"] = cur_row["description"]
                if not cmd and cur_row.get("uart_cmd"):
                    row_entry["uart_cmd"] = cur_row["uart_cmd"]

                delta_ma = (cur_i - base_i) if (base_i is not None) else 0.0
                delta_pct = (
                    ((cur_i - base_i) / base_i) * 100.0
                    if (base_i is not None and base_i > 0)
                    else 0.0
                )
                e_delta_pct = (
                    ((cur_e - base_e) / base_e) * 100.0
                    if (base_e is not None and base_e > 0)
                    else 0.0
                )

                if idx == base_idx:
                    trend = "基准 (Baseline)"
                elif delta_pct < -1.0:
                    trend = f"降低 ({delta_pct:+.2f}%)"
                elif delta_pct > 1.0:
                    trend = f"升高 ({delta_pct:+.2f}%)"
                else:
                    trend = f"持平 ({delta_pct:+.2f}%)"

                row_entry["firmwares"].append(
                    {
                        "firmware_version": sess.firmware_version,
                        "session_id": sess.session_id,
                        "avg_current_mA": cur_i,
                        "max_current_mA": cur_row["max_current_mA"],
                        "min_current_mA": cur_row["min_current_mA"],
                        "energy_mWh": cur_row["energy_mWh"],
                        "delta_mA": round(delta_ma, 4),
                        "delta_pct": round(delta_pct, 2),
                        "energy_delta_pct": round(e_delta_pct, 2),
                        "trend": trend,
                    }
                )

            comparison_rows.append(row_entry)

        return comparison_rows
