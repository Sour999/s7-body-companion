# -*- coding: utf-8 -*-
"""给 HA command_line 传感器导出最新体成分数据（支持多用户 + 兼容模式）。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import app  # noqa: E402


def extract_user_summary(udata: dict) -> dict:
    if not udata:
        return {}
    latest = udata.get("latest") or {}
    a = latest.get("analysis") or {}
    p = udata.get("user") or {}
    return {
        "user_id": p.get("id"),
        "user_name": p.get("name"),
        "weight_kg": latest.get("weight_kg"),
        "bmi": a.get("bmi"),
        "fat_percent": a.get("fat_percent"),
        "lbm_kg": a.get("lbm_kg"),
        "muscle_kg": a.get("muscle_kg"),
        "bone_kg": a.get("bone_kg"),
        "water_percent": a.get("water_percent"),
        "protein_percent": a.get("protein_percent"),
        "visceral_fat": a.get("visceral_fat"),
        "bmr_kcal": a.get("bmr_kcal"),
        "metabolic_age": a.get("metabolic_age"),
        "z6_ohm": latest.get("z6_ohm"),
        "age_used": latest.get("age_used"),
        "measured_at": latest.get("time"),
        "fat_status": latest.get("fat_status"),
        "age_label": p.get("age_label"),
        "birth_date": p.get("birth_date"),
    }


def main():
    try:
        data = app.build_all_data()
        users = data.get("users", [])
        def_uid = data.get("default_user_id")
        user_data_map = data.get("user_data", {})

        # 主默认用户
        default_udata = user_data_map.get(def_uid) or {}
        def_summary = extract_user_summary(default_udata)

        # 组织多用户数据字典
        users_summary = {}
        for u in users:
            uid = u["id"]
            users_summary[uid] = extract_user_summary(user_data_map.get(uid, {}))

        out = {
            # 兼容旧路径，直接映射默认主用户的数值
            "values": def_summary,
            "measured_at": def_summary.get("measured_at"),
            "profile": default_udata.get("user", {}),
            "age_label": def_summary.get("age_label"),
            "birth_date": def_summary.get("birth_date"),
            "fat_status": def_summary.get("fat_status"),
            "records": len(default_udata.get("measurements", [])),
            # 多用户扩充数据
            "default_user_id": def_uid,
            "users": users_summary,
            "unmatched_count": len(data.get("unmatched_measurements", [])),
            "all_records_count": data.get("all_records_count", 0),
        }
    except Exception as e:
        out = {"error": str(e), "values": {}, "users": {}}
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
