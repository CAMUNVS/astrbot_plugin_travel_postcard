"""AstrBot 插件：/旅游 + /明信片。

设计要点：
- 不设管理员权限，群内直接可用（群号在白名单配置里）。
- /旅游 开始、状态、改天数、结束；旅行中每天定时寄出一张明信片。
- /明信片 [地点] 手动生成；旅行中不带地点时用当前站。
- 出图走 API易 Nano Banana 3（Gemini 原生接口），也可切 OpenAI 兼容接口。
- 正反面包装复用 frame.py 和字体。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
import astrbot.api.message_components as Comp
from astrbot.api.star import Context, Star

# 让同目录的 postcard_core 可导入（插件以单文件模块方式加载时也能用）
_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

import postcard_core as core  # noqa: E402


def _get_data_root() -> Path:
    try:
        from astrbot.api.util import get_astrbot_data_path

        return Path(get_astrbot_data_path())
    except Exception:
        pass
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        return Path(get_astrbot_data_path())
    except Exception:
        return Path.home() / ".astrbot" / "data"


class TravelPostcardPlugin(Star):
    def __init__(self, context: Context, config: Any = None):
        super().__init__(context)
        self.config = config or {}
        self.plugin_dir = _PLUGIN_DIR
        self.data_dir = _get_data_root() / "plugin_data" / "astrbot_plugin_travel_postcard"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "state.json"
        self.diary_path = self.data_dir / "diary.jsonl"
        self.cards_dir = self.data_dir / "cards"
        self.cards_dir.mkdir(parents=True, exist_ok=True)
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._last_error_at = 0.0

    # ------------------------------------------------------------ 生命周期

    async def initialize(self) -> None:
        self._ensure_state()
        self._import_legacy_if_any()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._scheduler())

    async def terminate(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    # ------------------------------------------------------------ 配置

    def _cfg(self, key: str, default: Any) -> Any:
        try:
            value = self.config.get(key, default)
        except Exception:
            value = default
        return default if value is None else value

    def _cfg_bool(self, key: str, default: bool) -> bool:
        v = self._cfg(key, default)
        if isinstance(v, str):
            return v.strip().lower() in {"1", "true", "yes", "on", "开启"}
        return bool(v)

    def _enabled(self) -> bool:
        return self._cfg_bool("enabled", True)

    def _allowed(self, event: AstrMessageEvent) -> bool:
        allowed = core.as_list(
            self._cfg("allowed_group_ids", ["请填写群号"]),
            ["请填写群号"],
        )
        allowed = [str(x).strip() for x in allowed if str(x).strip()]
        if not allowed:
            return True
        try:
            gid = event.get_group_id()
        except Exception:
            gid = None
        if gid is None or str(gid).strip() == "":
            return True  # 私聊不拦
        return str(gid).strip() in allowed

    def _post_time(self, state: dict | None = None) -> str:
        if state:
            v = str(state.get("post_time") or "").strip()
            if v:
                return v
        return str(self._cfg("post_time", "21:30")).strip() or "21:30"

    # ------------------------------------------------------------ 状态

    def _ensure_state(self) -> dict:
        state = core.load_json(self.state_path, None)
        if not isinstance(state, dict):
            state = {
                "active": False,
                "start_day": 0,
                "days": int(self._cfg("default_days", 14)),
                "last_post_day": 0,
                "stops": core.parse_stops(self._cfg("stops", core.DEFAULT_STOPS)),
                "umo": "",
                "place_cursor": 0,
            }
        state.setdefault("stops", core.parse_stops(self._cfg("stops", core.DEFAULT_STOPS)))
        state.setdefault("days", int(self._cfg("default_days", 14)))
        state.setdefault("last_post_day", 0)
        state.setdefault("place_cursor", 0)
        state.setdefault("umo", "")
        state.setdefault("active", False)
        state.setdefault("start_day", 0)
        return state

    def _load_state(self) -> dict:
        state = self._ensure_state()
        return state

    def _save_state(self, state: dict) -> None:
        core.save_json(self.state_path, state)

    def _import_legacy_if_any(self) -> None:
        path = str(self._cfg("legacy_state_path", "") or "").strip()
        if not path:
            return
        legacy = core.resolve_path(path, self.plugin_dir)
        if not legacy.exists():
            self.logger.warning("legacy_state_path 不存在：%s", legacy)
            return
        current = self._ensure_state()
        if current.get("active"):
            return
        imported = core.import_legacy_state(legacy, core.parse_stops(self._cfg("stops", core.DEFAULT_STOPS)))
        if imported:
            self._save_state(imported)
            self.logger.info("已从 %s 导入旅行状态", legacy)

    # ------------------------------------------------------------ 命令：/旅游

    @filter.command("旅游")
    async def travel(self, event: AstrMessageEvent):
        """旅行模式：开始、状态、改天数、结束。"""
        if not self._enabled():
            yield event.plain_result("旅行明信片插件未启用，请在 AstrBot 插件配置里打开。")
            return
        if not self._allowed(event):
            yield event.plain_result("此功能只在指定群开放。")
            return

        raw = (event.message_str or "").strip()
        rest = re.sub(r"^/?\s*旅游", "", raw).strip()
        tokens = [x for x in re.split(r"[\s，,]+", rest) if x]
        state = self._load_state()

        if not tokens:
            if state.get("active"):
                yield event.plain_result(self._travel_status(state))
            else:
                async for result in self._start_trip(event, state, ""):
                    yield result
            return

        action = tokens[0]
        if action in {"开始", "start", "出发"}:
            async for result in self._start_trip(event, state, " ".join(tokens[1:])):
                yield result
        elif action in {"状态", "查询", "status", "进度"}:
            yield event.plain_result(self._travel_status(state))
        elif action in {"结束", "stop", "回家", "终止"}:
            if not state.get("active"):
                yield event.plain_result("当前没有进行中的旅行。")
                return
            state["active"] = False
            self._save_state(state)
            yield event.plain_result("旅行已结束，日记和明信片都留在 data 里了。")
        elif action in {"改", "天数", "day", "days"}:
            value = tokens[1] if len(tokens) > 1 else ""
            try:
                days = max(1, int(value))
            except Exception:
                yield event.plain_result("用法：/旅游 改 14")
                return
            if not state.get("active"):
                yield event.plain_result("当前没有旅行，先 /旅游 开始。")
                return
            state["days"] = days
            self._save_state(state)
            yield event.plain_result(f"行程天数已改为 {days} 天。")
        elif action in {"帮助", "help", "?", "？"}:
            yield event.plain_result(self._help_text())
        else:
            yield event.plain_result(self._help_text())

    async def _start_trip(self, event: AstrMessageEvent, state: dict, arg: str):
        days = int(self._cfg("default_days", 14))
        if arg.strip():
            try:
                days = max(1, int(re.search(r"\d+", arg).group(0)))
            except Exception:
                days = int(self._cfg("default_days", 14))

        stops = core.parse_stops(self._cfg("stops", core.DEFAULT_STOPS))
        state = core.new_state(stops, days)
        state["post_time"] = self._post_time(None)
        target = str(self._cfg("target_umo", "") or "").strip()
        state["umo"] = target or getattr(event, "unified_msg_origin", "") or ""
        if not state["umo"]:
            self.logger.warning("没有拿到 unified_msg_origin，自动寄片会找不到群")
        self._save_state(state)

        yield event.plain_result(
            f"旅行开始：{days} 天，{len(stops)} 个站点，今晚 {state['post_time']} 起每天寄一张明信片。\n"
            "发送 /旅游 状态 查看进度，/旅游 结束 提前收尾。"
        )

    def _travel_status(self, state: dict) -> str:
        if not state.get("active"):
            return f"当前没有旅行。发送 /旅游 开始 开启默认 {self._cfg('default_days', 14)} 天行程。"
        day = core.day_index(int(state.get("start_day", 0)))
        days = int(state.get("days", 14))
        stops = core.parse_stops(state.get("stops"))
        stop = core.stop_for_day(stops, day)
        post_time = self._post_time(state)
        if day > days:
            return f"行程已走完（{days} 天，最后一站：{stops[-1]['name'] if stops else '新西兰'}）。发送 /旅游 结束 收尾。"
        last = int(state.get("last_post_day", 0) or 0)
        posted = "今天已寄" if last >= date.today().toordinal() else f"今天 {post_time} 寄"
        return (
            f"旅行中：第 {day}/{days} 天，当前站：{stop['name']}。\n"
            f"明信片：{posted}；发送 /明信片 可随时手动寄一张。"
        )

    def _help_text(self) -> str:
        return (
            "旅行明信片用法：\n"
            "/旅游 开始 [天数] — 开始旅行，默认 14 天\n"
            "/旅游 状态 — 查看第几天、当前站、今天寄没寄\n"
            "/旅游 改 14 — 修改总天数\n"
            "/旅游 结束 — 提前结束\n"
            "/明信片 [地点] — 手动生成一张；不带地点则用当前站/轮换地点"
        )

    # ------------------------------------------------------------ 命令：/明信片

    @filter.command("明信片")
    async def postcard(self, event: AstrMessageEvent):
        """生成并寄出一张旅行明信片。"""
        if not self._enabled():
            yield event.plain_result("旅行明信片插件未启用，请在 AstrBot 插件配置里打开。")
            return
        if not self._allowed(event):
            yield event.plain_result("此功能只在指定群开放。")
            return
        if not self._cfg_bool("cmd_enabled", True):
            yield event.plain_result("手动 /明信片 已关闭；自动寄片不受影响。")
            return

        raw = (event.message_str or "").strip()
        place_arg = re.sub(r"^/?\s*明信片", "", raw).strip()
        state = self._load_state()
        today = date.today()
        day = core.day_index(int(state.get("start_day", 0)), today) if state.get("active") else 1

        if place_arg:
            place = place_arg
        elif state.get("active") and day <= int(state.get("days", 14)):
            place = core.stop_for_day(core.parse_stops(state.get("stops")), day)["name"]
        else:
            place = core.pick_place(
                core.parse_places(self._cfg("places", core.DEFAULT_PLACES)),
                state,
                today,
            )

        try:
            path = await self._make_card(place, day)
        except Exception as e:
            self.logger.exception("明信片生成失败")
            yield event.plain_result(f"明信片生成失败：{self._safe_error(e)}")
            return

        caption = core.caption_for(place, str(self._cfg("caption_template", core.CAPTION_TEMPLATE)))
        if state.get("active"):
            caption = f"第 {day}/{int(state.get('days', 14))} 天 · {place}\n{caption}"
        yield event.chain_result([
            Comp.Plain(caption),
            Comp.Image.fromFileSystem(str(path)),
        ])

    # ------------------------------------------------------------ 出图/包装

    def _char_ref_path(self) -> str:
        """WebUI 上传的角色图优先；没有上传时用 char_ref 路径。"""
        value = self._cfg("char_ref_upload", [])
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    item = item.get("path") or item.get("file") or item.get("url") or ""
                if str(item).strip():
                    return str(item).strip()
        elif isinstance(value, dict):
            return str(value.get("path") or value.get("file") or value.get("url") or "").strip()
        elif isinstance(value, str) and value.strip():
            return value.strip()
        return str(self._cfg("char_ref", "char-ref/char-front.png") or "").strip()

    async def _make_card(self, place: str, day: int) -> Path:
        async with self._lock:
            ref_dir_path = core.resolve_path(str(self._cfg("ref_dir", "ref-images")), self.plugin_dir)
            scene_ref = core.find_ref_image(place, ref_dir_path)
            refs, has_char = core.resolve_refs(
                place,
                ref_dir_path,
                self._char_ref_path(),
                self.plugin_dir,
            )
            has_scene = scene_ref is not None

            prompt = core.build_prompt(
                place,
                str(self._cfg("who", "")),
                has_scene,
                has_char,
            )
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            out_dir = self.cards_dir / f"{stamp}-{core.safe_filename(place)}"
            out_dir.mkdir(parents=True, exist_ok=True)
            raw_path = out_dir / "raw.png"

            api_key = str(self._cfg("api_key", "") or "").strip()
            await core.generate_image(
                api_base=str(self._cfg("api_base", "https://api.apiyi.com/v1")),
                api_key=api_key,
                model=str(self._cfg("api_model", "gemini-nano-banana-3")),
                prompt=prompt,
                refs=refs,
                size=str(self._cfg("size", "1024x1536")),
                timeout=float(self._cfg("request_timeout", 360)),
                mode=str(self._cfg("api_mode", "auto")),
                thinking_level=str(self._cfg("thinking_level", "minimal")),
                out_path=raw_path,
            )

            text = core.caption_for(place, str(self._cfg("caption_template", core.CAPTION_TEMPLATE)))
            if not self._cfg_bool("pack", True):
                return raw_path
            try:
                return await asyncio.to_thread(
                    core.pack_card,
                    raw_path,
                    place,
                    date.today(),
                    text,
                    str(self._cfg("who", "")),
                    out_dir,
                    self.plugin_dir,
                    str(self._cfg("frame_py", "frame.py")),
                    str(self._cfg("style", "auto")),
                    str(self._cfg("python_exec", "")),
                    float(self._cfg("pack_timeout", 120)),
                    True,
                )
            except Exception:
                self.logger.exception("frame.py 包装失败，先发明信片原图")
                return raw_path

    @staticmethod
    def _safe_error(e: Exception) -> str:
        text = str(e)
        text = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "sk-***", text)
        return text[:300]

    # ------------------------------------------------------------ 自动寄片

    async def _scheduler(self) -> None:
        self.logger.info("旅行明信片调度器已启动")
        while True:
            try:
                if self._cfg_bool("enabled", True) and self._cfg_bool("daily", True):
                    await self._maybe_daily_post()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception("自动寄片循环异常")
                self._last_error_at = time.time()
                await asyncio.sleep(60)
                continue
            await asyncio.sleep(30)

    async def _maybe_daily_post(self) -> None:
        state = self._load_state()
        if not state.get("active"):
            return
        today = date.today()
        day = core.day_index(int(state.get("start_day", 0)), today)
        days = int(state.get("days", 14))
        if day > days:
            state["active"] = False
            self._save_state(state)
            self.logger.info("旅行已走完 %s 天，自动停止", days)
            return
        post_time = self._post_time(state)
        if datetime.now() < datetime.combine(today, datetime.strptime(post_time, "%H:%M").time()):
            return
        if int(state.get("last_post_day", 0) or 0) >= today.toordinal():
            return

        umo = str(state.get("umo") or self._cfg("target_umo", "") or "").strip()
        if not umo:
            self.logger.warning("自动寄片缺少目标会话 UMO，跳过；请在群里 /旅游 开始 或配置 target_umo")
            return
        place = core.stop_for_day(core.parse_stops(state.get("stops")), day)["name"]
        try:
            path = await self._make_card(place, day)
            caption = core.caption_for(place, str(self._cfg("caption_template", core.CAPTION_TEMPLATE)))
            message = f"第 {day}/{days} 天 · {place}\n{caption}"
            chain = MessageChain().message(message).file_image(str(path))
            await self.context.send_message(umo, chain)
            state["last_post_day"] = today.toordinal()
            self._save_state(state)
            self._append_diary(today, day, place, caption)
            self.logger.info("已寄出第 %s 天明信片：%s", day, place)
        except Exception:
            self.logger.exception("自动寄片失败，稍后重试")
            raise

    def _append_diary(self, today: date, day: int, place: str, text: str) -> None:
        try:
            with self.diary_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(core.diary_line(today, day, place, text), ensure_ascii=False) + "\n")
        except Exception:
            self.logger.exception("写旅行日记失败")
