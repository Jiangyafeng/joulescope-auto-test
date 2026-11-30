"""
生成独立单文件交互式功耗统计网页 (ESP32 Power Statistics)。
零外部 CDN / 零服务端依赖，支持双击 HTML 离线打开或通过静态 HTTP 服务访问。
"""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional


def _extract_freq_mhz(name: str, desc: str, cmd: str) -> Optional[int]:
    for text in (name, desc, cmd):
        m = re.search(r"\b(40|80|160|240)\s*M(?:Hz)?\b", text or "", re.IGNORECASE)
        if m:
            return int(m.group(1))
    m_freq = re.search(r"\bfreq\s+(40|80|160|240)\b", cmd or "")
    if m_freq:
        return int(m_freq.group(1))
    return None


def _classify_stage(name: str, desc: str, cmd: str) -> Dict[str, Any]:
    low = f"{name} {desc} {cmd}".lower()
    mhz = _extract_freq_mhz(name, desc, cmd)
    cpu_src_map = {40: "XTAL", 80: "PLL", 160: "PLL", 240: "PLL"}
    cpu_src = cpu_src_map.get(mhz or 0, "PLL")

    if "deep" in low and "sleep" in low:
        mode = "deep_sleep"
        mode_label = "Deep Sleep"
        cores = "sleep"
        cores_label = "深度休眠"
    elif "light" in low and "sleep" in low:
        mode = "light_sleep"
        mode_label = "Light Sleep"
        cores = "sleep"
        cores_label = "轻度休眠"
    elif "c0wait_c1wait" in low or "core all wait" in low or "waiti" in low or "idle" in low:
        mode = "waiti"
        mode_label = "IDLE / WAIT"
        cores = "dual_wait"
        cores_label = "空闲待机"
    elif "c0data_c1wait" in low or ("core 0 data" in low and "core 1 wait" in low):
        mode = "c0_data"
        mode_label = "C0 DATA + C1 WAIT"
        cores = "c0_active"
        cores_label = "Core0 负载"
    elif "c0wait_c1data" in low or ("core 0 wait" in low and "core 1 data" in low):
        mode = "c1_data"
        mode_label = "C0 WAIT + C1 DATA"
        cores = "c1_active"
        cores_label = "Core1 负载"
    elif "c0data_c1data" in low or "core all data" in low or "busy" in low or "active" in low:
        mode = "busy"
        mode_label = "ACTIVE 100%"
        cores = "dual_active"
        cores_label = "满载运行"
    else:
        mode = "custom"
        mode_label = name
        cores = "custom"
        cores_label = "自定义"

    peri = "default"
    if "perioff" in low or "外设全关" in low:
        peri = "peri_off"
    elif "perion" in low or "默认时钟" in low:
        peri = "peri_on"

    return {
        "mhz": mhz,
        "cpu_src": cpu_src,
        "mode": mode,
        "mode_label": mode_label,
        "cores": cores,
        "cores_label": cores_label,
        "peri": peri,
        "flash_mhz": 80,
        "tick": "100 Hz",
    }


def _load_downsampled_curve(csv_path: Path, max_points: int = 120) -> List[List[float]]:
    if not csv_path.exists():
        return []
    pts: List[List[float]] = []
    try:
        with open(csv_path, "r", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        if not rows:
            return []
        step = max(1, len(rows) // max_points)
        for i in range(0, len(rows), step):
            r = rows[i]
            t = round(float(r.get("relative_time_s", 0.0)), 3)
            c = round(float(r.get("current_mA", 0.0)), 4)
            pts.append([t, c])
    except Exception:
        return []
    return pts


def build_dataset_from_session(summary_json_path: Path, label_override: str = "") -> Dict[str, Any]:
    data = json.loads(summary_json_path.read_text(encoding="utf-8"))
    session_dir = summary_json_path.parent
    fw = data.get("firmware_version", "unknown")
    session_id = data.get("session_id", session_dir.name)
    created_at = data.get("created_at", "")
    dev = data.get("device_info", {})

    agg_map = {int(a["stage_idx"]): a for a in data.get("aggregated_stages", [])}
    by_stage: Dict[int, Dict[str, Any]] = {}
    for m in data.get("stage_metrics", []):
        sidx = int(m["stage_idx"])
        if sidx not in by_stage:
            by_stage[sidx] = m

    rows: List[Dict[str, Any]] = []
    for sidx in sorted(by_stage.keys()):
        m = by_stage[sidx]
        agg = agg_map.get(sidx, m)
        sname = m.get("stage_name", f"Stage_{sidx}")
        desc = m.get("description", "")
        cmd = m.get("uart_cmd", "")
        meta = _classify_stage(sname, desc, cmd)

        csv_rel = m.get("csv_file", "")
        curve = _load_downsampled_curve(session_dir / csv_rel) if csv_rel else []
        jls_rel = m.get("jls_file", "")
        jls_abs = str((session_dir / jls_rel).resolve()) if jls_rel else ""

        rows.append(
            {
                "id": f"{fw}::{sidx:02d}::{sname}",
                "idx": sidx,
                "dataset_fw": fw,
                "stage_name": sname,
                "description": desc,
                "uart_cmd": cmd,
                "category": "active",
                "mhz": meta["mhz"],
                "cpu_src": meta["cpu_src"],
                "mode": meta["mode"],
                "mode_label": meta["mode_label"],
                "cores": meta["cores"],
                "cores_label": meta["cores_label"],
                "peri": meta["peri"],
                "flash_mhz": meta["flash_mhz"],
                "tick": meta["tick"],
                "ma": round(float(agg.get("avg_current_mA", m.get("avg_current_mA", 0.0))), 4),
                "p95_ma": round(float(agg.get("p95_current_mA", m.get("p95_current_mA", 0.0))), 4),
                "max_ma": round(float(agg.get("max_current_mA", m.get("max_current_mA", 0.0))), 4),
                "min_ma": round(float(agg.get("min_current_mA", m.get("min_current_mA", 0.0))), 4),
                "std_ma": round(float(m.get("std_current_mA", 0.0)), 4),
                "charge_mah": round(float(agg.get("charge_mAh", m.get("charge_mAh", 0.0))), 6),
                "duration_s": round(float(agg.get("avg_duration_s", m.get("duration_s", 3.0))), 2),
                "sample_count": int(m.get("sample_count", 0)),
                "jls_path": jls_abs,
                "note": "",
                "curve": curve,
            }
        )

    return {
        "id": session_id,
        "label": label_override or f"{fw} ({len(rows)}项 · {created_at[:10]})",
        "firmware": fw,
        "created_at": created_at,
        "device": f"{dev.get('model', 'JS220')} SN:{dev.get('serial_number', '')}",
        "sample_rate_hz": data.get("config", {}).get("sampling", {}).get("sample_rate", 100000),
        "full_jls_path": data.get("full_jls_path", ""),
        "excel_report_path": data.get("excel_report_path", ""),
        "rows": rows,
    }


def generate_power_statistics_html(
    datasets: List[Dict[str, Any]],
    output_html_path: str | Path,
    page_title: str = "ESP32 Power Statistics",
) -> Path:
    out_path = Path(output_html_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    template_path = Path(__file__).resolve().parent / "web_dashboard_template.html"
    tpl = template_path.read_text(encoding="utf-8")
    payload_json = json.dumps(
        {"title": page_title, "datasets": datasets},
        ensure_ascii=False,
        separators=(",", ":"),
    ).replace("<", "\\u003c")
    html_text = (
        tpl.replace("__POWER_DATA_PAYLOAD__", payload_json)
        .replace("__PAGE_TITLE__", page_title)
    )
    out_path.write_text(html_text, encoding="utf-8")
    return out_path
