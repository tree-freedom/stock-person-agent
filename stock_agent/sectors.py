from __future__ import annotations

SECTOR_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("bank", ("银行", "bank")),
    ("insurance", ("保险", "insurance", "人寿", "财险")),
    ("broker", ("证券", "券商", "capital", "securities")),
    ("real_estate", ("房地产", "地产", "置业", "物业开发", "properties")),
]


def classify_sector(industry: str, name: str = "") -> str:
    text = f"{industry} {name}".lower()
    for template, keywords in SECTOR_KEYWORDS:
        if any(keyword in text for keyword in keywords):
            return template
    return "general"


SECTOR_FOCUS = {
    "general": "收入、利润、自由现金流、ROIC、应收、存货、商誉、债务与资本配置",
    "bank": "净息差、不良率、关注类贷款、拨备覆盖率、核心一级资本、存款结构、ROE与PB",
    "insurance": "新业务价值、价值率、内含价值、投资收益率、偿付能力；财险关注综合成本率",
    "broker": "经纪、投行、资管、自营收入，净资本、杠杆、ROE及周期调整盈利",
    "real_estate": "销售与回款、土地储备、存货减值、现金短债比、净负债率、债务到期和交付",
}
