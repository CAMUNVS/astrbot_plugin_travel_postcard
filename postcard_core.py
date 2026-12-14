"""旅行明信片核心逻辑（不依赖 AstrBot，方便单测和复用）。

负责：
- 解析站点/地点配置
- 计算旅行第几天、当前站点
- 选地点、找参考图
- 调 API易（Gemini 原生）或 OpenAI 兼容接口出图
- 调 frame.py 包装正反面
- 读写状态
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import os
import random
import re
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

DEFAULT_STOPS = [
    {"name": "霍比特人村", "days": 3},
    {"name": "罗托鲁瓦", "days": 3},
    {"name": "新西兰米尔福德峡湾", "days": 3},
    {"name": "特卡波湖", "days": 3},
    {"name": "新西兰皇后镇", "days": 2},
]

DEFAULT_PLACES = [
    "圣托里尼",
    "京都伏见稻荷",
    "镰仓高校前",
    "维克黑沙滩",
    "蒙马特高地",
    "下北泽",
    "新西兰皇后镇",
    "少女峰",
    "威尼斯",
    "里斯本",
]

CAPTION_TEMPLATE = "今天在{place}，把这一天的风和光寄给你。"


# ---------------------------------------------------------------- 配置解析

def as_list(value: Any, default: list[Any] | None = None) -> list[Any]:
    """兼容 list / JSON 字符串 / 单值。"""
    if value is None:
        return list(default or [])
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return list(default or [])
        try:
            parsed = json.loads(s)
            return parsed if isinstance(parsed, list) else list(default or [])
        except Exception:
            # 也允许逗号/换行分隔
            return [x.strip() for x in re.split(r"[,，\n]", s) if x.strip()]
    return list(default or [])


def parse_stops(value: Any, default: list[dict] | None = None) -> list[dict]:
    raw = as_list(value, default or DEFAULT_STOPS)
    stops: list[dict] = []
    for item in raw:
        if isinstance(item, str):
            name, days = item, 3
            if "|" in item:
                name, _, d = item.partition("|")
                try:
                    days = int(d.strip())
                except Exception:
                    days = 3
            stops.append({"name": name.strip(), "days": max(1, days)})
        elif isinstance(item, dict):
            name = str(item.get("name") or item.get("place") or "").strip()
            if not name:
                continue
            try:
                days = max(1, int(item.get("days", 3)))
            except Exception:
                days = 3
            stops.append({"name": name, "days": days})
    return stops or list(default or DEFAULT_STOPS)


def parse_places(value: Any, default: list[str] | None = None) -> list[str]:
    raw = as_list(value, default or DEFAULT_PLACES)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, dict):
            item = item.get("name") or item.get("place") or ""
        name = str(item).strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out or list(default or DEFAULT_PLACES)


def total_days(stops: list[dict]) -> int:
    return sum(max(1, int(s.get("days", 1))) for s in stops)


def stop_for_day(stops: list[dict], day: int) -> dict:
    """第 day 天（1 起）落在哪个站点；超出总天数时返回最后一站。"""
    if not stops:
        return {"name": "新西兰", "days": 1}
    d = max(1, int(day))
    for stop in stops:
        stay = max(1, int(stop.get("days", 1)))
        if d <= stay:
            return stop
        d -= stay
    return stops[-1]


def day_index(start_day: int, today: date | None = None) -> int:
    today = today or date.today()
    return max(1, today.toordinal() - int(start_day) + 1)


def is_post_time(now: Any, hhmm: str) -> bool:
    try:
        h, m = [int(x) for x in str(hhmm).strip().split(":", 1)]
        return (now.hour, now.minute) >= (h, m)
    except Exception:
        return False


# ---------------------------------------------------------------- 地点/参考图

def normalize_name(s: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", str(s).lower())


def find_ref_image(place: str, ref_dir: Path) -> Path | None:
    """按文件名精确/模糊匹配景点参考图。"""
    if not ref_dir.exists():
        return None
    target = normalize_name(place)
    files = [p for p in ref_dir.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}]
    for p in files:
        if normalize_name(p.stem) == target:
            return p
    for p in files:
        stem = normalize_name(p.stem)
        if stem and (stem in target or target in stem):
            return p
    return None


def resolve_path(value: str, base: Path) -> Path:
    p = Path(str(value or "")).expanduser()
    return p if p.is_absolute() else base / p


def resolve_refs(place: str, ref_dir: Path, char_ref: str, plugin_dir: Path) -> tuple[list[Path], bool]:
    refs: list[Path] = []
    scene = find_ref_image(place, ref_dir)
    if scene:
        refs.append(scene)
    char = resolve_path(char_ref, plugin_dir) if char_ref else None
    if char and char.exists():
        refs.append(char)
        return refs, True
    return refs, False


def pick_place(places: list[str], state: dict, today: date | None = None) -> str:
    """没有指定地点时轮换，避免永远第一个。"""
    today = today or date.today()
    cursor = int(state.get("place_cursor", 0))
    if not places:
        return "新西兰"
    idx = (today.toordinal() + cursor) % len(places)
    state["place_cursor"] = cursor + 1
    return places[idx]


def safe_filename(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", str(text)).strip()[:80] or "postcard"


# ---------------------------------------------------------------- 提示词/文本

def build_prompt(place: str, who: str, has_scene: bool, has_char: bool) -> str:
    lines = [
        f"生成一张旅行明信片用的照片：地点是「{place}」。",
        "画面像旅行中随手拍下的真实照片，自然光，构图舒展，有当地最有辨识度的景色和氛围。",
    ]
    if has_scene:
        lines.append("参考图 1 是当地实景，请保持地标、地形、建筑和整体色调，不要换成别的地方。")
    if has_char:
        label = f"「{who}」" if str(who).strip() else "角色"
        lines.append(
            f"参考图{'2' if has_scene else '1'}是{label}的设定图（正面或三视图）。"
            "请严格保持参考图中角色的脸、发型、帽子、服装和配色；如果参考图是三视图，不要照搬多视图排版、分割线或文字。"
            "请让角色自然出现在场景中，全身或七分身，站在画面下方偏中间，脚踩实地，不要悬浮；"
            "不要改变角色外观，不要出现文字、水印、边框。"
        )
    else:
        lines.append("画面中不要出现人物，不要出现文字、水印、边框。")
    lines.append("竖向 2:3 构图，照片质感，细节清晰。")
    return "\n".join(lines)


def caption_for(place: str, template: str = CAPTION_TEMPLATE) -> str:
    try:
        return template.format(place=place)
    except Exception:
        return CAPTION_TEMPLATE.format(place=place)


def diary_line(today: date, day: int, place: str, text: str) -> dict:
    return {"date": today.isoformat(), "day": day, "place": place, "text": text}


# ---------------------------------------------------------------- 生图

def _mime_for(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "image/jpeg"


def _b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


def _gemini_root(api_base: str) -> str:
    root = str(api_base or "").rstrip("/")
    for suffix in ("/v1beta", "/v1"):
        if root.endswith(suffix):
            root = root[: -len(suffix)]
            break
    return root


def gemini_url(api_base: str, model: str) -> str:
    return f"{_gemini_root(api_base)}/v1beta/models/{model}:generateContent"


def size_to_ratio(size: str) -> str:
    try:
        w, h = [int(x) for x in str(size).lower().replace("×", "x").split("x", 1)]
    except Exception:
        return "2:3"
    from math import gcd
    g = gcd(w, h) or 1
    return f"{w // g}:{h // g}"


def extract_gemini_image(payload: dict) -> bytes | None:
    for cand in payload.get("candidates", []) or []:
        content = cand.get("content") or {}
        for part in content.get("parts", []) or []:
            inline = part.get("inlineData") or part.get("inline_data")
            if not inline:
                continue
            data = inline.get("data")
            if data:
                return base64.b64decode(data)
    return None


def extract_openai_image(payload: dict) -> bytes | None:
    for item in payload.get("data", []) or []:
        b64 = item.get("b64_json") or item.get("b64") or item.get("image_base64")
        if b64:
            return base64.b64decode(b64)
    return None


def supports_thinking(model: str) -> bool:
    """哪些模型支持 thinkingLevel；Pro/第一代不调，避免传了报错或无意义。"""
    m = str(model or "").lower()
    if "gemini-3-pro-image" in m or "gemini-2.5" in m:
        return False
    return (
        m.startswith("gemini-nano-banana-3")
        or m.startswith("gemini-3.1-")
        or m.startswith("gemini-nano-banana-2.1")
    )


async def generate_image(
    api_base: str,
    api_key: str,
    model: str,
    prompt: str,
    refs: list[Path],
    size: str,
    timeout: float = 360,
    mode: str = "auto",
    thinking_level: str = "minimal",
    out_path: Path | None = None,
) -> bytes:
    """调生图接口，返回图片字节。自动判断 API易 Gemini 原生 / OpenAI 兼容。"""
    if not api_key:
        raise RuntimeError("没有填写 api_key，请在 AstrBot 插件配置里填写")
    if not api_key.strip():
        raise RuntimeError("没有填写 api_key，请在 AstrBot 插件配置里填写")

    try:
        import aiohttp
    except Exception as e:  # pragma: no cover
        raise RuntimeError("缺少 aiohttp，请安装 requirements.txt") from e

    api_base = str(api_base or "").strip().rstrip("/")
    model = str(model or "").strip()
    if not api_base or not model:
        raise RuntimeError("api_base / api_model 不能为空")

    auto_gemini = api_base.endswith("/v1") and model.startswith("gemini-") or "apiyi.com" in api_base.lower()
    use_gemini = str(mode).lower() == "gemini" or (str(mode).lower() == "auto" and auto_gemini)

    headers = {"Authorization": f"Bearer {api_key}"}
    timeout_obj = aiohttp.ClientTimeout(total=timeout)

    async with aiohttp.ClientSession(timeout=timeout_obj) as session:
        if use_gemini:
            parts: list[dict[str, Any]] = [{"text": prompt}]
            for ref in refs:
                if ref and ref.exists():
                    parts.append({
                        "inlineData": {
                            "mimeType": _mime_for(ref),
                            "data": _b64(ref),
                        }
                    })
            generation_config: dict[str, Any] = {
                "responseModalities": ["IMAGE"],
                "imageConfig": {"aspectRatio": size_to_ratio(size)},
            }
            level = str(thinking_level or "").strip().lower()
            if level in {"minimal", "medium", "high"} and supports_thinking(model):
                generation_config["thinkingConfig"] = {"thinkingLevel": level}
            body = {
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": generation_config,
            }
            url = gemini_url(api_base, model)
            async with session.post(url, json=body, headers=headers) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise RuntimeError(f"生图 API HTTP {resp.status}: {text[:240]}")
                try:
                    payload = json.loads(text)
                except Exception:
                    raise RuntimeError(f"生图 API 返回非 JSON: {text[:240]}")
            data = extract_gemini_image(payload)
        else:
            body = {
                "model": model,
                "prompt": prompt,
                "n": 1,
                "size": size,
                "response_format": "b64_json",
            }
            url = f"{api_base}/images/generations"
            async with session.post(url, json=body, headers=headers) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise RuntimeError(f"生图 API HTTP {resp.status}: {text[:240]}")
                try:
                    payload = json.loads(text)
                except Exception:
                    raise RuntimeError(f"生图 API 返回非 JSON: {text[:240]}")
            data = extract_openai_image(payload)
            if data is None:
                # 有的中转站返回 url
                for item in payload.get("data", []) or []:
                    if item.get("url"):
                        async with session.get(item["url"]) as r2:
                            if r2.status >= 400:
                                raise RuntimeError(f"下载图片 HTTP {r2.status}")
                            data = await r2.read()
                        break

    if not data:
        raise RuntimeError("生图 API 没有返回图片数据（可能是额度/分组/模型不可用）")
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
    return data


# ---------------------------------------------------------------- 包装

def pack_card(
    photo: Path,
    place: str,
    today: date,
    text: str,
    sign: str,
    out_dir: Path,
    plugin_dir: Path,
    frame_py: str = "frame.py",
    style: str = "auto",
    python_exec: str = "",
    timeout: float = 120,
    auto: bool = True,
) -> Path:
    """调用 frame.py 生成正反面，返回 card-both.png。"""
    frame = resolve_path(frame_py, plugin_dir)
    if not frame.exists():
        return photo
    out_dir.mkdir(parents=True, exist_ok=True)
    exe = python_exec.strip() if python_exec else sys.executable
    cmd = [
        exe,
        str(frame),
        "--photo", str(photo),
        "--place", place,
        "--date", today.strftime("%Y.%m.%d"),
        "--text", text,
        "--sign", sign or "",
        "--outdir", str(out_dir),
    ]
    if auto or str(style).lower() == "auto":
        cmd.append("--auto")
    else:
        cmd += ["--style", str(style)]
    try:
        p = subprocess.run(
            cmd,
            cwd=str(plugin_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("frame.py 包装超时") from e
    if p.returncode != 0:
        raise RuntimeError(f"frame.py 失败: {(p.stderr or p.stdout or '')[:240]}")
    style_id = ""
    for line in reversed((p.stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            meta = json.loads(line)
            style_id = str(meta.get("style") or "")
            if meta.get("dir"):
                out = Path(meta["dir"])
                both = out / "card-both.png"
                if both.exists():
                    return both
        except Exception:
            continue
    # 兜底找最新目录
    candidates = sorted(out_dir.glob("*/card-both.png"), key=lambda x: x.stat().st_mtime, reverse=True)
    if candidates:
        return candidates[0]
    candidates = sorted(out_dir.glob("*/card-front.png"), key=lambda x: x.stat().st_mtime, reverse=True)
    if candidates:
        return candidates[0]
    return photo


# ---------------------------------------------------------------- 状态

def load_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def new_state(stops: list[dict], days: int, today: date | None = None) -> dict:
    today = today or date.today()
    return {
        "active": True,
        "start_day": today.toordinal(),
        "days": max(1, int(days)),
        "last_post_day": today.toordinal() - 1,
        "stops": stops,
        "umo": "",
        "place_cursor": 0,
        "created_at": today.isoformat(),
    }


def import_legacy_state(path: Path, fallback_stops: list[dict]) -> dict | None:
    data = load_json(path, None)
    if not isinstance(data, dict):
        return None
    stops = parse_stops(data.get("stops"), fallback_stops)

    def to_python_ordinal(value: Any) -> int:
        """兼容旧版状态：旧格式用 1970-01-01 起的天数，Python date.toordinal 用 0001-01-01 起。"""
        n = int(value)
        if 0 < n < 100000:
            return n + date(1970, 1, 1).toordinal()
        return n

    try:
        start_day = to_python_ordinal(data.get("start_day"))
    except Exception:
        return None
    try:
        days = max(1, int(data.get("days", total_days(stops))))
    except Exception:
        days = total_days(stops)
    try:
        last_post_day = to_python_ordinal(data.get("last_post_day", 0))
    except Exception:
        last_post_day = start_day - 1
    if last_post_day <= 0:
        last_post_day = start_day - 1
    return {
        "active": bool(data.get("active", True)),
        "start_day": start_day,
        "days": days,
        "last_post_day": last_post_day,
        "stops": stops,
        "umo": str(data.get("umo") or ""),
        "place_cursor": int(data.get("place_cursor", 0) or 0),
        "created_at": str(data.get("created_at") or ""),
    }


def status_text(state: dict, post_time: str, today: date | None = None) -> str:
    today = today or date.today()
    if not state.get("active"):
        return f"当前没有旅行。发送 /旅游 开始 开启默认 {state.get('default_days', 14)} 天行程。"
    day = day_index(int(state["start_day"]), today)
    days = int(state.get("days", 14))
    stop = stop_for_day(parse_stops(state.get("stops")), day)
    if day > days:
        return f"行程已走完（{days} 天，最后一站：{stops_tail(state)}）。发送 /旅游 结束 收尾。"
    return f"旅行中：第 {day}/{days} 天，当前站：{stop['name']}；每天 {post_time} 寄明信片。"


def stops_tail(state: dict) -> str:
    stops = parse_stops(state.get("stops"))
    return stops[-1]["name"] if stops else "新西兰"
