# -*- coding: utf-8 -*-
"""体成分估算算法库。

主模型 Sun 2003（与 s7-proxy / phicomm-s7d 同源，双脚 z6 阻抗）；
交叉校验模型 Gallagher 2000 与 Deurenberg 1991（仅用 BMI/年龄/性别，不依赖阻抗）。
共识值 = 可用模型的中位数，抗单模型离群。
"""
import math


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def bmi(weight_kg, height_cm):
    h = height_cm / 100.0
    return weight_kg / (h * h) if h > 0 else 0.0


# ---------------- 体脂率模型 ----------------
def fat_sun2003(weight_kg, height_cm, age, sex, z6_ohm):
    """Sun et al. 2003 —— BIA 去脂体重回归，双脚/全身阻抗均适用。

    与 s7-proxy 内的实现逐字一致，是派健康原始值的同源算法。
    仅在 250–800 Ω 阻抗区间内有效。
    """
    if not (250.0 <= z6_ohm <= 800.0) or weight_kg <= 0:
        return None
    h2r = height_cm * height_cm / z6_ohm
    if sex == "female":
        ffm = -9.53 + 0.69 * h2r + 0.17 * weight_kg + 0.02 * z6_ohm
    else:
        ffm = -10.68 + 0.65 * h2r + 0.26 * weight_kg + 0.02 * z6_ohm
    pct = (1.0 - ffm / weight_kg) * 100.0
    return pct if 1.0 <= pct <= 70.0 else None


def fat_gallagher2000(weight_kg, height_cm, age, sex, z6_ohm=None):
    """Gallagher et al. 2000 —— 用 BMI、年龄、性别的体脂预测式。

    多族裔样本验证，与 BIA 实测吻合度高，适合做独立交叉校验。
    """
    b = bmi(weight_kg, height_cm)
    if b <= 0:
        return None
    s = 1 if sex == "male" else 0
    pct = 64.5 - 848.0 / b + 0.079 * age - 16.4 * s + 0.05 * s * age
    return pct if 1.0 <= pct <= 70.0 else None


def fat_deurenberg1991(weight_kg, height_cm, age, sex, z6_ohm=None):
    """Deurenberg et al. 1991 —— 经典 BMI 经验式，作保守下界参考。"""
    b = bmi(weight_kg, height_cm)
    if b <= 0:
        return None
    s = 1 if sex == "male" else 0
    pct = 1.20 * b + 0.23 * age - 10.8 * s - 5.4
    return pct if 1.0 <= pct <= 70.0 else None


FAT_MODELS = [
    ("sun2003", "Sun 2003 BIA", fat_sun2003, True),
    ("gallagher", "Gallagher 2000", fat_gallagher2000, False),
    ("deurenberg", "Deurenberg 1991", fat_deurenberg1991, False),
]


def fat_consensus(weight_kg, height_cm, age, sex, z6_ohm):
    vals = []
    for _, _, fn, _ in FAT_MODELS:
        v = fn(weight_kg, height_cm, age, sex, z6_ohm or 0.0)
        if v is not None:
            vals.append(v)
    if not vals:
        return None
    vals.sort()
    n = len(vals)
    mid = n // 2
    return vals[mid] if n % 2 else (vals[mid - 1] + vals[mid]) / 2.0


# ---------------- 派生指标 ----------------
def lbm(weight_kg, fat_pct):
    return weight_kg * (1.0 - fat_pct / 100.0)


def bone_mass(weight_kg, sex):
    """骨量近似：成年人体骨量约占体重 3.5%–4.5%。"""
    return weight_kg * (0.041 if sex == "male" else 0.036)


def muscle_mass(weight_kg, fat_pct, bone_kg):
    """肌肉量 = 去脂体重 − 骨量（去脂体重已含水分与器官，此处取常用简化口径）。"""
    return max(lbm(weight_kg, fat_pct) - bone_kg, 0.0)


def body_water(fat_pct, age, sex):
    """水分率经验式：去脂组织含水约 73%，随年龄缓降。"""
    base = (100.0 - fat_pct) * 0.73
    adj = -0.06 * max(age - 30, 0)
    if sex == "male":
        adj += 1.5
    return _clamp(base + adj, 30.0, 72.0)


def bmr_katch_mcardle(lbm_kg):
    """Katch-McArdle：基于去脂体重的 BMR，比体重式更准。"""
    return 370.0 + 21.6 * lbm_kg


def visceral_fat_index(fat_pct, bmi_v, sex):
    """内脏脂肪等级（1–20 级，厂商口径近似：BMI 与体脂共同驱动）。"""
    base = (bmi_v - 18.0) * 0.32 + (fat_pct - 10.0) * 0.11
    if sex == "male":
        base += 1.2
    return _clamp(round(base, 1), 1.0, 20.0)


def protein_pct(fat_pct, water_pct):
    return _clamp(100.0 - fat_pct - water_pct, 5.0, 25.0)


def metabolic_age(bmr, sex, height_cm, weight_kg):
    """用 Harris-Benedict 式反解 BMR 对应的年龄，反映代谢水平。"""
    if sex == "male":
        age = (88.362 + 13.397 * weight_kg + 4.799 * height_cm - bmr) / 5.677
    else:
        age = (447.593 + 9.247 * weight_kg + 3.098 * height_cm - bmr) / 4.330
    return _clamp(round(age, 1), 15.0, 90.0)


# ---------------- 汇总 ----------------
def compute_all(weight_kg, height_cm, age, sex, z6_ohm=None):
    b = bmi(weight_kg, height_cm)
    models = {}
    for key, name, fn, needs_z in FAT_MODELS:
        v = fn(weight_kg, height_cm, age, sex, z6_ohm or 0.0)
        if v is not None:
            models[key] = {"name": name, "value": round(v, 1), "impedance_based": needs_z}

    fat_pct = fat_consensus(weight_kg, height_cm, age, sex, z6_ohm)
    if fat_pct is None:
        fat_pct = 0.0
    fat_pct = _clamp(fat_pct, 1.0, 70.0)

    lbm_kg = lbm(weight_kg, fat_pct)
    bone_kg = bone_mass(weight_kg, sex)
    water_pct = body_water(fat_pct, age, sex)
    bmr = bmr_katch_mcardle(lbm_kg)

    return {
        "bmi": round(b, 1),
        "fat_percent": round(fat_pct, 1),
        "fat_models": models,
        "fat_model_count": len(models),
        "impedance_used": bool(z6_ohm and 250 <= z6_ohm <= 800),
        "lbm_kg": round(lbm_kg, 1),
        "muscle_kg": round(muscle_mass(weight_kg, fat_pct, bone_kg), 1),
        "bone_kg": round(bone_kg, 1),
        "water_percent": round(water_pct, 1),
        "protein_percent": round(protein_pct(fat_pct, water_pct), 1),
        "visceral_fat": round(visceral_fat_index(fat_pct, b, sex), 1),
        "bmr_kcal": round(bmr),
        "metabolic_age": metabolic_age(bmr, sex, height_cm, weight_kg),
    }


def fat_status(fat_pct, sex):
    """体脂等级，采用 ACE（美国运动医学会）体脂分级标准。"""
    bands = (
        [(6, "极低"), (14, "运动型"), (18, "健壮"), (25, "平均"), (999, "肥胖")]
        if sex == "male"
        else [(14, "极低"), (21, "运动型"), (25, "健壮"), (32, "平均"), (999, "肥胖")]
    )
    for upper, label in bands:
        if fat_pct < upper:
            return label
    return "肥胖"
