"""Declarative OpenAI/Anthropic function-calling tool schemas for the Side Agent."""

from __future__ import annotations

from typing import Any

READ_ONLY_TOOLS = frozenset(
    {
        "list_profiles",
        "snapshot_page",
        "screenshot_page",
        "wait_for_page",
        "compare_windows_snapshots",
        "read_window_memory",
        "save_window_memory",
        "load_skill",
        "export_data_table",
        "create_profile",
        "list_calendar_posts",
        "list_schedules",
        "read_activity_logs",
        "check_proxy_purity",
        "ai_accounts_list",
        "ai_web_dashboard",
        "ai_web_check_window",
        "ecommerce_dashboard",
        "ecommerce_preflight_store",
        "social_analytics_summary",
        "social_list_warmup_plans",
    }
)

# Strict zero-mutation observation tools permitted in scheduled `mode="safe"` read-only runs.
STRICT_SAFE_READ_ONLY_TOOLS = READ_ONLY_TOOLS - {"create_profile", "save_window_memory"}



_MAX_SNAPSHOT_WINDOWS = 8
_INPUT_MODE_SCHEMA = {
    "type": "string",
    "enum": ["auto", "human", "fast"],
    "description": "输入模式：auto（默认，社媒/高风控/登录页自动启用生物特征拟人轨迹与击键，普通页面与常规任务自动走快速直达模式）、human（强制拟人生物特征）、fast（强制快速直达）。",
}
_SNAPSHOT_READ_PARAMETERS = {
    "text_offset": {"type": "integer", "minimum": 0, "description": "默认 0；续读时传上次返回的 next_text_offset。"},
    "requested_fields": {
        "type": "array", "maxItems": 12, "items": {"type": "string", "minLength": 1, "maxLength": 80},
        "description": "核对具体字段时传入页面上的字面标签；在整篇正文中查找第一处命中，返回原文片段。命中标签本身不能证明读到了值。",
    },
    "scope": {
        "type": "string",
        "enum": ["all", "viewport"],
        "description": "可选：默认 all；传 viewport 时先按当前可视视口过滤交互控件，再应用元素上限。",
    },
}

_SCHEDULE_TRIGGER_PARAMETERS = {
    "mode": {
        "type": "string",
        "enum": ["daily", "multi_time", "interval", "once", "manual"],
        "description": "触发方式：daily=每天一个时间，multi_time=每天多个时间，interval=固定间隔，once=指定日期只执行一次，manual=仅手动按需运行（不自动定时）",
    },
    "run_at": {"type": "string", "description": "once 必填：执行日期和时间（按本机时间），格式 YYYY-MM-DDTHH:MM，必须晚于当前时间"},
    "time_of_day": {"type": "string", "description": "daily 触发时间 HH:MM（如 09:00）"},
    "run_times": {"type": "array", "items": {"type": "string"}, "maxItems": 8, "description": "multi_time 的多个触发时间，如 [\"09:00\", \"21:00\"]"},
    "weekdays": {
        "type": "array",
        "items": {"type": "integer", "minimum": 1, "maximum": 7},
        "description": "可选：daily / multi_time 只在这些星期执行（1=周一，7=周日，默认每天）",
    },
    "interval_minutes": {"type": "integer", "minimum": 5, "maximum": 1440, "description": "interval 触发间隔分钟数"},
}
_SCHEDULE_POST_ACTION_SCHEMA = {
    "type": "string",
    "enum": ["hibernate", "keep", "stop"],
    "description": "action=ai_agent 执行完后如何处理由任务自动打开的窗口：hibernate=休眠省内存（默认），keep=保持打开，stop=关闭",
}
_SCHEDULE_RETRY_PARAMETERS = {
    "retry_max_attempts": {
        "type": "integer",
        "minimum": 0,
        "maximum": 10,
        "description": "可选：任务执行失败（含模型调用失败、单次任务失败）后的最大自动重试次数，0 表示不重试（默认 0，建议 1–5）",
    },
    "retry_delay_minutes": {
        "type": "integer",
        "minimum": 1,
        "maximum": 1440,
        "description": "可选：自动重试间隔分钟数（1–1440，默认 5）",
    },
}
_FLOW_STEPS_SCHEMA = {
    "type": "array",
    "maxItems": 30,
    "description": "action=custom_flow 时的有序轻量 RPA 动作步骤列表（最多 30 步），正常按 0 Token 确定性执行。",
    "items": {
        "type": "object",
        "properties": {
            "type": {
                "type": "string",
                "enum": ["navigate", "click", "fill", "press", "wait", "scroll", "extract"],
                "description": "步骤动作类型",
            },
            "url": {"type": "string", "description": "navigate 目标网址（http/https）"},
            "selector": {"type": "string", "description": "元素 CSS / Shadow 选择器（支持 >>> 穿透）"},
            "text": {"type": "string", "description": "按钮/链接可见文字（click 兜底定位或无选择器时直接按文字点）"},
            "value": {"type": "string", "description": "fill 输入内容"},
            "key": {"type": "string", "description": "press 按键名，如 Enter / Escape / Tab"},
            "seconds": {"type": "number", "description": "wait 等待秒数（0.1–30）"},
            "delta_y": {"type": "number", "description": "scroll 纵向滚动像素（默认 600）"},
            "optional": {"type": "boolean", "description": "设为 true 时元素不存在自动跳过不报错（适合偶发弹窗）"},
            "label": {"type": "string", "description": "可选步骤备注"},
        },
        "required": ["type"],
    },
}

AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_profiles",
            "description": "查询当前所有指纹浏览器窗口环境（返回序号 seq、profile_id、名称、社媒平台 social_platform、推断平台 inferred_platforms、账号用户名 account_username、运行状态 status、代理 IP、运行中窗口的实时打开标签页 open_tabs，以及该窗口是否存有独立记忆 has_memory）。运行中窗口自动排在最前；支持中英文平台名（如 抖音/douyin、小红书/xiaohongshu、B站/bilibili、油管/youtube、推特/x）。操作前优先调用以复用已有/运行中窗口。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "可选：按名称、账号用户名、备注、已打开标签页标题/URL 或中文平台名模糊筛选"},
                    "platform": {"type": "string", "description": "可选：按社媒平台筛选，如 douyin/抖音, xiaohongshu/小红书, tiktok, x, instagram, facebook, reddit, youtube, bilibili"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_account_choice",
            "description": "当匹配到多个候选账号无法唯一确定，或者需要让用户在界面卡片上直观勾选要操作的一个或多个窗口时，调用此工具向用户弹出「可勾选账号选择卡片」。",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "向用户展示的选择提示语，如：检测到您有多个社媒账号，请勾选本次要操作的窗口："},
                    "candidate_profile_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "候选窗口的 profile_id 列表",
                    },
                    "allow_multiple": {"type": "boolean", "description": "是否允许用户同时勾选多个窗口，默认 true"},
                },
                "required": ["question", "candidate_profile_ids"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_human_takeover",
            "description": (
                "当页面出现验证码（CAPTCHA / Cloudflare / 滑块）、扫码登录、手机 2FA 确认、风控拦截或需要人工登录/支付核验时，"
                "立即调用此工具暂停自动化，向用户弹出「需要人工接管」卡片并提供一键打开接管大屏按钮。"
                "用户完成人工操作并点击「交还 AI 继续」后，对话会自动从当前断点恢复，你再调用 snapshot_page 确认最新页面继续执行。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string", "description": "需要用户接管的运行中窗口 ID"},
                    "reason": {"type": "string", "description": "简短原因（如：检测到 Cloudflare 人机验证 / 需要微信扫码登录 / 需要手机 2FA 确认）"},
                    "instructions": {"type": "string", "description": "给用户的明确操作指引，完成后点「交还 AI 继续」即可"},
                },
                "required": ["profile_id", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_window_memory",
            "description": "读取指定浏览器窗口的独立持久记忆（包括该账号的人设定位 persona、标准作业流程 sop_playbook、记忆事实库 facts、上次访问网址及最近操作历史 recent）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                },
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_window_memory",
            "description": "为指定浏览器窗口保存或更新独立长期记忆（例如用户交代的账号人设、标准作业流程 SOP、发帖语言风格、赛道标签、运营禁忌或重要状态）。不同窗口的记忆完全独立隔离。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "persona": {"type": "string", "description": "可选：更新该窗口账号的整体人设/风格定位描述"},
                    "sop_playbook": {
                        "type": "string",
                        "description": "可选：保存或更新该窗口的标准作业流程 SOP（常用入口 URL、跑通的操作步骤顺序、关键选择器与避坑提示）",
                    },
                    "key": {"type": "string", "description": "可选：结构化记忆条目的键名（如 发帖语言、常用标签、内容禁忌）"},
                    "value": {"type": "string", "description": "可选：结构化记忆条目的内容"},
                },
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "load_skill",
            "description": "按名称读取技能流程与红线。任务匹配时先加载技能，遇到引用时按需读取参考资料。next_offset 非空时继续读取。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "可用技能目录中的名称，如 social-ops"},
                    "reference": {"type": "string", "description": "可选，技能中的 Markdown 链接，如 references/guide.md、../同级技能名/references/guide.md 或 ../同级技能名/SKILL.md。仅支持已启用的技能。"},
                    "offset": {"type": "integer", "minimum": 0, "description": "续读时传入上次返回的 next_offset"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "export_data_table",
            "description": "将任意结构化数据渲染为对话内的交互式数据卡片，提供表格预览、JSON 视图以及一键导出 Excel (.xlsx) / CSV / JSON / Markdown 文件。无论数据来自 run_browser_steps 页面读取还是你的整理汇总，只要用户需要表格、Excel、CSV 或 JSON 导出，必须调用此工具（切勿回复无法生成 .xlsx 或只贴纯文本 CSV）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "数据表标题 / 导出文件名前缀，例如 Amazon_Kitchen_BestSellers"},
                    "rows": {
                        "type": "array",
                        "items": {"type": "object", "additionalProperties": True},
                        "description": "结构化数据行列表，每行是一个键值对字典（列名 -> 值）",
                    },
                    "summary": {"type": "string", "description": "可选：数据来源或简要说明"},
                },
                "required": ["title", "rows"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_profile",
            "description": "由 AI 创建一个全新的独立指纹浏览器窗口（Canvas/Audio 噪声档位跟随全局新建环境偏好设置，默认归入指定模块）。严禁在已有同平台运行中或已有窗口可用时盲目重复新建；仅当用户明确要求新建窗口或当前窗口被风控/地区受限需要全新环境时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "新窗口名称，例如 独立调研窗口"},
                    "module": {
                        "type": "string",
                        "enum": ["social", "ai_web", "ecommerce"],
                        "description": "所属模块，默认 social（社媒运营）",
                    },
                    "startup_url": {"type": "string", "description": "可选：窗口启动页网址"},
                    "force_new": {"type": "boolean", "description": "默认 false；仅当用户明确要求在已有同平台运行窗口之外再新建第二个窗口时传 true"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "launch_profile",
            "description": "在后台静默启动单个指定的指纹浏览器环境，并将实时画面回传到控制台内嵌小窗口（保持后台不动，不跳到前台覆盖控制台）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                },
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "batch_launch_profiles",
            "description": "同时在后台静默启动多个指纹浏览器环境，并将所有窗口实时画面回传到控制台内嵌监视器。默认保持后台静默不跳前；仅当用户明确要求把外部桌面窗口平铺到屏幕时才传 arrange_layout。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "要同时打开的多个窗口 profile_id 列表",
                    },
                    "arrange_layout": {
                        "type": "string",
                        "enum": ["none", "grid", "horizontal", "cascade"],
                        "description": "默认传 none（保持后台静默不跳前）；仅当用户明确要求在桌面上排列外部窗口时才传 grid / horizontal / cascade",
                    },
                },
                "required": ["profile_ids"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "batch_dispatch_windows",
            "description": "多窗口真并发编排器：同时在多个浏览器窗口后台静默并发执行跳转、自动填表、拟人鼠标点击、差异化文案逐字输入或滚轮浏览（所有目标窗口在同一时刻同步驱动，控制台四宫格可同时看到双鼠/多鼠移动与炫彩边框）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "description": "每个窗口的独立并发子任务列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "profile_id": {"type": "string"},
                                "url": {"type": "string", "description": "可选：先跳转到该网址"},
                                "autofill": {"type": "boolean", "description": "可选：是否自动填入该窗口托管的账密/2FA"},
                                "click_selector": {"type": "string", "description": "可选：以贝塞尔拟人鼠标曲线点击的元素 CSS 选择器"},
                                "selector": {"type": "string", "description": "可选：输入目标框的 CSS 选择器"},
                                "text": {"type": "string", "description": "可选：为该窗口单独定制并逐字拟人输入的文案草稿"},
                                "clear": {"type": "boolean", "description": "输入前是否清空原内容"},
                                "scroll_y": {"type": "number", "description": "可选：惯性滚轮上下滑动像素距离（正数向下）"},
                                "key": {"type": "string", "description": "可选：按下指定键盘按键（如 Enter, Tab, Escape）"},
                                "input_mode": _INPUT_MODE_SCHEMA,
                                "purpose": {
                                    "type": "string",
                                    "enum": ["navigate", "focus_input", "publish_or_submit", "other"],
                                    "description": "若 click_selector 是点击最终发布/提交按钮，必须传 publish_or_submit",
                                },
                            },
                            "required": ["profile_id"],
                        },
                    },
                    "input_mode": _INPUT_MODE_SCHEMA,
                    "arrange_layout": {
                        "type": "string",
                        "enum": ["none", "grid", "horizontal", "cascade"],
                        "description": "默认传 none 保持外部窗口静默不动；仅当用户明确要求排列桌面窗口时才传布局",
                    },
                },
                "required": ["tasks"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compare_windows_snapshots",
            "description": f"并发读取各窗口当前页面的正文、URL、标题与可选截图。每批最多 {_MAX_SNAPSHOT_WINDOWS} 个不同窗口，更多窗口须分批全部读取。若字段未出现且 next_text_offset 非空，并发调用 snapshot_page，用各窗返回的 target_id 和偏移续读同一标签页。滚动不会翻动正文分页。页面读取数与截图数分开计数，两者均不表示字段已读全。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_ids": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": _MAX_SNAPSHOT_WINDOWS,
                        "description": "按读取顺序列出不同窗口的 ID。",
                        "items": {"type": "string", "minLength": 1},
                    },
                    **_SNAPSHOT_READ_PARAMETERS,
                },
                "required": ["profile_ids"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "stop_profile",
            "description": "关闭正在运行的指纹浏览器窗口并保存便携登录态。",
            "parameters": {
                "type": "object",
                "properties": {"profile_id": {"type": "string"}},
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "arrange_windows",
            "description": "将当前打开的多个桌面浏览器窗口一键整齐排列在屏幕上。",
            "parameters": {
                "type": "object",
                "properties": {
                    "layout": {"type": "string", "enum": ["grid", "horizontal", "cascade"]},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "navigate_page",
            "description": "在已打开的浏览器窗口中跳转到指定网址（若窗口内已有同站点标签页，会自动复用该标签页）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "url": {"type": "string"},
                    "target_id": {"type": "string", "description": "可选：指定要跳转的标签页 target_id"},
                },
                "required": ["profile_id", "url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "snapshot_page",
            "description": "读取单窗页面标题、URL、正文和交互元素（默认 scope=viewport 仅返回当前可视区控件，翻页后再读下一屏；需整页控件时传 scope=all）。每个元素附带带新鲜度与节点指纹守卫的 ref（snap-ref:...），后续 click_element / type_text_human 优先传 ref 可防页面变动误点。若字段未出现且 next_text_offset 非空，传回同一 target_id 和该偏移续读，并核对 URL 是否仍是同一页面。偏移为空且没有证据时应报告未读到。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "target_id": {"type": "string", "description": "指定标签页；续读时使用首次结果中的 target_id。"},
                    **_SNAPSHOT_READ_PARAMETERS,
                    "scope": {
                        "type": "string",
                        "enum": ["viewport", "all"],
                        "description": "可选：默认 viewport（先按当前可视视口过滤交互控件，再应用元素上限）；需要整页控件时传 all。",
                    },
                },
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "screenshot_page",
            "description": "截取目标浏览器窗口的实时画面；展示给用户的同时，多模态模型可直接查看画面内容（适用于识别页面图片、海报、图表、二维码、视觉布局与报错）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "target_id": {"type": "string", "description": "可选：指定标签页 target_id"},
                },
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait_for_page",
            "description": "等待页面满足指定 CSS 选择器、状态（visible/attached/hidden）、文本或 URL 子串条件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "selector": {"type": "string"},
                    "text": {"type": "string"},
                    "url_contains": {"type": "string"},
                    "state": {"type": "string", "enum": ["visible", "attached", "hidden"], "description": "选择器等待状态，默认 visible"},
                    "target_id": {"type": "string"},
                    "timeout": {"type": "number"},
                },
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "autofill_login",
            "description": "自动识别当前登录页的用户名框、密码框、2FA 验证码框，并以拟人击键节奏填入该环境已托管的账密与实时 6 位 2FA 验证码。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "target_id": {"type": "string", "description": "可选：目标标签页 target_id"},
                    "submit": {"type": "boolean"},
                },
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_profile_totp",
            "description": "获取目标窗口当前实时的 6 位 2FA 动态验证码及剩余有效秒数。",
            "parameters": {
                "type": "object",
                "properties": {"profile_id": {"type": "string"}},
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_text_human",
            "description": "在当前页面输入贴文、评论、表单或选择 `<select>` 选项（零 paste 剪贴板事件；支持用户在确认卡片中直接在线微调文案）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "text": {"type": "string", "description": "要输入的正文内容"},
                    "selector": {"type": "string", "description": "目标输入框/下拉框选择器（优先 snap-ref:...）；已聚焦可留空"},
                    "target_id": {"type": "string", "description": "可选：目标标签页 target_id（多标签页时必填防串台）"},
                    "clear": {"type": "boolean"},
                    "input_mode": _INPUT_MODE_SCHEMA,
                },
                "required": ["profile_id", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "click_element",
            "description": "点击页面元素或 `(x, y)` 坐标（支持弹窗处理 `dialog='accept'|'dismiss'`、双击/右键）。注意：点击最终「发布/Post/Tweet/发送/提交」按钮时，purpose 必须传 'publish_or_submit'！",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "selector": {"type": "string", "description": "目标元素：优先传 snapshot_page 返回的 ref（snap-ref:... 或 frame-ref:...）；也兼容 CSS 或 text=...；坐标点击时可留空"},
                    "x": {"type": "number", "description": "可选：视口 X 坐标（用于 canvas/地图点击）"},
                    "y": {"type": "number", "description": "可选：视口 Y 坐标"},
                    "target_id": {"type": "string", "description": "可选：目标标签页 target_id（多标签页时必填防串台）"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"]},
                    "click_count": {"type": "integer", "minimum": 1, "maximum": 3},
                    "dialog": {"type": "string", "enum": ["accept", "dismiss"], "description": "可选：点击会触发 JS alert/confirm/prompt 弹窗时预先声明处理动作"},
                    "prompt_text": {"type": "string", "description": "可选：当 dialog='accept' 且为 prompt 弹窗时填入的文本"},
                    "input_mode": _INPUT_MODE_SCHEMA,
                    "purpose": {
                        "type": "string",
                        "enum": ["navigate", "focus_input", "publish_or_submit", "other"],
                    },
                },
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scroll_page",
            "description": "滑动页面或内部滚动容器（支持 delta_y/delta_x、容器 selector 与 target_id）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "delta_y": {"type": "number"},
                    "delta_x": {"type": "number"},
                    "selector": {"type": "string", "description": "可选：要滚动的内部弹窗/侧边栏容器选择器"},
                    "target_id": {"type": "string", "description": "可选：目标标签页 target_id"},
                    "input_mode": _INPUT_MODE_SCHEMA,
                },
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "press_key",
            "description": "在当前窗口按下指定键盘按键或组合键（如 Enter, Tab, Escape, Home, Control+a, Shift+Enter）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "key": {"type": "string"},
                    "target_id": {"type": "string", "description": "可选：目标标签页 target_id"},
                    "dialog": {"type": "string", "enum": ["accept", "dismiss"]},
                    "prompt_text": {"type": "string"},
                    "is_submit": {"type": "boolean"},
                    "input_mode": _INPUT_MODE_SCHEMA,
                },
                "required": ["profile_id", "key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "handle_dialog",
            "description": "确认或取消当前打开的 JS alert / confirm / prompt 阻塞弹窗。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "accept": {"type": "boolean", "description": "是否确认弹窗（默认 false 安全取消；需确认时显式传 true）"},
                    "prompt_text": {"type": "string", "description": "可选：prompt 弹窗输入内容"},
                    "target_id": {"type": "string"},
                },
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "upload_file",
            "description": "将用户附带的媒体库文件（/api/v1/social-ops/media/...）或本地文件注入网页的 `<input type='file'>`（零 Runtime.enable，支持 Shadow DOM 与 iframe）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "file_paths": {"type": "array", "items": {"type": "string"}, "description": "本地文件路径或 /api/v1/social-ops/media/... URL 列表"},
                    "selector": {"type": "string", "description": "可选：文件上传控件选择器（默认 input[type='file']，支持 snap-ref:...）"},
                    "target_id": {"type": "string"},
                },
                "required": ["profile_id", "file_paths"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_tab",
            "description": "列出、新建、切换激活、关闭标签页，或执行后退/前进/刷新（action: list|new|activate|close|back|forward|reload）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "action": {"type": "string", "enum": ["list", "new", "activate", "close", "back", "forward", "reload"]},
                    "target_id": {"type": "string", "description": "activate/close/back/forward/reload 时指定的标签页 ID"},
                    "url": {"type": "string", "description": "action='new' 时要打开的 URL"},
                },
                "required": ["profile_id", "action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "assign_profile_proxy",
            "description": "为指定停止状态的窗口切换直连模式或直接解析绑定一段购买的代理（如 curl -U ... -x ...）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "mode": {"type": "string", "enum": ["direct", "custom"]},
                    "proxy_text": {"type": "string"},
                },
                "required": ["profile_id", "mode"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "warmup_profile",
            "description": "对指定窗口执行 Cookie Robot 自动浏览预热养号。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string"},
                    "preset": {"type": "string", "enum": ["social_global", "ecommerce_us", "tech_creator"]},
                },
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_browser_steps",
            "description": (
                "在单个已启动窗口内按顺序批量执行多步结构化网页动作（默认 input_mode=auto：社媒/高风控页自动启用生物特征轨迹与步间停顿，"
                "普通页面自动高速直达；支持 snapshot_text 的 scope=viewport、wait_for 的 state=visible|attached|hidden、"
                "@1/@2 快照引用与 loc=text:/loc=role:/loc=href:/loc=css: 定位，省 Token 且减少往返）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string", "description": "已启动的目标环境 ID"},
                    "input_mode": _INPUT_MODE_SCHEMA,
                    "steps": {
                        "type": "array",
                        "description": "按顺序执行的动作数组（最多 20 步）",
                        "items": {
                            "type": "object",
                            "properties": {
                                "action": {
                                    "type": "string",
                                    "enum": [
                                        "open_or_reuse_tab",
                                        "snapshot_text",
                                        "click",
                                        "fill",
                                        "select_option",
                                        "hover",
                                        "drag",
                                        "press",
                                        "scroll",
                                        "wait_for",
                                        "handle_dialog",
                                        "go_back",
                                        "go_forward",
                                        "reload",
                                        "use_tab",
                                        "sleep",
                                    ],
                                },
                                "url": {"type": "string"},
                                "target": {"type": "string", "description": "@1/@2、loc=text:...、loc=role:...、loc=href:... 或 CSS 选择器"},
                                "selector": {"type": "string", "description": "target 别名，CSS 选择器或 @N 引用"},
                                "source": {"type": "string", "description": "drag 起点元素选择器或 @N 引用"},
                                "source_x": {"type": "number"},
                                "source_y": {"type": "number"},
                                "target_x": {"type": "number"},
                                "target_y": {"type": "number"},
                                "x": {"type": "number"},
                                "y": {"type": "number"},
                                "button": {"type": "string", "enum": ["left", "right", "middle"]},
                                "click_count": {"type": "integer", "minimum": 1, "maximum": 3},
                                "dialog": {"type": "string", "enum": ["accept", "dismiss"]},
                                "prompt_text": {"type": "string"},
                                "accept": {"type": "boolean"},
                                "switch_to_popup": {"type": "boolean"},
                                "target_id": {"type": "string", "description": "use_tab 目标标签页 ID"},
                                "value": {"type": "string"},
                                "key": {"type": "string"},
                                "text": {"type": "string"},
                                "url_contains": {"type": "string"},
                                "scope": {"type": "string", "enum": ["all", "viewport"]},
                                "state": {"type": "string", "enum": ["visible", "attached", "hidden"]},
                                "max_elements": {"type": "integer"},
                                "include_text": {"type": "boolean"},
                                "text_limit": {"type": "integer"},
                                "delta_x": {"type": "number"},
                                "delta_y": {"type": "number"},
                                "wait": {"type": "boolean"},
                                "speed": {"type": "number"},
                                "seconds": {"type": "number"},
                                "timeout": {"type": "number"},
                                "clear": {"type": "boolean"},
                                "submit": {"type": "boolean"},
                                "humanize": {"type": "boolean"},
                                "input_mode": _INPUT_MODE_SCHEMA,
                                "purpose": {"type": "string", "enum": ["normal", "publish_or_submit"]},
                            },
                            "required": ["action"],
                        },
                    },
                },
                "required": ["profile_id", "steps"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_calendar_posts",
            "description": "查询「定时发帖日历」中的已有排期（可按月份 YYYY-MM、目标窗口或状态筛选），用于查看空档时间、避免撞车或核对已排入的内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "month": {"type": "string", "description": "可选：月份，格式 YYYY-MM，如 2026-12"},
                    "profile_id": {"type": "string", "description": "可选：只查看指定窗口的排期"},
                    "status": {"type": "string", "enum": ["all", "scheduled", "pending_approval", "completed", "failed", "cancelled"], "description": "可选：状态筛选"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule_calendar_post",
            "description": (
                "将用户发来的主题（title）、正文（content_body）、视频/图片素材（media_urls）和目标窗口（profile_id 或多窗口 profile_ids）直接排入「定时发帖日历」。"
                "当用户拖入或附带视频/图片并交代发帖主题、文案、时间和窗口时，优先直接调用此工具排期；支持多窗口一稿多发并自动错峰。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string", "description": "单个目标窗口 ID（与 profile_ids 二选一）"},
                    "profile_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "多个目标窗口 ID（用于一稿多发自动错峰排期）",
                    },
                    "platform": {
                        "type": "string",
                        "description": "社媒平台，如 TikTok、X、Instagram、YouTube、Xiaohongshu、Douyin、Bilibili、Threads、Reddit、LinkedIn、Facebook、Pinterest；留空自动按窗口绑定平台识别",
                    },
                    "title": {"type": "string", "description": "发帖主题 / 标题（必填）"},
                    "content_body": {"type": "string", "description": "发帖正文与 #标签"},
                    "media_urls": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "视频或图片素材列表（用户上传后附带的 /api/v1/social-ops/media/... URL 或本地文件路径）",
                    },
                    "scheduled_at": {"type": "string", "description": "计划发布时间（按本机时间），格式 YYYY-MM-DDTHH:MM，如 2026-12-09T20:00"},
                    "publish_mode": {"type": "string", "enum": ["auto", "draft"], "description": "发布方式：auto=到点全自动发布，draft=仅备好草稿保留窗口待人工确认（默认 auto）"},
                    "stagger_minutes": {"type": "integer", "minimum": 0, "maximum": 1440, "description": "多窗口一稿多发时每窗错峰间隔分钟数（默认 15）"},
                    "jitter_minutes": {"type": "integer", "minimum": 0, "maximum": 180, "description": "随机时间偏移 ±分钟（默认 10，防准点机器人特征）"},
                    "swap_out_after": {"type": "boolean", "description": "发完后是否自动休眠省内存（默认 true）"},
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_calendar_post",
            "description": "管理已有「定时发帖日历」排期：修改发布时间/标题/正文（update）、删除排期（delete）、立即执行（run_now）、一键紧急暂停所有待发（emergency_pause）或恢复已暂停排期（resume_paused）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["update", "delete", "run_now", "emergency_pause", "resume_paused"]},
                    "task_id": {"type": "string", "description": "排期任务 ID（update / delete / run_now 必填，可先调用 list_calendar_posts 获取）"},
                    "scheduled_at": {"type": "string", "description": "update 时新的计划发布时间 YYYY-MM-DDTHH:MM"},
                    "title": {"type": "string", "description": "update 时新的标题"},
                    "content_body": {"type": "string", "description": "update 时新的正文"},
                    "publish_mode": {"type": "string", "enum": ["auto", "draft"], "description": "update 时新的发布模式"},
                    "status": {"type": "string", "enum": ["scheduled", "draft", "cancelled"], "description": "update 时新的状态"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_verification_code",
            "description": "自动读取目标窗口绑定的「接码邮箱窗口」或「自有短信网关手机号」中的最新验证码，并可自动填入当前登录页验证码输入框。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string", "description": "需要接收验证码的目标浏览器窗口 ID"},
                    "channel": {"type": "string", "enum": ["auto", "email", "sms"], "description": "接码渠道：auto（自动按窗口绑定优先邮箱/短信）、email 或 sms"},
                    "auto_fill": {"type": "boolean", "description": "是否自动填入目标窗口页面上的验证码输入框（默认 true）"},
                },
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_proxy_purity",
            "description": "检测代理 IP 或本机系统网络的连通性、出口国家、网络类型（原生家宽/移动蜂窝/本土宽带/机房 IP）以及 0-100 真人/机器纯净度打分；传入 channel='google' 时额外执行 Google 真实归属地、是否被送中（CN）与验证码风控双库交叉核验。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string", "description": "可选：检测指定窗口当前绑定的代理 IP"},
                    "proxy_id": {"type": "string", "description": "可选：检测代理池中指定代理节点 ID"},
                    "target": {"type": "string", "enum": ["proxy", "direct"], "description": "设为 direct 时直接检测本机系统网络公网出口 IP"},
                    "channel": {
                        "type": "string",
                        "enum": ["ipinfo", "google", "decodo", "ipapi", "ipify"],
                        "description": "可选：探测渠道；填 google 可交叉核验 Google 视角归属地、送中风险与人机验证码状态",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ai_window_manage",
            "description": "管理「AI 防封稳定窗口」（Claude / ChatGPT / Gemini / Grok / Perplexity / DeepSeek）：一键新建防封窗口（create）、体检单个窗口 IP+指纹双维度打分（audit）或体检全部 AI 窗口（audit_all）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create", "audit", "audit_all"]},
                    "platform": {"type": "string", "enum": ["claude", "chatgpt", "gemini", "grok", "perplexity", "deepseek", "all"], "description": "AI 平台"},
                    "profile_id": {"type": "string", "description": "audit 时必填的目标窗口 ID"},
                    "name": {"type": "string", "description": "create 时自定义窗口名称（可选）"},
                    "fp_mode": {"type": "string", "enum": ["pure_native", "isolated_persona"], "description": "create 时指纹策略：pure_native=纯净真机防降智，isolated_persona=微噪隔离防关联"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_recurring_schedule",
            "description": "在「定时任务」模块创建一条自动定时调度或手动按需轻量 RPA 动作流（支持 daily/multi_time/interval/once/manual 触发与失败自动重试；可执行 custom_flow 多步 RPA、养号、AI 指令、启动、休眠、关闭或代理批量检测）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "定时任务名称，如「每日早9点自动签到」"},
                    "action": {
                        "type": "string",
                        "enum": ["custom_flow", "warmup", "ai_agent", "launch", "hibernate", "stop", "proxy_check"],
                        "description": "执行动作类型（custom_flow 为 0 Token 多步网页动作流 RPA）",
                    },
                    **_SCHEDULE_TRIGGER_PARAMETERS,
                    "target_ids": {"type": "array", "items": {"type": "string"}, "description": "目标窗口 ID 列表（不填则作用于全部窗口）"},
                    "agent_prompt": {"type": "string", "description": "action=ai_agent 时让 AI 定时执行的自然语言指令"},
                    "steps": _FLOW_STEPS_SCHEMA,
                    "ai_fallback": {"type": "boolean", "description": "action=custom_flow 时开启 AI 异常救场：正常 0 Token，仅某步确定性失败时临时唤起 AI 救场"},
                    "post_action": _SCHEDULE_POST_ACTION_SCHEMA,
                    **_SCHEDULE_RETRY_PARAMETERS,
                },
                "required": ["name", "action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_schedules",
            "description": "查看「定时任务」模块里的已有任务与已保存 RPA 动作流（返回 schedule_id、触发方式、目标窗口、steps 摘要、是否启用、重试配置与待重试状态、下次与上次执行情况），并返回当前本机时间 now。修改、暂停、恢复、立即执行或删除前先调用它获取 schedule_id。发帖排期请用 list_calendar_posts。",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["all", "enabled", "paused"], "description": "可选：按启用状态筛选（默认 all）"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_schedule",
            "description": "管理「定时任务」或已保存 RPA 动作流：修改（update，只传要改的字段，支持修改 steps/ai_fallback 与重试配置）、立即执行（run_now，可传 target_ids 临时覆盖目标窗口）、暂停（pause）、恢复（resume）或删除（delete）。已执行过的单次任务要再次执行，先 update 新的 run_at，再 resume。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["update", "run_now", "pause", "resume", "delete"]},
                    "schedule_id": {"type": "string", "description": "定时任务 ID（先调用 list_schedules 获取）"},
                    "name": {"type": "string", "description": "update 时新的任务名称"},
                    **_SCHEDULE_TRIGGER_PARAMETERS,
                    "target_ids": {"type": "array", "items": {"type": "string"}, "description": "update 时新的目标窗口 ID 列表，或 run_now 时临时覆盖本次要运行的窗口列表"},
                    "agent_prompt": {"type": "string", "description": "update 时新的 AI 指令"},
                    "steps": _FLOW_STEPS_SCHEMA,
                    "ai_fallback": {"type": "boolean", "description": "update 时开启或关闭 custom_flow 的 AI 异常救场"},
                    "post_action": _SCHEDULE_POST_ACTION_SCHEMA,
                    **_SCHEDULE_RETRY_PARAMETERS,
                },
                "required": ["action", "schedule_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dry_run_flow",
            "description": "在单个浏览器窗口实时试跑一条轻量 RPA 动作流（传入 steps 或已保存的 schedule_id），返回每一步的 ok/skipped/ai_fallback/failed 执行轨迹与耗时，便于保存或批量运行前验收。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile_id": {"type": "string", "description": "用于单窗试跑的浏览器窗口 ID 或名称/#序号"},
                    "steps": _FLOW_STEPS_SCHEMA,
                    "schedule_id": {"type": "string", "description": "可选：直接试跑已保存的 custom_flow 定时任务 ID（与 steps 二选一）"},
                    "ai_fallback": {"type": "boolean", "description": "试跑时是否启用 AI 异常救场（默认 false）"},
                },
                "required": ["profile_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_activity_logs",
            "description": (
                "读取 Moltskin「操作日志」的完整记录与详情（支持按动作 action、目标 target_id、关键词 keyword 或只看失败 only_errors 筛选），"
                "用于排查定时任务失败原因、窗口启动/代理异常或近期操作历史。所有敏感信息（密码、API Key、私钥、Cookie、验证码、链接里的账号与 token）会自动脱敏打码。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "可选：按动作类型模糊筛选，如 schedule、schedule.run、schedule.error、profile、proxy、session、agent",
                    },
                    "target_id": {
                        "type": "string",
                        "description": "可选：按目标 ID 筛选（如定时任务 ID sch_...、窗口 ID pf_... 或 #序号、代理 ID px_...）",
                    },
                    "keyword": {
                        "type": "string",
                        "description": "可选：按关键词检索动作或日志详情（如 429、timeout、失败）",
                    },
                    "only_errors": {
                        "type": "boolean",
                        "description": "可选：设为 true 时仅返回报错/失败/告警类日志（默认 false）",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "description": "返回条数上限（默认 30，最大 100）",
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "分页偏移量（默认 0）",
                    },
                },
            },
        },
    },
]


def get_active_agent_tools() -> list[dict[str, Any]]:
    """Return AGENT_TOOLS merged with enabled plugin profile modules and plugin-provided tools."""
    from . import agent_mcp, extensions_loader

    extra_mods: list[str] = []
    for ext in extensions_loader.discover_extensions():
        for mod in ext.profile_modules:
            key = str(mod.get("key") or "").strip().lower()
            if key and key not in extra_mods:
                extra_mods.append(key)
    plugin_tools = extensions_loader.active_agent_tool_schemas()
    mcp_tools = agent_mcp.mcp_tool_schemas()
    if not extra_mods and not plugin_tools and not mcp_tools:
        return AGENT_TOOLS

    tools: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for item in AGENT_TOOLS:
        fn = item.get("function") or {}
        name = str(fn.get("name") or "")
        if name:
            seen_names.add(name)
        if name == "create_profile" and extra_mods:
            params = dict(fn.get("parameters") or {})
            props = dict(params.get("properties") or {})
            mod_prop = dict(props.get("module") or {})
            base_enum = list(mod_prop.get("enum") or [])
            mod_prop["enum"] = base_enum + [k for k in extra_mods if k not in base_enum]
            props["module"] = mod_prop
            params["properties"] = props
            tools.append({**item, "function": {**fn, "parameters": params}})
        else:
            tools.append(item)
    for item in plugin_tools + mcp_tools:
        name = str((item.get("function") or {}).get("name") or "")
        if name and name not in seen_names:
            seen_names.add(name)
            tools.append(item)
    return tools

