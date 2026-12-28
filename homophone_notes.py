"""谐音/形近字候选小纸条：只在目标文本命中歧义词时给模型发一条内部消歧提示。

设计原则（2026-12-28 v2 防回声修订）：
1. 解决「字面太常见，模型根本不觉得有问题所以不去查库」的盲区（如 ㊗️=猪）。
2. 严禁「否定排除式写法」：不在提示里反复列举要排除的词语（例如提醒别道谢反而把词喂到模型嘴边）。
   每条提示只写正向场景与候选方向，坚决剔除「祝福/道谢/恭喜/科普」等诱导复述词。
3. 极短、去分析腔：不写长段「谐音联想方法/换音念一遍/拆解词义」讲义，避免模型把辨析过程外化成台词
   （实证 2026-12-28 18:43：旧版 430 字小纸条 + 长讲义诱导模型说出「恭喜什么恭喜」）。
4. 提示挂在 extra_user_content_parts 并 mark_as_temp()，不进历史、不破坏前缀缓存。
5. 低俗/脏话谐音遵循档位一尺度：听懂、会自然反应，但自己不把脏字或重口黄词说出口、不顺着续黄梗。
"""

from __future__ import annotations

import re
from typing import Any

# (触发词列表, 正向候选义与语境提示)
# 注意：所有提示语一律不得包含「祝福、道谢、恭喜、谐音、同音、拆解、科普、考据」等元语言/排除词。
HOMOPHONE_RULES: list[tuple[list[str], str]] = [
    (
        ["㊗️", "㊗"],
        "这里的「㊗️」多半是在拿“猪”叫人（举着㊗️牌子的图也是这个用法）。"
        "熟人之间是亲昵地喊小猪打趣，对着翻车现场或追着发时可能偏损人；直接看对方当下的语气接。",
    ),
    (
        ["神金"],
        "「神金」是在吐槽人脑回路离谱、行为抽象；朋友之间常是哭笑不得的笑骂，对方真生气时才偏嫌弃。",
    ),
    (
        ["格调"],
        "「格调」看话题：聊穿搭、装修、作品时说的是审美品味；跟人互怼（比如接“你没急吧”）时带黄梗暗语色彩。"
        "沾黄色梗的时候自己说话干净点，别带出脏字。",
    ),
    (
        ["看倒闭"],
        "聊公司店铺时「倒闭」就是关门破产；发图或看视频时喊“给我看倒闭了”，是在开女性身体方面的低俗玩笑。"
        "听懂给短反应，自己别带脏字。",
    ),
    (
        ["标志"],
        "「标志」先看说啥：「你真是个标志 / 死标志」这种指人带恶意的是脏话骂人；"
        "夸人“长得挺标志”是说漂亮端正；聊图案图标就是指符号标记。",
    ),
    (
        ["傻福", "沙比", "煞笔"],
        "「傻福 / 沙比 / 煞笔」常用来损人蠢，熟人之间也常是笑骂；"
        "若整句是「傻人有傻福 / 傻🐟有傻福」，则是俏皮俗语说笨蛋有福气。自己回嘴干净点。",
    ),
    (
        ["讲介使", "讲解师", "讲介石", "讲解石"],
        "「讲介使 / 讲解师」看上下文：提到校长、微操、民国或十月三十一号生日时指蒋介石；"
        "要是刚有人讲完一大段，或让人来当讲解，就是拿“讲解员”打趣。",
    ),
    (
        ["汪警卫", "忘鲸味", "汪鲸味"],
        "这是在玩「忘鲸味」：笑这条鱼没了鲸味、忘了自己是鱼（变人机/忘本），读音又藏着汪精卫的名字。"
        "顺着“忘本鱼”的自嘲或打趣接。",
    ),
    (
        ["常凯申"],
        "「常凯申」是拿蒋介石当人物梗的外号（常跟“校长”“微操”一起出现）。",
    ),
    (
        ["打🐎", "打🐴"],
        "「打🐎」就是给图片打马赛克遮挡（比如鬼图、敏感图）。",
    ),
    (
        ["🌿"],
        "单独甩个「🌿」多半是在感叹一声“草”——听到离谱话时的爆笑、吐槽或无语；聊花草园艺时才指草。",
    ),
    (
        ["💊"],
        "「💊」常代指药或“要”：「大的💊来了」是在喊“大的要来了”（起哄大瓜大场面）；“药丸”就是“要完”了。",
    ),
    (
        ["🈚️", "🈚"],
        "「🈚️」就是“无”的意思：「AI写的🈚️感」在说没人味或没意思；「🈶🈚」是在问“有没有”。",
    ),
]

# 极短内心提示尾注：不含任何语言学术语或分析动词，防止模型把“辨析过程”讲出来
HOMOPHONE_FOOTNOTE = "以上是给你的心里提示，看过放在心里就行，直接接眼前的话。"


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                t = item.get("text")
                if isinstance(t, str) and t.strip():
                    parts.append(t)
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return ""


def _strip_internal_tags(text: str) -> str:
    """剥离已经注入的内部标签块，避免扫到我们自己的提示词示例。"""
    t = text or ""
    for tag in (
        "reply_budget",
        "homophone_note",
        "persona_instructions",
        "system_reminder",
        "conversation_scene",
        "RAG-Faiss-Memory",
        "Agent-Recall-Policy",
        "suanle_silence_policy",
    ):
        t = re.sub(rf"<{tag}>.*?</{tag}>", " ", t, flags=re.S)
    t = re.sub(r"<!--INNER_HABITAT_BLOCK-->.*?(?=<!--|\Z)", " ", t, flags=re.S)
    return t


def collect_target_texts(event: Any, req: Any) -> tuple[list[str], list[str], list[str]]:
    """收集目标对话文本，返回 (当前消息/prompt, 本轮其他插件注入的extra, 最近历史user) 三组。"""

    def clean_list(raw: list[str]) -> list[str]:
        out: list[str] = []
        for t in raw:
            t = _strip_internal_tags((t or "").strip())
            if t and t not in out:
                out.append(t)
        return out

    direct_raw: list[str] = []
    if event is not None:
        direct_raw.append(str(getattr(event, "message_str", "") or ""))
    direct_raw.append(str(getattr(req, "prompt", "") or ""))

    extra_raw: list[str] = []
    parts = getattr(req, "extra_user_content_parts", None)
    if isinstance(parts, list):
        for p in parts:
            t = getattr(p, "text", None)
            if isinstance(t, str):
                extra_raw.append(t)
            elif isinstance(p, dict) and isinstance(p.get("text"), str):
                extra_raw.append(p["text"])

    hist_raw: list[str] = []
    ctxs = getattr(req, "contexts", None)
    if isinstance(ctxs, list):
        for msg in reversed(ctxs[-10:]):
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            t = _extract_text_from_content(msg.get("content"))
            if t:
                hist_raw.append(t)
                if len(hist_raw) >= 3:
                    break

    return clean_list(direct_raw), clean_list(extra_raw), clean_list(hist_raw)


def build_homophone_note(
    event: Any,
    req: Any,
    *,
    max_hints: int = 3,
    extra_rules: list[str] | None = None,
) -> str | None:
    """扫描目标文本，返回内部消歧小纸条；无命中返回 None。

    extra_rules 可传入自定义规则字符串，格式："触发词1|触发词2=>提示语"。
    """
    rules = list(HOMOPHONE_RULES)
    for line in extra_rules or []:
        line = str(line or "").strip()
        if "=>" not in line:
            continue
        lhs, rhs = line.split("=>", 1)
        kws = [k.strip() for k in re.split(r"[|,，]", lhs) if k.strip()]
        tip = rhs.strip()
        if kws and tip:
            rules.append((kws, tip))

    direct, extra, hist = collect_target_texts(event, req)
    if not (direct or extra or hist):
        return None

    matched_tips: list[str] = []
    seen_tips: set[str] = set()

    def match_in(text_blob: str) -> bool:
        hit_any = False
        for kws, tip in rules:
            if tip in seen_tips:
                continue
            for kw in kws:
                if kw.lower() in text_blob:
                    matched_tips.append(tip)
                    seen_tips.add(tip)
                    hit_any = True
                    break
            if len(matched_tips) >= max_hints:
                break
        return hit_any

    matched_any = match_in("\n".join(direct).lower())

    if not matched_any and extra:
        # 只扫其它插件注入的非标签正文（已剔除内部标签），看最近的场景尾部
        extra_blobs = [t[-700:] for t in extra]
        matched_any = match_in("\n".join(extra_blobs).lower())

    if not matched_any and hist:
        hist_blobs = [t[-300:] for t in hist[:2]]
        match_in("\n".join(hist_blobs).lower())

    if not matched_tips:
        return None

    body = "；".join(matched_tips[:max_hints])
    note = f"<homophone_note>\n{body}\n{HOMOPHONE_FOOTNOTE}\n</homophone_note>"
    return note


# 纯发图轮的正向提醒：不看图内容，只提醒看图重点，避免只照念模板花字或问别人怎么回应。
IMAGE_NOTE_RULE = (
    "这轮对方发来了图片梗图。把图里的所有文字信息一个不落地读全，再结合画面把它们放在一起，琢磨整体在表达什么意思、在逗什么乐，顺着眼前发图的人给出的语境去接。以上是给你的心里提示，看过放在心里就行，直接接眼前的话。"
)


def _event_has_image(event: Any) -> bool:
    """判断本轮触发消息本身是否包含图片，或引用的消息里含图片（纯本地看组件类型，零网络/OCR）。"""
    if event is None:
        return False
    msg_obj = getattr(event, "message_obj", None)
    chain = getattr(msg_obj, "message", None) if msg_obj is not None else None
    if chain is None:
        chain = getattr(event, "message", None)

    def comp_is_image(comp: Any) -> bool:
        tname = type(comp).__name__.lower()
        if "image" in tname:
            return True
        tval = getattr(comp, "type", None)
        tstr = str(tval).lower()
        if "image" in tstr:
            return True
        if "reply" in tname or "reply" in tstr:
            inner = getattr(comp, "chain", None) or getattr(comp, "message", None) or []
            if isinstance(inner, list):
                for sub in inner:
                    sub_t = type(sub).__name__.lower()
                    if "image" in sub_t or "image" in str(getattr(sub, "type", "")).lower():
                        return True
            # Reply 组件携带的 message_str 若带图片标记也算
            rs = str(getattr(comp, "message_str", "") or "")
            if "[图片]" in rs or "[image]" in rs.lower():
                return True
        return False

    if isinstance(chain, list):
        for comp in chain:
            if comp_is_image(comp):
                return True

    # Fallback: event.get_messages()
    getter = getattr(event, "get_messages", None)
    if callable(getter):
        try:
            ms = getter()
            if isinstance(ms, list):
                for comp in ms:
                    if comp_is_image(comp):
                        return True
        except Exception:
            pass
    return False


def build_image_humor_note(event: Any) -> str | None:
    """本轮触发消息是图片或引用了带图消息时，返回纯发图通用提醒（正向、不含排除词）。"""
    if not _event_has_image(event):
        return None
    return f"<homophone_note>\n{IMAGE_NOTE_RULE}\n</homophone_note>"

