# 摇篮园的旅行日记（AstrBot 插件）

旅行模式 + 自定义角色明信片。发送 `/旅游 开始` 后，每天定时把一张旅行明信片寄到当前会话；也可以随时用 `/明信片 [地点]` 手动寄一张。

插件不预设角色名，也不附带角色参考图。默认生成纯风景明信片；上传自己的角色图后，才会把角色放进风景里。

## 功能

- `/旅游 开始 [天数]`：开始旅行，默认 14 天；站点按 `stops` 顺序轮换。
- `/旅游 状态`：查看第几天、当前站、今天寄没寄。
- `/旅游 改 14`：修改总天数。
- `/旅游 结束`：提前收尾。
- `/明信片 [地点]`：手动生成一张；不带地点时，旅行中用当前站，非旅行状态从 `places` 轮换。
- 自动寄片：旅行中每天 `post_time`（默认 21:30）发到 `/旅游 开始` 所在会话；如果配置了 `target_umo` 则优先用它。
- 明信片会自动调用 `frame.py` 合成正反面，正反面一起发。

## 安装

1. 把整个 `astrbot_plugin_travel_postcard` 文件夹放进 AstrBot 的 `data/plugins/`。
2. 安装依赖（或在 AstrBot 插件页点安装依赖）：

```bash
pip install -r requirements.txt
```

3. 在 AstrBot WebUI → 插件 → 摇篮园的旅行日记 → 配置，至少填写：
   - `api_key`：生图服务的 key（不要提交到公开仓库）。
   - `api_base`：默认 `https://api.apiyi.com/v1`；也可以换成兼容的 OpenAI/Gemini 生图接口。
   - `api_model`：默认 `gemini-nano-banana-3`。
4. 重载插件，在群里或私聊发 `/旅游 开始`。

## 配置要点

- `enabled`：总开关。
- `cmd_enabled`：单独控制手动 `/明信片`，自动寄片不受影响。
- `daily`：自动寄片开关。
- `pack`：是否调用 `frame.py` 合成正反面；关闭只发原图。
- `python_exec`：留空使用 AstrBot 自带的 Python（推荐）；只有需要指定外部解释器时才填绝对路径。
- `who`：角色名，默认留空。留空时不写具体名字，只按参考图保持角色外观；不会预设任何角色名。
- `char_ref_upload`：WebUI 里直接上传角色正面图或三视图；上传后优先使用它。三视图也能用，但正面单图通常更稳。
- `char_ref`：角色参考图路径，默认留空；留空就是纯风景明信片。一般用上面的上传项即可。
- `ref_dir`：景点参考图目录，默认 `ref-images`；可选，把自己拍的/有授权的景点图放进去，文件名与地点名尽量一致。
- `allowed_group_ids`：留空不限制；填群号则只在这些群响应，私聊不受限制。
- `target_umo`：固定自动寄片的目标会话；留空则发到 `/旅游 开始` 所在会话。
- `timezone`：默认 `Asia/Shanghai`。Docker 里宿主机大多是 UTC，不填会差 8 小时。
- `user_cooldown` / `daily_limit` / `global_daily_limit`：手动寄片的冷却（默认 600 秒）、单会话每日上限（默认 3 张）、全站每日上限（默认 30 张），防止刷图烧钱。
- `daily_fail_limit`：自动寄片每天最多尝试几次（默认 5），失败按 1/5/15 分钟退避；图生成成功后发送失败只重发，不会重复调用付费接口。
- `keep_days` / `keep_cards`：卡片保留天数（默认 30 天）与最大数量（默认 200 张），启动和寄片后自动清理。
- `style`：卡面样式，默认 `auto`；也可指定 `cream`、`ba-navy`、`kraft-sage`、`minimal` 等 `frame.py` 里的样式 id。
- `art_style`：有人物时的画风要求，留空用内置默认（日系二次元插画、清晰线稿平涂、明确不要写实照片质感）。有角色参考图时整段提示词按插画写，不再要求“像随手拍的真实照片”。
- `request_timeout` / `pack_timeout`：出图与包装超时，默认 180 / 90 秒。
- `backend`：出图后端，`cloud`（默认，走第三方 API）或 `comfy`（提交到本地 ComfyUI）。
- `api_preset`：云端预设，选中后自动套用地址与模型，覆盖 `api_base` / `api_model` / `api_mode`。内置 `nb3`（Nano Banana 3 / API易）、`seedream-4`（火山方舟，尺寸 2048×2048）、`gpt-image-1`（OpenAI）；选「自定义」才用手填值。Seedream 和 GPT 需要你自己有对应平台的 key。
- `comfy_url` / `comfy_workflow`：`backend=comfy` 时生效。工作流要用 ComfyUI 的「保存(API 格式)」导出，插件会自动把提示词写进第一个 `CLIPTextEncode`，参考图上传后回填到 `LoadImage`。
- `comfy_prompt_node` / `comfy_image_node`：可选，按 `节点id:字段`（如 `6:text`）指定提示词或参考图节点；留空自动识别。
- `comfy_scene_node`：景点实景图写进哪个节点，通常接 ControlNet 的 `LoadImage`（如 `10:image`）。场景图和角色图分开投递，互不抢占；配合 SnapRef 这类角色节点时，实景图不会变成第二个角色。`comfy_image_node` 支持逗号写多个节点，SnapRef 那种列表输入可以一次接多张视图。
- `comfy_loras`：额外挂的 LoRA，逗号或换行分隔、可带强度，例如 `moss\角色\摇篮园.safetensors:0.9, moss\画风\xx.safetensors:0.6`。插件会自动在 `UNETLoader` 后面串成 `LoraLoaderModelOnly` 链并把下游的 model 连接改到链尾，工作流里原有的 LoRA 保留不动；找不到底模加载器会明确报错。
- `comfy_timeout`：本地出图超时，默认 300 秒，显卡慢就往大调。
- `legacy_state_path`：可选，兼容旧版 `vacation-state.json`，首次加载且本地没有进行中旅行时会导入。
- `caption_llm`：卡背文案是否交给 AstrBot 当前的对话模型来写，默认开。没有可用模型、调用失败或超时都会自动回退到 `caption_template`，不影响出图。
- `caption_llm_system` / `caption_llm_prompt`：文案的系统提示词与请求模板，后者支持 `{place}`、`{day}`、`{who}`。
- `caption_llm_timeout`：文案模型超时秒数，默认 20。同一天同一张卡的文案只生成一次，自动寄片和手动命令共用。
- `caption_persona`：是否让文案继承当前会话绑定的人格设定（默认开）。打开后会把人在 AstrBot 里配置的人格提示词附加进文案请求，口吻跟着人格走；取不到人格时自动忽略。
- `caption_context_messages`：文案参考最近多少条会话消息，默认 0（不读历史）。大于 0 时会把这个会话最近的若干条消息一起交给模型，记忆类插件只要往会话上下文里写了内容就能被读到。
- `caption_context_max_chars`：单条历史消息的截断长度，默认 400，防止历史过长顶爆提示词。
- `caption_template`：模板文案，也是 LLM 不可用时的回退内容，支持 `{place}`。

## 目录

```
astrbot_plugin_travel_postcard/
├── main.py                 # AstrBot 命令与调度
├── postcard_core.py        # 出图/选点/包装/状态核心
├── frame.py                # 正反面包装
├── fonts/                  # 包装字体（LXGW WenKai 子集，OFL）
├── logo.png                # 插件图标
├── _conf_schema.json       # WebUI 配置
├── metadata.yaml
├── requirements.txt
└── README.md
```

运行数据写到 `data/plugin_data/astrbot_plugin_travel_postcard/`：`state.json`、`diary.jsonl`、`cards/`。

`ref-images/` 和 `char-ref/` 不随插件附带，按需自行创建。

## 注意

- 自动寄片依赖 AstrBot 运行中；停机那天不会补寄，恢复后只寄当天这一张。
- 同一时间只建议一个机器人实例跑旅行，避免重复发。
- QQ 空间图文没有做；当前只发群/会话。
- 机器人自己发的消息不会触发插件；测试请用另一个账号发命令。
- 字体使用 LXGW WenKai 的 OFL 子集，许可证见 `fonts/FONT-LICENSE.txt`。
- 生图 API 的 key 只放在本机 AstrBot 配置里，不要写进插件源码或提交到仓库。

## 更新记录

- 0.2.8：发布到插件市场的首个 ComfyUI 版本；补充描述、修正版本号重复。
- 0.2.7：本地 ComfyUI 支持挂自定义 LoRA（`comfy_loras`，可带强度、可多条），自动串进底模之后的模型链，工作流原有 LoRA 不受影响。
- 0.2.6：ComfyUI 后端支持场景图与角色图分行投递（`comfy_scene_node`），可同时接 ControlNet 实景约束与 SnapRef 角色节点；`comfy_image_node` 支持逗号多节点和列表输入；非 ASCII 文件名上传前自动转 ASCII，避免 ComfyUI 百分号编码。
- 0.2.5：新增出图后端选择（云端 API / 本地 ComfyUI）与云端模型预设（Nano Banana 3、Seedream 4.0、GPT-Image-1）；ComfyUI 走 `/prompt` 提交 API 格式工作流，参考图自动上传并回填 `LoadImage`。
- 0.2.4：修复有角色参考图时人物偶尔被画成写实照片的问题——有人物时提示词改为插画口径，新增 `art_style` 画风要求（默认二次元插画、明确不写实）。
- 0.2.3：文案可继承当前会话的人格设定，可选参考最近若干条会话消息（供记忆类插件生效）；同步日记里记录的文案与地点。
- 0.2.2：卡背文案可选由对话模型生成（`caption_llm`，失败自动回退模板）；命令解析兼容消息文本前缀的身份标记；未知卡面样式回退到 `cream` 而不是报错。
- 0.2.1：修字体、费用闸门与地名注入等缺陷，补时区与磁盘清理。
- 0.2.0：公开发布版，默认不含角色名与群限制。
