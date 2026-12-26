"""文档类型判定。

为什么单独一个模块：披露源（采集时判类型）和研究取材（用材料时判类型）要用同一套规则，
而披露源被研究取材引着走，反过来再引就成了环。

判定错的后果不是"少一个标签"，而是真材料挤不进上下文：
年报名额只留一份，被半年报摘要或港交所的派发通知函占掉，
模型这一轮就看不到年报——线上茅台、伊利、招行的深研都是这么丢的。
"""

from __future__ import annotations

import html
import re

# 港交所标题里混着 HTML 标签和实体（&#x2f; 之类），不还原就没法做子串匹配。
_TAG_RE = re.compile(r"<[^>]+>")

# 先认"半年度/中期"，再认"年度"。
# 原来的顺序是先看"年度报告"，可"2026年半年度报告"里就含"年度报告"，
# 于是 A 股所有半年报都被判成 annual_report，真年报反而挤不进年报名额。
INTERIM_WORDS = (
    "半年度报告",
    "中期报告",
    "中期业绩",
    "interim report",
    "half-year report",
    "half year report",
)
ANNUAL_WORDS = ("年度报告", "年报", "annual report")
QUARTER_WORDS = ("季度报告", "季报", "quarterly report")
REPORT_WORDS = ("报告", "report")

# 看着像报告、其实不是正本的附件：摘要、说明、董事会决议……
# 它们跟正本一起发，标题里也带"年度报告"，不排掉就会把正本的名额顶掉。
ACCESSORY_WORDS = (
    "摘要",
    "说明",
    "补充公告",
    "补充报告",
    "公告",
    "决议",
    "履职情况",
    "问询",
    "章程",
    "独立董事",
    "审计委员会",
    "内部控制",
    "核查意见",
    "法律意见",
    "鉴证",
    "保荐",
    "督导",
    "audit committee",
)

# 同一份报告的多个版本。取材时优先主本：英文版年报表述换了一套术语，
# 让模型读英文版再写中文研报，多一层翻译损耗。
VERSION_VARIANTS = ("英文版", "英文本", "修订版", "修订本", "更正版", "更正后")

# 跟着正本一起发的附件，不是独立的重大事项。
# 它们的正本已经在上下文里了，再占一个材料名额就是浪费。
ACCESSORY_MATERIAL_EXCLUDED = (
    "摘要",
    "说明",
    "决议",
    "履职情况",
    "审计委员会",
    "章程",
    "独立董事",
    "问询",
    "督导",
    "audit committee",
)

# 港交所的派发函：把年报寄给股东的通知函、回执、代表委任表格。
# 它们不是公司披露的内容本身，只是送达凭证；标题里却带着 "Annual Report"，
# 按关键词判会被当成年报正文，还会在"重大公告"里白占一个材料名额。
DISTRIBUTION_FORMS = (
    "notification letter",
    "reply form",
    "notice of publication",
    "proxy form",
    "form of proxy",
    "request form",
    "listing form",
    "declaration form",
)


def normalize_title(title: str) -> str:
    """标题归一化：还原 HTML 实体、去标签、下划线转空格、折叠空白、转小写。"""
    text = html.unescape(title or "")
    text = _TAG_RE.sub(" ", text)
    text = text.replace("_", " ")
    return " ".join(text.split()).lower()


def is_distribution_form(title: str) -> bool:
    """是不是港交所的派发函/回执这类送达凭证。"""
    normalized = normalize_title(title)
    return any(word in normalized for word in DISTRIBUTION_FORMS)


def classify_title(title: str) -> str:
    """按标题判定文档类型。

    返回 annual_report / interim_report / quarterly_report / announcement；
    标题为空时返回 unknown（这时该退回入库时记的类型）。
    """
    normalized = normalize_title(title)
    if not normalized:
        return "unknown"
    if is_distribution_form(normalized):
        return "announcement"
    if not any(word in normalized for word in REPORT_WORDS):
        return "announcement"
    if any(word in normalized for word in ACCESSORY_WORDS):
        return "announcement"
    if any(word in normalized for word in INTERIM_WORDS):
        return "interim_report"
    if any(word in normalized for word in ANNUAL_WORDS):
        return "annual_report"
    if any(word in normalized for word in QUARTER_WORDS):
        return "quarterly_report"
    # 只说"报告"、说不清是哪一类（审计报告、内控报告等）：按公告算
    return "announcement"


def is_version_variant(title: str) -> bool:
    """是不是同一份报告的衍生版本（英文版、修订版等）。"""
    normalized = normalize_title(title)
    return any(word in normalized for word in VERSION_VARIANTS)


def classify_document(title: str, category: str = "") -> str:
    """判定文档类型。

    category 是港交所给的文档大类，形如
    "Financial Statements/ESG Information - [Annual Report]"。
    它比标题可靠：派发通知函的标题里也写着 "Annual Report"，
    只看标题会把它当成年报正文。
    """
    normalized_category = html.unescape(category or "").lower()
    if "[annual report]" in normalized_category:
        return "annual_report"
    if "[interim/half-year report]" in normalized_category:
        return "interim_report"
    return classify_title(title)
