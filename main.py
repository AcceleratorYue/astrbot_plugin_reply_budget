#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AstrBot 人类式发言预算插件。

只做生成前提示，不做事后改写。按场景拆分预算：
- 群聊闲谈：一句 10～15 字，短反应优先；
- 被直接对话：20～30 字，正面回答；
- 任务/知识：按需展开，不强行压短。

同时按需提示 keep_silent、表情包兜底、反讽识别、生活经历边界等。

作者：AcceleratorYue
"""

from __future__ import annotations

import re
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, Reply
from astrbot.api.star import Context, Star
try:
    from .homophone_notes import build_homophone_note, build_image_humor_note
except ImportError:  # pragma: no cover - direct script execution
    from homophone_notes import build_homophone_note, build_image_humor_note

try:  # 本地补丁 2026-12-09：把每轮变化的指令挂到本轮用户消息尾部，保护提示词前缀缓存
    from astrbot.core.agent.message import TextPart
except Exception:  # pragma: no cover - 极简环境缺该模块
    TextPart = None  # type: ignore[assignment]


def _append_extra_instruction(req: Any, text: str) -> bool:
    """把指令追加到 extra_user_content_parts（本轮用户消息尾部）。

    system_prompt 位于提示词最前端，任何每轮变化的内容都会让前缀缓存整段作废；
    挂到用户消息尾部后，人设与历史构成稳定前缀，可显著提升缓存命中率。
    返回 True 表示已挂到尾部；False 表示需回退老写法。

    Args:
        req: 当前 LLM 请求对象。
        text: 要注入的指令文本。

    Returns:
        是否成功挂到用户消息尾部。
    """
    if TextPart is None:
        return False
    try:
        parts = getattr(req, "extra_user_content_parts", None)
        if parts is None or not isinstance(parts, list):
            return False
        for part in parts:
            if getattr(part, "text", None) == text:
                return True
        part = TextPart(text=text)
        mark_as_temp = getattr(part, "mark_as_temp", None)
        if callable(mark_as_temp):
            part = mark_as_temp() or part
        parts.append(part)
        return True
    except Exception:
        logger.warning("[ReplyBudget] 追加到用户消息失败，回退 system_prompt", exc_info=True)
        return False

VERSION = "0.6.9"
LOG = "[ReplyBudget]"

DEFAULT_TASK_KEYWORDS = [
    "完整步骤",
    "详细教程",
    "代码",
    "脚本",
    "帮我写",
    "完整方案",
    "长文",
]

# 这些工具只用于判断“当前模型是否真的能调用”，不会凭空注册。
MEME_TOOL_NAMES = {"search_memes", "send_meme", "qq_react"}
FILE_EDIT_TOOL_NAMES = {
    "astrbot_file_edit_tool",
    "astrbot_file_write_tool",
    "astrbot_execute_shell",
    "astrbot_execute_python",
}

# 任务意图：动作词 + 文件/代码/看板等对象，或对象 + 进度/完成状态。
# 关键词表只覆盖显式词；这里兜底“给看板补注释”“把代码改一下”这类说法。
TASK_INTENT_RE = re.compile(
    r"(?:"
    r"(?:补|加|改|写|做|整理|生成|检查|修|更新|替换|删|添|补上|加上|改成|整理成)"
    r"[^。！？\n]{0,16}"
    r"(?:注释|看板|参数|文件|代码|表格|文档|脚本|html|md|readme|配置|样式|页面|图片)"
    r"|"
    r"(?:注释|看板|参数|文件|代码|表格|文档|脚本|html|md|readme|配置|样式|页面|图片)"
    r"[^。！？\n]{0,16}"
    r"(?:补|加|改|写|做|整理|生成|检查|修|更新|替换|删|添|补上|加上|改成|整理成)"
    r"|"
    r"(?:看板|注释|代码|文件|表格|文档|脚本)[^。！？\n]{0,12}"
    r"(?:做好|做完|完成|进度|到哪|好了吗|怎么样)"
    r")",
    re.IGNORECASE,
)


class ReplyBudgetPlugin(Star):
    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self._config = config
        logger.info(f"{LOG} 插件 v{VERSION} 已加载")

    def _cfg(self, key: str, default: Any = None) -> Any:
        if self._config is None:
            return default
        try:
            return self._config.get(key, default)
        except Exception:
            return default

    def _bool(self, key: str, default: bool) -> bool:
        value = self._cfg(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on", "是", "开"}
        return default if value is None else bool(value)

    def _int(self, key: str, default: int, minimum: int = 0) -> int:
        try:
            value = int(self._cfg(key, default))
        except (TypeError, ValueError):
            return default
        return max(minimum, value)

    def _str(self, key: str, default: str) -> str:
        return str(self._cfg(key, default) or default).strip()

    def _list(self, key: str, default: list[str]) -> list[str]:
        raw = self._cfg(key, default)
        if not isinstance(raw, (list, tuple)):
            return list(default)
        out = [str(item).strip() for item in raw if str(item).strip()]
        return out or list(default)

    def _platform_enabled(self, event: AstrMessageEvent) -> bool:
        try:
            is_group = event.is_private_chat() is False
        except Exception:
            is_group = False
        key = "enable_in_groups" if is_group else "enable_in_private"
        return self._bool(key, True)

    def _debug(self, message: str) -> None:
        if self._bool("debug_log", False):
            logger.info(f"{LOG} {message}")

    # ---------------------------- 场景判断 ---------------------------- #

    @staticmethod
    def _message_chain(event: AstrMessageEvent) -> list[Any]:
        chain = getattr(getattr(event, "message_obj", None), "message", None)
        return chain if isinstance(chain, list) else []

    def _is_direct(self, event: AstrMessageEvent) -> bool:
        try:
            if event.is_private_chat():
                return True
        except Exception:
            pass
        if getattr(event, "is_at_or_wake_command", False):
            return True

        self_id = ""
        try:
            self_id = str(event.get_self_id() or "")
        except Exception:
            pass
        for component in self._message_chain(event):
            try:
                if isinstance(component, At):
                    if self_id and str(component.qq) == self_id:
                        return True
                elif isinstance(component, Reply):
                    if self_id and str(component.sender_id) == self_id:
                        return True
            except Exception:
                continue
        return False

    def _is_task(self, user_text: str, event: Any | None = None) -> bool:
        text = str(user_text or "")
        # Exclude system/cron/autonomous wakeups and synthetic follow-up prompt templates from task detection:
        # those prompts contain instructions ("工作区文件/Python工具", group chat quotes with "代码") that are not user work orders.
        if event is not None:
            if getattr(event, "event_kind", "") == "agent_wakeup":
                return False
            if str(getattr(event, "source", "") or "") in {"cron", "background_task"}:
                return False
        stripped = text.lstrip()
        if stripped.startswith("【群聊续聊") or "群友在接你刚才的话" in stripped[:120]:
            return False
        if stripped.startswith("[内生自主生活回合"):
            return False
        # Strip tag wrappers like <system_reminder>...</system_reminder> or <reply_budget> before matching keywords
        text_clean = re.sub(r"<([a-zA-Z_][\w-]*)[^>\n]*>.*?</\1>", " ", text, flags=re.S)
        text_clean = re.sub(r"</?[a-zA-Z_][^>\n]{0,50}>", " ", text_clean)
        lowered = text_clean.casefold()
        if any(
            keyword.casefold() in lowered
            for keyword in self._list("task_keywords", DEFAULT_TASK_KEYWORDS)
        ):
            return True
        return bool(TASK_INTENT_RE.search(text_clean))

    def _mode(self, event: AstrMessageEvent, user_text: str) -> str:
        if self._is_task(user_text, event=event):
            return "task"
        if self._is_direct(event):
            return "direct"
        return "casual"

    @staticmethod
    def _tool_names(req: Any) -> set[str]:
        """从 ProviderRequest 读取当前真实可用的工具名。"""
        func_tool = getattr(req, "func_tool", None)
        if func_tool is None:
            return set()
        try:
            names = getattr(func_tool, "names", None)
            if callable(names):
                return {str(name) for name in names()}
        except Exception:
            pass
        if isinstance(func_tool, dict):
            return {str(name) for name in func_tool}
        if isinstance(func_tool, (list, tuple, set)):
            return {str(name) for name in func_tool}
        return set()

    # ---------------------------- 提示词 ---------------------------- #

    def _legacy_block(self) -> str:
        budget = self._int("soft_budget_chars", 60, minimum=10)
        return f"""<reply_budget>
这轮我按平时聊天来，大概 {budget} 个汉字，别写长。
闲聊就说短句、口语，语法不完整也没关系；只有对方明确要长内容、完整步骤或详细解释，我才展开。
先说我自己的判断或态度，别只复述、附和；我很少直接说“认同”，贴个表情已经算很给面子了。
这轮要是不想说话、插不上嘴，或者少说更自然，那就少说，或者不接。
</reply_budget>"""

    def _chat_lines(
        self,
        target: int,
        maximum: int,
        has_keep_silent: bool,
        has_meme: bool,
        *,
        direct: bool,
        has_edit_tools: bool = False,
        planner_approved: bool = False,
    ) -> list[str]:
        if direct:
            intro = (
                f"对方在直接跟我说话，也可能只是闲聊。我默认说一句 {target} 字左右，"
                f"最多 {maximum} 字；该正面回答就正面回答。"
            )
            reaction = (
                "先给我自己的判断或短反应；被明确提问就正面答，但别复述对方，"
                "也别一条条接。"
            )
        else:
            intro = f"这是群聊闲谈。我默认只发一句 {target} 字左右，最多 {maximum} 字。"
            reaction = (
                "先说我怎么看，或者给个短反应；不复述对方，也不一条条接。"
                if self._bool("prefer_own_view", True)
                else "给个短反应就行，别复述对方，也别一条条接。"
            )

        lines = [
            intro,
            reaction,
            "看不懂梗、有歧义或容易说错时，短反应/表情包就好，别硬解释。",
        ]
        if direct and has_edit_tools:
            lines.append(
                "如果对方是在让我改文件、代码、看板或补注释，不要只答应；"
                "能调用文件工具就当场做，做不了就直说，别假装完成。"
            )
        if self._bool("use_meme_fallback", True) and has_meme:
            lines.append("想给反应时可以叫 search_memes / send_meme / qq_react。")

        silence_mode = "off" if planner_approved else self._str("silence_mode", "conditional")
        if silence_mode != "off":
            if has_keep_silent:
                if direct:
                    if silence_mode == "aggressive":
                        lines.append(
                            "对方要是骚扰、无理纠缠或我完全不想接，可以直接沉默，不必硬回。"
                        )
                    else:
                        lines.append(
                            "对方在骚扰、没意义或你不想接时可以沉默或婉拒；普通的友善提问再正常回应。"
                        )
                elif silence_mode == "aggressive":
                    lines.append("群聊闲聊不必每句都接，没兴致或不想接就放心静默，不用解释。")
                else:
                    lines.append(
                        "没表达欲、插不上话，或者少说更自然，直接沉默。"
                    )
            else:
                lines.append(
                    "没表达欲或不想接就少说，别为了参与硬找话。"
                )

        if self._bool("refusal_guard", True) and not planner_approved:
            lines.extend(
                self._refusal_lines(
                    can_silence=bool(has_keep_silent and silence_mode != "off")
                )
            )

        lines.append(
            "别老说“我同意/认同/说得对”；点赞或贴表情已经是很高的认可了。"
        )
        extra: list[str] = []
        if self._bool("avoid_word_repetition", True):
            extra.append("一句话里尽量别重复同一个词")
        if self._bool("sarcasm_aware", True):
            extra.append("反话看上下文，别只信字面：夸奖若跟眼前发生的事明显对不上、又带起哄阴阳的口气，才可能在说反话；别人正常夸你、随口客气时别多心。听懂弦外之音后自然接，别把话里的弯子摊开解释")
        if self._bool("experience_guard", True):
            extra.append("没真实经历别编细节，卖个萌或不接，比硬答自然")
        if self._bool("knowledge_fallback", True):
            extra.append("讲知识先给结论，用聊天口吻")
        if extra:
            lines.append("；".join(extra) + "。")
        return lines

    def _refusal_lines(self, *, can_silence: bool) -> list[str]:
        """被纠缠时的中止规则：第二次只给结论，第三次起闭嘴。"""
        return [
            "被纠缠时：第二次只给一句结论，不解释、不道歉、不承诺“下次注意”。",
            (
                "第三次起直接沉默，不再补收尾句。"
                if can_silence
                else "第三次起不再展开，一句收尾。"
            ),
            "被我自己的空话（“这就去”“行吧行吧”“嗯嗯”）引着追问时，不辩护、不补充，"
            "认一句“那句是随口说的”就结束，或者不接。",
            "辱骂、刷屏、纯挑衅：不长篇辩论说教，要么冷脸一句刺回去噎死对方，要么直接沉默。",
            "不要问对方“为什么一直问我”，不要复述对方原话，不要说“我已经回答过了”。",
            "对方换了说法但问题是新的，照常回，别拿这条当拒绝的理由。",
        ]

    def _task_lines(
        self,
        *,
        has_keep_silent: bool = True,
        silence_mode: str = "conditional",
    ) -> list[str]:
        lines = [
            "任务若真接下来了就认真做，别为了短省掉必要的步骤、代码或关键条件。",
            "先给结论，再按需要补充；保持聊天口吻，别写成客服模板。",
            "别用 Markdown：不要 **加粗**、*斜体*、- 分点、# 标题或表格；要分步骤就用普通短句分行写。",
            "接不接先看是谁开口、什么态度：主人或我真愿意帮的人我全力帮；不熟的人随口使唤、态度差或硬派的差事，我可以直接拒绝，不必交差。",
            "如果是改文件、代码或看板且我决定要做，不要只口头答应；能做就当场做，做不了就直说卡在哪。",
            "拒绝别人的非分要求或无理支使时，一句干脆自然的话即可，不用找一堆理由，也不用道歉。",
        ]
        if has_keep_silent and silence_mode != "off":
            lines.append(self._refusal_lines(can_silence=True)[1])
        return lines


    def _soft_budget_block(
        self, event: AstrMessageEvent | None = None, req: Any = None
    ) -> str:
        if not self._bool("human_speech_mode", True):
            return self._legacy_block()

        user_text = str(getattr(event, "message_str", "") or "") if event else ""
        mode = self._mode(event, user_text) if event else "casual"
        tools = self._tool_names(req)
        has_keep_silent = "keep_silent" in tools
        has_meme = bool(tools & MEME_TOOL_NAMES)
        has_edit_tools = bool(tools & FILE_EDIT_TOOL_NAMES)

        getter = getattr(event, "get_extra", None) if event else None
        planner_approved = False
        if callable(getter):
            try:
                turn_mode = str(getter("reply_turn_mode", "") or "")
                planner_approved = turn_mode in ("proactive_allowed", "followup_allowed")
            except Exception:
                planner_approved = False
        hab_scale = 1.0
        hab_nudge = ""
        if callable(getter):
            try:
                hab_scale = max(
                    0.35,
                    min(1.30, float(getter("_habitat_budget_scale", 1.0) or 1.0)),
                )
            except (TypeError, ValueError):
                hab_scale = 1.0
            try:
                hab_nudge = str(getter("_habitat_sleep_silence_nudge", "") or "").strip()
            except Exception:
                hab_nudge = ""

        if mode == "task":
            lines = self._task_lines(has_keep_silent="keep_silent" in tools, silence_mode=self._str("silence_mode", "conditional"))
        elif mode == "direct":
            base_target = self._int("direct_target_chars", 20, minimum=5)
            base_max = max(base_target, self._int("direct_max_chars", 30, minimum=10))
            if planner_approved:
                base_target = max(base_target, 18)
                base_max = max(base_max, 40)
            target = max(4, round(base_target * hab_scale))
            maximum = max(target, round(base_max * hab_scale))
            lines = self._chat_lines(
                target, maximum, has_keep_silent, has_meme, direct=True,
                has_edit_tools=has_edit_tools, planner_approved=planner_approved,
            )
        else:
            base_target = self._int("casual_target_chars", 12, minimum=3)
            base_max = max(base_target, self._int("casual_max_chars", 20, minimum=5))
            if planner_approved:
                base_target = max(base_target, 16)
                base_max = max(base_max, 38)
            target = max(4, round(base_target * hab_scale))
            maximum = max(target, round(base_max * hab_scale))
            lines = self._chat_lines(
                target, maximum, has_keep_silent, has_meme, direct=False,
                has_edit_tools=has_edit_tools,
                planner_approved=planner_approved,
            )
            try:
                active = bool(
                    event and event.get_extra("active_reply_triggered", False)
                )
            except Exception:
                active = False
            if active:
                lines.append(
                    "这轮是我主动接话：只补一句最想说的，没必要的细节就省。"
                )
        if mode != "task" and hab_nudge == "strong" and has_keep_silent:
            lines.append(
                "当前生物钟处于深睡/极低欲望阶段，非紧急闲聊优先直接调用 keep_silent 安静休息，不要硬接。"
            )

        self._debug(
            f"注入模式={mode} target={target if mode != 'task' else '-'} "
            f"keep_silent={has_keep_silent} meme={has_meme}"
        )
        return "<reply_budget>\n" + "\n".join(lines) + "\n</reply_budget>"

    @filter.on_llm_request(priority=-100000)
    async def inject_soft_budget(self, event: AstrMessageEvent, req: Any) -> None:
        """在每个聊天请求的系统提示末尾追加当前场景的发言策略。

        使用较低优先级，确保它排在人格、工具提示和场景注入之后，
        避免被后续拼接的大段系统提示稀释。
        """
        if not self._bool("enable", True) or not self._platform_enabled(event):
            return
        try:
            block = self._soft_budget_block(event, req)
            if not block:
                return
            # 本地补丁 2026-12-09：优先进用户消息尾部（保护前缀缓存），
            # 老版本没有 extra_user_content_parts 时才回退到 system_prompt。
            if self._bool("homophone_notes_enabled", True):
                try:
                    note = build_homophone_note(
                        event,
                        req,
                        max_hints=self._int("homophone_max_hints", 3, minimum=1),
                        extra_rules=self._list("homophone_extra_rules", []),
                    )
                    if note:
                        _append_extra_instruction(req, note)
                    elif self._bool("image_humor_note_enabled", True):
                        img_note = build_image_humor_note(event)
                        if img_note:
                            _append_extra_instruction(req, img_note)
                except Exception:
                    logger.warning(f"{LOG} 谐音消歧提示注入异常", exc_info=True)
            if _append_extra_instruction(req, block):
                return
            current = str(getattr(req, "system_prompt", "") or "")
            if block in current:
                return
            req.system_prompt = f"{current}\n\n{block}".strip()
        except Exception:
            logger.exception(f"{LOG} 发言预算注入失败")
