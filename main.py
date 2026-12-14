"""AstrBot 插件：/旅游 + /明信片。

设计要点：
- 群号白名单可选，留空则不限制群。
- /旅游 开始、状态、改天数、结束；旅行中每天定时寄出一张明信片。
- /明信片 [地点] 手动生成；旅行中不带地点时用当前站。
- 出图走 API易 Nano Banana 3（Gemini 原生接口），也可切 OpenAI 兼容接口。
- 正反面包装复用 frame.py 和字体。
- 出图是要花钱的：手动有冷却和每日上限，自动寄片失败不重复出图。
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
import astrbot.api.message_components as Comp
from astrbot.api.star import Context, Star

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore

# 让同目录的 postcard_core 可导入（插件以单文件模块方式加载时也能用）
_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

import postcard_core as core  # noqa: E402

# 热重载时 sys.modules 里可能还留着旧版 postcard_core，强制从磁盘重载一次
import importlib  # noqa: E402

try:
    core = importlib.reload(core)
except Exception:  # pragma: no cover
    pass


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
        # 不同会话/用户可以并行出图，用信号量限制总并发，避免一个长请求卡死所有人
        self._sem = asyncio.Semaphore(2)
        self._inflight: set[str] = set()
        self._time_warned = False
        self._bad_post_time_warned = False
        self._last_error_at = 0.0
        # 同一天同一张卡的文案只生成一次（自动寄片和命令都会用到）
        self._caption_cache: dict[str, str] = {}
        self._caption_warned = False

    # ------------------------------------------------------------ 生命周期

    async def initialize(self) -> None:
        self._ensure_state()
        self._import_legacy_if_any()
        self._validate_post_time()
        self._cleanup_cards()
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

    def _cfg_int(self, key: str, default: int) -> int:
        try:
            return int(self._cfg(key, default))
        except Exception:
            return default

    def _cfg_bool(self, key: str, default: bool) -> bool:
        v = self._cfg(key, default)
        if isinstance(v, str):
            return v.strip().lower() in {"1", "true", "yes", "on", "开启"}
        return bool(v)

    def _enabled(self) -> bool:
        return self._cfg_bool("enabled", True)

    # ------------------------------------------------------------ 时间（可配时区）

    def _tz(self):
        name = str(self._cfg("timezone", "Asia/Shanghai") or "").strip() or "Asia/Shanghai"
        if ZoneInfo is None:
            return None
        try:
            return ZoneInfo(name)
        except Exception:
            if not self._time_warned:
                self._time_warned = True
                self.logger.warning("时区 %s 无效，改用宿主机本地时区；请在配置里填如 Asia/Shanghai", name)
            return None

    def _now(self) -> datetime:
        tz = self._tz()
        return datetime.now(tz) if tz else datetime.now()

    def _today(self) -> date:
        return self._now().date()

    def _post_time(self, state: dict | None = None) -> str:
        if state:
            v = str(state.get("post_time") or "").strip()
            if v:
                return v
        return str(self._cfg("post_time", "21:30")).strip() or "21:30"

    @staticmethod
    def _parse_post_time(value: str):
        """支持 21:30 / 2130 / 21：30；非法返回 None。"""
        text = str(value or "").strip().replace("：", ":")
        m = re.fullmatch(r"(\d{1,2}):?(\d{2})", text)
        if not m:
            return None
        h, mi = int(m.group(1)), int(m.group(2))
        if not (0 <= h <= 23 and 0 <= mi <= 59):
            return None
        return (h, mi)

    def _validate_post_time(self) -> bool:
        value = self._post_time(None)
        if self._parse_post_time(value) is None:
            if not self._bad_post_time_warned:
                self._bad_post_time_warned = True
                self.logger.error("post_time 配置非法（%s），自动寄片已停用；请填 21:30 这样的格式", value)
            return False
        return True

    # ------------------------------------------------------------ 权限

    def _allowed(self, event: AstrMessageEvent) -> bool:
        allowed = core.as_list(self._cfg("allowed_group_ids", []), [])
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

    @staticmethod
    def _umo_of(event: AstrMessageEvent) -> str:
        return str(getattr(event, "unified_msg_origin", "") or "").strip()

    def _check_owner(self, event: AstrMessageEvent, state: dict) -> str:
        """结束/改天数只允许发起旅行的会话操作，避免别的群掐断行程。"""
        owner = str(state.get("umo") or "").strip()
        here = self._umo_of(event)
        if owner and here and owner != here:
            return "这次旅行是在别的会话开始的，请回那个会话操作，或在这里 /旅游 开始 新行程。"
        return ""

    # ------------------------------------------------------------ 状态

    def _default_state(self) -> dict:
        return {
            "active": False,
            "start_day": 0,
            "days": self._cfg_int("default_days", 14),
            "last_post_day": 0,
            "stops": core.parse_stops(self._cfg("stops", core.DEFAULT_STOPS)),
            "umo": "",
            "place_cursor": 0,
        }

    def _ensure_state(self) -> dict:
        state = core.load_json(self.state_path, None)
        if not isinstance(state, dict):
            state = self._default_state()
        state.setdefault("stops", core.parse_stops(self._cfg("stops", core.DEFAULT_STOPS)))
        state.setdefault("days", self._cfg_int("default_days", 14))
        state.setdefault("last_post_day", 0)
        state.setdefault("place_cursor", 0)
        state.setdefault("umo", "")
        state.setdefault("active", False)
        state.setdefault("start_day", 0)
        state.setdefault("usage", {})
        state.setdefault("pending", {})
        return state

    def _load_state(self) -> dict:
        return self._ensure_state()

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

    # ------------------------------------------------------------ 费用闸门

    def _usage_today(self, state: dict) -> dict:
        usage = state.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        today = self._today().toordinal()
        if int(usage.get("day", 0) or 0) != today:
            usage = {"day": today, "total": 0, "users": {}}
        usage.setdefault("total", 0)
        usage.setdefault("users", {})
        state["usage"] = usage
        return usage

    def _cost_block_reason(self, event: AstrMessageEvent, state: dict) -> str:
        """手动寄片前的冷却/额度检查，返回拒绝理由，空串表示放行。"""
        cooldown = max(0, self._cfg_int("user_cooldown", 600))
        daily_limit = self._cfg_int("daily_limit", 3)
        global_limit = self._cfg_int("global_daily_limit", 30)
        usage = self._usage_today(state)
        key = self._umo_of(event) or "private"
        if cooldown:
            last = float((state.get("last_manual") or {}).get(key, 0) or 0)
            if time.time() - last < cooldown:
                wait = int(cooldown - (time.time() - last))
                return f"刚寄过啦，{wait} 秒后再来。"
        if daily_limit > 0 and int(usage["users"].get(key, 0)) >= daily_limit:
            return f"今天这个会话的手动额度（{daily_limit} 张）用完了，明天再来。"
        if global_limit > 0 and int(usage.get("total", 0)) >= global_limit:
            return f"今天全站明信片额度（{global_limit} 张）已经用完了。"
        return ""

    def _record_cost(self, event: AstrMessageEvent, state: dict) -> None:
        usage = self._usage_today(state)
        key = self._umo_of(event) or "private"
        usage["total"] = int(usage.get("total", 0)) + 1
        usage["users"][key] = int(usage["users"].get(key, 0)) + 1
        last = state.get("last_manual")
        if not isinstance(last, dict):
            last = {}
        last[key] = time.time()
        state["last_manual"] = last

    # ------------------------------------------------------------ 文案

    def _caption_template(self) -> str:
        return str(self._cfg("caption_template", core.CAPTION_TEMPLATE))

    async def _persona_prompt(self, umo: str | None) -> str:
        """当前会话绑定的人格设定；取不到返回空串。"""
        if not self._cfg_bool("caption_persona", True) or not umo:
            return ""
        pm = getattr(self.context, "persona_manager", None)
        if pm is None:
            return ""
        try:
            persona = await pm.get_default_persona_v3(umo)
        except Exception:
            return ""
        if isinstance(persona, dict):
            text = str(persona.get("prompt") or persona.get("system_prompt") or "")
        else:
            text = str(getattr(persona, "system_prompt", "") or "")
        text = text.strip()
        return text[:1500]

    async def _recent_contexts(self, umo: str | None) -> list[dict]:
        """取会话最近若干条消息，供文案参考；失败返回空列表。"""
        limit = max(0, self._cfg_int("caption_context_messages", 0))
        if limit <= 0 or not umo:
            return []
        cm = getattr(self.context, "conversation_manager", None)
        if cm is None:
            return []
        try:
            cid = await cm.get_curr_conversation_id(umo)
            if not cid:
                return []
            conv = await cm.get_conversation(umo, cid)
            hist = json.loads(getattr(conv, "history", "") or "[]")
        except Exception:
            return []
        if not isinstance(hist, list):
            return []
        max_chars = max(60, self._cfg_int("caption_context_max_chars", 400))
        out: list[dict] = []
        for item in hist:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            content = item.get("content")
            if role not in {"user", "assistant"} or not isinstance(content, str):
                continue
            content = content.strip()
            if not content:
                continue
            if len(content) > max_chars:
                content = content[:max_chars] + "…"
            out.append({"role": role, "content": content})
        return out[-limit:]

    async def _llm_caption(self, place: str, day: int, umo: str | None = None) -> str:
        """让 AstrBot 当前对话模型写正文；任何异常都返回空串走模板。"""
        if not self._cfg_bool("caption_llm", True):
            return ""
        try:
            provider = self.context.get_using_provider()
        except Exception:
            provider = None
        if provider is None:
            if not self._caption_warned:
                self._caption_warned = True
                self.logger.warning("没有可用的对话模型，明信片文案回退模板；在 WebUI 配好模型后自动生效")
            return ""
        system = str(self._cfg("caption_llm_system", "") or "").strip() or (
            "你在扮演一位旅行中的角色，给朋友写明信片。只输出一到两句中文正文，"
            "不加引号、不加署名、不用表情符号。"
        )
        tpl = str(self._cfg(
            "caption_llm_prompt",
            "地点：{place}\n旅行第 {day} 天\n角色：{who}\n请写这张明信片的正文。",
        ))
        who = str(self._cfg("who", "") or "").strip() or "旅行者"
        try:
            prompt = tpl.format(place=place, day=day, who=who)
        except Exception:
            prompt = f"地点：{place}\n请写这张明信片的正文。"
        timeout = max(5.0, float(self._cfg_int("caption_llm_timeout", 20)))
        persona = await self._persona_prompt(umo)
        if persona:
            system = f"你的角色设定：\n{persona}\n\n{system}"
        contexts = await self._recent_contexts(umo)
        try:
            resp = await asyncio.wait_for(
                provider.text_chat(prompt=prompt, system_prompt=system, contexts=contexts or []),
                timeout=timeout,
            )
            text = str(getattr(resp, "completion_text", "") or "").strip()
        except Exception as e:
            why = f"超时 {timeout:.0f}s" if isinstance(e, asyncio.TimeoutError) else self._safe_error(e)
            self.logger.warning("文案模型调用失败，回退模板：%s", why)
            return ""
        text = re.sub(r"[\r\n]+", " ", text).strip().strip("\"'“”「」『』")
        text = re.sub(r"^\s*(明信片|正文)\s*[:：]\s*", "", text)
        if len(text) > 120:
            text = text[:120].rstrip("，。、 ") + "。"
        return text

    async def _caption(self, place: str, day: int, umo: str | None = None) -> str:
        key = f"{self._today().isoformat()}|{place}|{day}"
        cached = self._caption_cache.get(key)
        if cached:
            return cached
        text = ""
        try:
            text = await self._llm_caption(place, day, umo)
        except Exception:
            text = ""
        if not text:
            text = core.caption_for(place, self._caption_template())
        self._caption_cache[key] = text
        return text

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
        if "旅游" in raw:
            rest = raw.split("旅游", 1)[1]
        else:
            rest = re.sub(r"^/?\s*旅游", "", raw)
        rest = rest.strip().lstrip("：:").strip()
        tokens = [x for x in re.split(r"[\s，,]+", rest) if x]
        self.logger.info("travel 解析 raw=%r tokens=%r", raw, tokens)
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
            denied = self._check_owner(event, state)
            if denied:
                yield event.plain_result(denied)
                return
            state["active"] = False
            state["pending"] = {}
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
            denied = self._check_owner(event, state)
            if denied:
                yield event.plain_result(denied)
                return
            state["days"] = days
            self._save_state(state)
            yield event.plain_result(f"行程天数已改为 {days} 天。")
        elif action in {"帮助", "help", "?", "？"}:
            yield event.plain_result(self._help_text())
        else:
            yield event.plain_result(self._help_text())

    async def _start_trip(self, event: AstrMessageEvent, state: dict, arg: str):
        here = self._umo_of(event)
        if state.get("active"):
            owner = str(state.get("umo") or "").strip()
            if owner and here and owner != here:
                yield event.plain_result("别的会话正在进行旅行，先让对方 /旅游 结束，或在这里等它结束。")
                return

        days = self._cfg_int("default_days", 14)
        if arg.strip():
            try:
                days = max(1, int(re.search(r"\d+", arg).group(0)))
            except Exception:
                days = self._cfg_int("default_days", 14)

        stops = core.parse_stops(self._cfg("stops", core.DEFAULT_STOPS))
        state = core.new_state(stops, days, self._today())
        state["post_time"] = self._post_time(None)
        target = str(self._cfg("target_umo", "") or "").strip()
        state["umo"] = target or here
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
        today = self._today()
        day = core.day_index(int(state.get("start_day", 0)), today)
        days = int(state.get("days", 14))
        stops = core.parse_stops(state.get("stops"))
        stop = core.stop_for_day(stops, day)
        post_time = self._post_time(state)
        if day > days:
            return f"行程已走完（{days} 天，最后一站：{stops[-1]['name'] if stops else '新西兰'}）。发送 /旅游 结束 收尾。"
        last = int(state.get("last_post_day", 0) or 0)
        posted = "今天已寄" if last >= today.toordinal() else f"今天 {post_time} 寄"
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
        if "明信片" in raw:
            place_arg = raw.split("明信片", 1)[1].strip()
        else:
            place_arg = re.sub(r"^/?\s*明信片", "", raw).strip()
        self.logger.info("明信片 解析 raw=%r place=%r", raw, place_arg)
        state = self._load_state()
        today = self._today()
        day = core.day_index(int(state.get("start_day", 0)), today) if state.get("active") else 1

        if place_arg:
            ok, place, err = core.sanitize_place(place_arg)
            if not ok:
                yield event.plain_result(err)
                return
        elif state.get("active") and day <= int(state.get("days", 14)):
            place = core.stop_for_day(core.parse_stops(state.get("stops")), day)["name"]
        else:
            place = core.pick_place(
                core.parse_places(self._cfg("places", core.DEFAULT_PLACES)),
                state,
                today,
            )

        blocked = self._cost_block_reason(event, state)
        if blocked:
            yield event.plain_result(blocked)
            return

        try:
            path = await self._make_card(place, day, getattr(event, 'unified_msg_origin', None))
        except Exception as e:
            self.logger.exception("明信片生成失败")
            yield event.plain_result(f"明信片生成失败：{self._safe_error(e)}")
            return

        caption = await self._caption(place, day, event.unified_msg_origin)
        if state.get("active"):
            caption = f"第 {day}/{int(state.get('days', 14))} 天 · {place}\n{caption}"
        self._record_cost(event, state)
        self._save_state(state)  # 顺手落盘 place_cursor 与用量
        self._append_diary(today, day, place, caption)
        self._cleanup_cards()
        yield event.chain_result([
            Comp.Plain(caption),
            Comp.Image.fromFileSystem(str(path)),
        ])

    # ------------------------------------------------------------ 出图/包装

    def _char_ref_path(self) -> str:
        """WebUI 上传的角色图优先；没有上传时用 char_ref 路径。"""
        value = self._cfg("char_ref_upload", [])
        selected = ""
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    item = item.get("path") or item.get("file") or item.get("url") or ""
                if str(item).strip():
                    selected = str(item).strip()
        elif isinstance(value, dict):
            selected = str(value.get("path") or value.get("file") or value.get("url") or "").strip()
        elif isinstance(value, str) and value.strip():
            selected = value.strip()
        if not selected:
            selected = str(self._cfg("char_ref", "") or "").strip()
        if not selected:
            return ""
        if re.match(r"^https?://", selected, re.I):
            self.logger.warning("角色参考图填的是 URL（%s），本地无法读取，本次按纯风景出图；请用上传项", selected[:80])
            return ""
        path = core.resolve_path(selected, self.plugin_dir)
        if not path.exists():
            self.logger.warning("角色参考图不存在（%s），本次按纯风景出图", path)
            return ""
        return str(path)

    async def _make_card(self, place: str, day: int, umo: str | None = None) -> Path:
        key = f"{place}:{day}"
        if key in self._inflight:
            raise RuntimeError("这张正在生成中，等一下再发")
        self._inflight.add(key)
        try:
            async with self._sem:
                return await self._build_card(place, day, umo)
        finally:
            self._inflight.discard(key)

    async def _build_card(self, place: str, day: int, umo: str | None = None) -> Path:
        ref_dir_path = core.resolve_path(str(self._cfg("ref_dir", "ref-images")), self.plugin_dir)
        scene = core.find_ref_image(place, ref_dir_path)
        char = self._char_ref_path()
        refs: list[Path] = []
        if scene is not None:
            refs.append(scene)
        has_char = bool(char)
        if has_char:
            refs.append(Path(char))
        has_scene = scene is not None

        prompt = core.build_prompt(
            place,
            str(self._cfg("who", "")),
            has_scene,
            has_char,
            str(self._cfg("art_style", "") or ""),
        )
        stamp = self._now().strftime("%Y%m%d-%H%M%S")
        out_dir = self.cards_dir / f"{stamp}-{core.safe_filename(place)}"
        out_dir.mkdir(parents=True, exist_ok=True)
        raw_path = out_dir / "raw.png"

        backend = str(self._cfg("backend", "cloud") or "cloud").strip().lower()
        if backend in {"comfy", "comfyui", "local"}:
            await core.comfy_generate(
                comfy_url=str(self._cfg("comfy_url", "http://127.0.0.1:8188")),
                workflow_path=core.resolve_path(str(self._cfg("comfy_workflow", "")), self.plugin_dir),
                prompt=prompt,
                out_path=raw_path,
                timeout=float(self._cfg("comfy_timeout", 300)),
                prompt_node=str(self._cfg("comfy_prompt_node", "") or ""),
                image_node=str(self._cfg("comfy_image_node", "") or ""),
                scene_node=str(self._cfg("comfy_scene_node", "") or ""),
                scene_ref=scene,
                char_refs=[Path(char)] if char else [],
                loras=core.parse_loras(self._cfg("comfy_loras", "")),
            )
        else:
            preset = core.resolve_preset(str(self._cfg("api_preset", "") or ""))
            api_base = str(self._cfg("api_base", "https://api.apiyi.com/v1"))
            api_model = str(self._cfg("api_model", "gemini-nano-banana-3"))
            api_mode = str(self._cfg("api_mode", "auto"))
            size = str(self._cfg("size", "1024x1536"))
            if preset:
                api_base = preset["api_base"]
                api_model = preset["api_model"]
                api_mode = preset["api_mode"]
                size = preset.get("size") or size
            api_key = str(self._cfg("api_key", "") or "").strip()
            await core.generate_image(
                api_base=api_base,
                api_key=api_key,
                model=api_model,
                prompt=prompt,
                refs=refs,
                size=size,
                timeout=float(self._cfg("request_timeout", 180)),
                mode=api_mode,
                thinking_level=str(self._cfg("thinking_level", "minimal")),
                out_path=raw_path,
            )

        text = await self._caption(place, day, umo)
        if not self._cfg_bool("pack", True):
            return raw_path
        style = str(self._cfg("style", "auto") or "auto").strip()
        try:
            return await asyncio.to_thread(
                core.pack_card,
                raw_path,
                place,
                self._today(),
                text,
                str(self._cfg("who", "")),
                out_dir,
                self.plugin_dir,
                str(self._cfg("frame_py", "frame.py")),
                style,
                str(self._cfg("python_exec", "")),
                float(self._cfg("pack_timeout", 90)),
                style.lower() in {"", "auto"},
            )
        except Exception:
            self.logger.exception("frame.py 包装失败，先发明信片原图")
            return raw_path

    @staticmethod
    def _safe_error(e: Exception) -> str:
        text = str(e)
        text = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "sk-***", text)
        return text[:300]

    # ------------------------------------------------------------ 磁盘清理

    def _cleanup_cards(self) -> None:
        keep_days = max(0, self._cfg_int("keep_days", 30))
        keep_cards = max(0, self._cfg_int("keep_cards", 200))
        try:
            dirs = [p for p in self.cards_dir.iterdir() if p.is_dir()]
        except Exception:
            return
        dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        cutoff = time.time() - keep_days * 86400 if keep_days else None
        removed = 0
        for idx, d in enumerate(dirs):
            try:
                too_old = cutoff is not None and d.stat().st_mtime < cutoff
                too_many = keep_cards and idx >= keep_cards
                if too_old or too_many:
                    shutil.rmtree(d, ignore_errors=True)
                    removed += 1
            except Exception:
                continue
        if removed:
            self.logger.info("清理了 %s 个过期明信片目录", removed)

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
        today = self._today()
        day = core.day_index(int(state.get("start_day", 0)), today)
        days = int(state.get("days", 14))
        if day > days:
            state["active"] = False
            state["pending"] = {}
            self._save_state(state)
            self.logger.info("旅行已走完 %s 天，自动停止", days)
            return

        if not self._validate_post_time():
            return
        hh, mm = self._parse_post_time(self._post_time(state))
        if self._now().hour * 60 + self._now().minute < hh * 60 + mm:
            return
        if int(state.get("last_post_day", 0) or 0) >= today.toordinal():
            return

        # 失败退避：同一天连续失败时拉长重试间隔，且当天有次数上限
        fail = state.get("fail") if isinstance(state.get("fail"), dict) else {}
        if int(fail.get("day", 0) or 0) == today.toordinal():
            if float(fail.get("next", 0) or 0) > time.time():
                return
            if int(fail.get("count", 0) or 0) >= max(1, self._cfg_int("daily_fail_limit", 5)):
                return

        umo = str(state.get("umo") or self._cfg("target_umo", "") or "").strip()
        if not umo:
            self.logger.warning("自动寄片缺少目标会话 UMO，跳过；请在群里 /旅游 开始 或配置 target_umo")
            return
        place = core.stop_for_day(core.parse_stops(state.get("stops")), day)["name"]

        # 复用已经生成好的图：发送失败只重发，不再调用付费接口
        pending = state.get("pending") if isinstance(state.get("pending"), dict) else {}
        path: Path | None = None
        if int(pending.get("day", 0) or 0) == today.toordinal() and pending.get("path"):
            cand = Path(str(pending["path"]))
            if cand.exists():
                path = cand
                self.logger.info("复用已生成的明信片：%s", cand.name)

        if path is None:
            try:
                path = await self._make_card(place, day, umo)
            except Exception as e:
                state["fail"] = self._bump_fail(fail, today)
                self._save_state(state)
                self.logger.warning("自动寄片出图失败（今日第 %s 次）：%s", state["fail"]["count"], self._safe_error(e))
                return
            state["pending"] = {"day": today.toordinal(), "path": str(path), "place": place}
            self._save_state(state)

        caption = await self._caption(place, day, umo)
        message = f"第 {day}/{days} 天 · {place}\n{caption}"
        try:
            chain = MessageChain().message(message).file_image(str(path))
            await self.context.send_message(umo, chain)
        except Exception as e:
            state["fail"] = self._bump_fail(fail, today)
            self._save_state(state)
            self.logger.warning("自动寄片发送失败（今日第 %s 次），图已保留，稍后只重发：%s", state["fail"]["count"], self._safe_error(e))
            return

        state["last_post_day"] = today.toordinal()
        state["pending"] = {}
        state["fail"] = {}
        self._save_state(state)
        self._append_diary(today, day, place, caption)
        self._cleanup_cards()
        self.logger.info("已寄出第 %s 天明信片：%s", day, place)

    @staticmethod
    def _bump_fail(fail: dict, today: date) -> dict:
        count = int(fail.get("count", 0) or 0) + 1 if int(fail.get("day", 0) or 0) == today.toordinal() else 1
        backoff = min(900, 60 * (5 ** max(0, count - 1)))
        return {"day": today.toordinal(), "count": count, "next": time.time() + backoff}

    def _append_diary(self, today: date, day: int, place: str, text: str) -> None:
        try:
            with self.diary_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(core.diary_line(today, day, place, text), ensure_ascii=False) + "\n")
        except Exception:
            self.logger.exception("写旅行日记失败")