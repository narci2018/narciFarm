"""养号平台适配包（App Profiles）与分阶段默认策略模板。

支持：
- douyin（抖音）：Android ADB / 伴侣 APK + iOS WDA
- tiktok（TikTok）：Android (musically / trill) + iOS WDA
- custom（自定义 App）：支持自定义包名 / Bundle ID / 控件坐标覆盖 / 绑定场景脚本
"""
from __future__ import annotations

import copy
from typing import Any, Optional

PROFILES: dict[str, dict[str, Any]] = {
    "douyin": {
        "id": "douyin",
        "name": "抖音 (Douyin)",
        "description": "面向抖音短视频的拟人化浏览、垂直搜索、点赞/收藏/关注/主页停留及评论养号",
        "android_package": "com.ss.android.ugc.aweme",
        "android_alt_packages": [
            "com.ss.android.ugc.aweme.lite",
            "com.ss.android.ugc.live",
            "com.ss.android.yumme.video",
        ],
        "ios_bundle_id": "com.ss.iphone.ugc.Aweme",
        "feed_area": {
            "x1_min": 0.42, "x1_max": 0.64,
            "y1_min": 0.72, "y1_max": 0.85,
            "y2_min": 0.18, "y2_max": 0.30,
        },
        "actions": {
            "search_entry": {
                "selectors": [
                    {"kind": "desc", "value": "搜索", "contains": True},
                    {"kind": "text", "value": "搜索", "contains": False},
                ],
                "android_pct": [0.92, 0.065],
                "ios_pct": [0.91, 0.072],
            },
            "search_input": {
                "selectors": [
                    {"kind": "class", "value": "android.widget.EditText", "contains": True},
                    {"kind": "desc", "value": "搜索", "contains": True},
                ],
                "android_pct": [0.46, 0.065],
                "ios_pct": [0.44, 0.072],
            },
            "search_submit": {
                "selectors": [
                    {"kind": "text", "value": "搜索", "contains": False},
                    {"kind": "desc", "value": "搜索", "contains": False},
                ],
                "android_pct": [0.91, 0.065],
                "ios_pct": [0.90, 0.072],
            },
            "search_result": {
                "selectors": [],
                "android_pct": [0.28, 0.35],
                "ios_pct": [0.28, 0.36],
            },
            "like": {
                "selectors": [
                    {"kind": "desc", "value": "喜欢", "contains": True},
                    {"kind": "desc", "value": "点赞", "contains": True},
                ],
                "android_pct": [0.92, 0.54],
                "ios_pct": [0.92, 0.53],
            },
            "favorite": {
                "selectors": [
                    {"kind": "desc", "value": "收藏", "contains": True},
                ],
                "android_pct": [0.92, 0.72],
                "ios_pct": [0.92, 0.71],
            },
            "follow": {
                "selectors": [
                    {"kind": "desc", "value": "关注", "contains": True},
                ],
                "android_pct": [0.92, 0.45],
                "ios_pct": [0.92, 0.44],
            },
            "author_profile": {
                "selectors": [
                    {"kind": "desc", "value": "作者头像", "contains": True},
                ],
                "android_pct": [0.92, 0.41],
                "ios_pct": [0.92, 0.40],
            },
            "comment_open": {
                "selectors": [
                    {"kind": "desc", "value": "评论", "contains": True},
                ],
                "android_pct": [0.92, 0.63],
                "ios_pct": [0.92, 0.62],
            },
            "comment_input": {
                "selectors": [
                    {"kind": "text", "value": "善语结善缘", "contains": True},
                    {"kind": "text", "value": "有爱评论", "contains": True},
                    {"kind": "class", "value": "android.widget.EditText", "contains": True},
                ],
                "android_pct": [0.42, 0.94],
                "ios_pct": [0.42, 0.92],
            },
            "comment_send": {
                "selectors": [
                    {"kind": "text", "value": "发送", "contains": False},
                    {"kind": "desc", "value": "发送", "contains": True},
                ],
                "android_pct": [0.91, 0.94],
                "ios_pct": [0.91, 0.90],
            },
            "comment_close": {
                "selectors": [
                    {"kind": "desc", "value": "关闭", "contains": True},
                ],
                "android_pct": [0.50, 0.14],
                "ios_pct": [0.92, 0.30],
            },
            "back_feed": {
                "selectors": [
                    {"kind": "desc", "value": "返回", "contains": True},
                ],
                "android_pct": [0.07, 0.07],
                "ios_pct": [0.07, 0.07],
            },
        },
        "dismiss_popups": [
            "我知道了", "以后再说", "暂不升级", "暂不更新", "关闭青少年模式",
            "跳过", "取消", "仅在使用中允许", "允许", "不感兴趣", "稍后再说",
        ],
        "risk_keywords": [
            "安全验证", "滑动验证", "请完成安全验证", "拖动滑块", "操作过于频繁",
            "账号存在异常", "账号已被封禁", "暂时无法使用", "验证手机号", "环境异常",
            "请稍后再试",
        ],
    },
    "tiktok": {
        "id": "tiktok",
        "name": "TikTok",
        "description": "面向海外 TikTok 短视频的英文/多语言拟人浏览、搜索、点赞、收藏、关注与评论养号",
        "android_package": "com.zhiliaoapp.musically",
        "android_alt_packages": ["com.ss.android.ugc.trill"],
        "ios_bundle_id": "com.zhiliaoapp.musically",
        "feed_area": {
            "x1_min": 0.42, "x1_max": 0.64,
            "y1_min": 0.72, "y1_max": 0.85,
            "y2_min": 0.18, "y2_max": 0.30,
        },
        "actions": {
            "search_entry": {
                "selectors": [
                    {"kind": "desc", "value": "Search", "contains": True},
                    {"kind": "desc", "value": "搜索", "contains": True},
                ],
                "android_pct": [0.92, 0.065],
                "ios_pct": [0.91, 0.072],
            },
            "search_input": {
                "selectors": [
                    {"kind": "class", "value": "android.widget.EditText", "contains": True},
                    {"kind": "text", "value": "Search", "contains": True},
                ],
                "android_pct": [0.46, 0.065],
                "ios_pct": [0.44, 0.072],
            },
            "search_submit": {
                "selectors": [
                    {"kind": "text", "value": "Search", "contains": False},
                    {"kind": "text", "value": "搜索", "contains": False},
                ],
                "android_pct": [0.91, 0.065],
                "ios_pct": [0.90, 0.072],
            },
            "search_result": {
                "selectors": [],
                "android_pct": [0.28, 0.35],
                "ios_pct": [0.28, 0.36],
            },
            "like": {
                "selectors": [
                    {"kind": "desc", "value": "Like video", "contains": True},
                    {"kind": "desc", "value": "Like", "contains": True},
                    {"kind": "desc", "value": "点赞", "contains": True},
                ],
                "android_pct": [0.92, 0.54],
                "ios_pct": [0.92, 0.53],
            },
            "favorite": {
                "selectors": [
                    {"kind": "desc", "value": "Add to Favorites", "contains": True},
                    {"kind": "desc", "value": "Bookmark", "contains": True},
                    {"kind": "desc", "value": "收藏", "contains": True},
                ],
                "android_pct": [0.92, 0.72],
                "ios_pct": [0.92, 0.71],
            },
            "follow": {
                "selectors": [
                    {"kind": "desc", "value": "Follow", "contains": True},
                    {"kind": "desc", "value": "关注", "contains": True},
                ],
                "android_pct": [0.92, 0.45],
                "ios_pct": [0.92, 0.44],
            },
            "author_profile": {
                "selectors": [
                    {"kind": "desc", "value": "Profile", "contains": True},
                    {"kind": "desc", "value": "头像", "contains": True},
                ],
                "android_pct": [0.92, 0.41],
                "ios_pct": [0.92, 0.40],
            },
            "comment_open": {
                "selectors": [
                    {"kind": "desc", "value": "Read or add comments", "contains": True},
                    {"kind": "desc", "value": "Comment", "contains": True},
                    {"kind": "desc", "value": "评论", "contains": True},
                ],
                "android_pct": [0.92, 0.63],
                "ios_pct": [0.92, 0.62],
            },
            "comment_input": {
                "selectors": [
                    {"kind": "text", "value": "Add comment", "contains": True},
                    {"kind": "text", "value": "Say something", "contains": True},
                    {"kind": "class", "value": "android.widget.EditText", "contains": True},
                ],
                "android_pct": [0.42, 0.94],
                "ios_pct": [0.42, 0.92],
            },
            "comment_send": {
                "selectors": [
                    {"kind": "desc", "value": "Post comment", "contains": True},
                    {"kind": "desc", "value": "Send", "contains": True},
                    {"kind": "text", "value": "Send", "contains": False},
                ],
                "android_pct": [0.91, 0.94],
                "ios_pct": [0.91, 0.90],
            },
            "comment_close": {
                "selectors": [
                    {"kind": "desc", "value": "Close", "contains": True},
                ],
                "android_pct": [0.50, 0.14],
                "ios_pct": [0.92, 0.30],
            },
            "back_feed": {
                "selectors": [
                    {"kind": "desc", "value": "Back", "contains": True},
                ],
                "android_pct": [0.07, 0.07],
                "ios_pct": [0.07, 0.07],
            },
        },
        "dismiss_popups": [
            "Not now", "Skip", "Maybe later", "Got it", "Allow", "While using the app",
            "Dismiss", "Cancel", "Close", "Accept", "我知道了", "以后再说", "跳过",
        ],
        "risk_keywords": [
            "Verify to continue", "Drag the slider", "Complete the puzzle",
            "Suspicious activity", "Too many attempts", "Account banned",
            "Account suspended", "Verification required", "Maximum number of attempts",
            "安全验证", "操作过于频繁",
        ],
    },
    "custom": {
        "id": "custom",
        "name": "自定义应用 (Custom)",
        "description": "自定义 Android 包名 / iOS Bundle ID，支持按钮坐标覆盖或直接绑定场景编排脚本",
        "android_package": "",
        "android_alt_packages": [],
        "ios_bundle_id": "",
        "custom_scenario_id": 0,
        "feed_area": {
            "x1_min": 0.40, "x1_max": 0.65,
            "y1_min": 0.72, "y1_max": 0.85,
            "y2_min": 0.18, "y2_max": 0.32,
        },
        "actions": {
            "search_entry": {"selectors": [], "android_pct": [0.91, 0.07], "ios_pct": [0.91, 0.07]},
            "search_input": {
                "selectors": [{"kind": "class", "value": "android.widget.EditText", "contains": True}],
                "android_pct": [0.46, 0.07],
                "ios_pct": [0.46, 0.07],
            },
            "search_submit": {"selectors": [], "android_pct": [0.90, 0.07], "ios_pct": [0.90, 0.07]},
            "search_result": {"selectors": [], "android_pct": [0.30, 0.35], "ios_pct": [0.30, 0.35]},
            "like": {"selectors": [], "android_pct": [0.92, 0.54], "ios_pct": [0.92, 0.53]},
            "favorite": {"selectors": [], "android_pct": [0.92, 0.72], "ios_pct": [0.92, 0.71]},
            "follow": {"selectors": [], "android_pct": [0.92, 0.45], "ios_pct": [0.92, 0.44]},
            "author_profile": {"selectors": [], "android_pct": [0.92, 0.40], "ios_pct": [0.92, 0.40]},
            "comment_open": {"selectors": [], "android_pct": [0.92, 0.63], "ios_pct": [0.92, 0.62]},
            "comment_input": {
                "selectors": [{"kind": "class", "value": "android.widget.EditText", "contains": True}],
                "android_pct": [0.42, 0.93],
                "ios_pct": [0.42, 0.92],
            },
            "comment_send": {"selectors": [], "android_pct": [0.91, 0.93], "ios_pct": [0.91, 0.90]},
            "comment_close": {"selectors": [], "android_pct": [0.50, 0.15], "ios_pct": [0.92, 0.30]},
            "back_feed": {"selectors": [], "android_pct": [0.07, 0.07], "ios_pct": [0.07, 0.07]},
        },
        "dismiss_popups": ["我知道了", "以后再说", "跳过", "Skip", "Not now", "Cancel", "允许"],
        "risk_keywords": [
            "安全验证", "拖动滑块", "操作过于频繁", "Verify to continue",
            "Suspicious activity", "Too many attempts",
        ],
    },
}


def default_stages() -> list[dict[str, Any]]:
    """返回三阶段成长曲线默认配置。"""
    return [
        {
            "key": "cold_start",
            "name": "冷启动",
            "day_start": 1,
            "day_end": 3,
            "daily_watch_min": 20,
            "session_min": 10,
            "max_views": 35,
            "max_searches": 2,
            "like_rate": 0.12,
            "max_likes": 5,
            "favorite_rate": 0.04,
            "max_favorites": 2,
            "follow_rate": 0.0,
            "max_follows": 0,
            "profile_visit_rate": 0.08,
            "max_profile_visits": 3,
            "comment_read_rate": 0.15,
            "max_comment_reads": 5,
            "comment_enabled": False,
            "comment_rate": 0.0,
            "max_comments": 0,
        },
        {
            "key": "growing",
            "name": "成长期",
            "day_start": 4,
            "day_end": 7,
            "daily_watch_min": 35,
            "session_min": 15,
            "max_views": 65,
            "max_searches": 4,
            "like_rate": 0.20,
            "max_likes": 15,
            "favorite_rate": 0.08,
            "max_favorites": 6,
            "follow_rate": 0.05,
            "max_follows": 3,
            "profile_visit_rate": 0.12,
            "max_profile_visits": 8,
            "comment_read_rate": 0.25,
            "max_comment_reads": 12,
            "comment_enabled": True,
            "comment_rate": 0.05,
            "max_comments": 2,
        },
        {
            "key": "steady",
            "name": "稳态活跃",
            "day_start": 8,
            "day_end": 999,
            "daily_watch_min": 50,
            "session_min": 20,
            "max_views": 100,
            "max_searches": 5,
            "like_rate": 0.25,
            "max_likes": 25,
            "favorite_rate": 0.10,
            "max_favorites": 10,
            "follow_rate": 0.06,
            "max_follows": 5,
            "profile_visit_rate": 0.15,
            "max_profile_visits": 12,
            "comment_read_rate": 0.30,
            "max_comment_reads": 18,
            "comment_enabled": True,
            "comment_rate": 0.08,
            "max_comments": 5,
        },
    ]


def default_active_windows() -> list[dict[str, str]]:
    return [
        {"start": "09:00", "end": "12:00"},
        {"start": "14:00", "end": "18:00"},
        {"start": "19:30", "end": "22:30"},
    ]


def default_keywords(platform: str) -> list[str]:
    if platform == "tiktok":
        return ["daily vlog", "home cooking", "street food", "travel tips", "tech gadgets"]
    if platform == "custom":
        return ["日常分享", "好物推荐"]
    return ["日常vlog", "美食探店", "好物分享", "旅行打卡", "家居收纳"]


def default_comments(platform: str) -> list[str]:
    if platform == "tiktok":
        return [
            "{Nice|Great|Love} {clip|video|share}!",
            "This is {really|super} {helpful|cool}, thanks for sharing.",
            "Looks {amazing|awesome}!",
            "{Saved|Bookmarked} this for later.",
        ]
    return [
        "{这个|这段}拍得真{不错|自然|用心}",
        "学到了，{感谢分享|非常实用}",
        "看起来{太棒了|很舒服|很有氛围}",
        "关于{kw}的内容很{真实|细致}，支持一下",
    ]


def default_llm_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "provider": "openai",
        "base_url": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
        "system_prompt": (
            "你是一个真实、友好的短视频普通观众。请根据给定主题关键词写一条简短、自然、口语化的评论"
            "（8到22个字，不要带引号、标签、序号或营销广告词）。"
        ),
        "temperature": 0.85,
        "timeout_sec": 12,
    }


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        elif v is not None:
            out[k] = copy.deepcopy(v)
    return out


def list_profiles() -> list[dict[str, Any]]:
    return [copy.deepcopy(PROFILES[k]) for k in ("douyin", "tiktok", "custom")]


def get_profile(platform: str, override: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    key = (platform or "douyin").strip().lower()
    base = PROFILES.get(key, PROFILES["custom"])
    if not override:
        return copy.deepcopy(base)
    return _deep_merge(base, override)


def _build_preset_templates() -> list[dict[str, Any]]:
    base_stages = default_stages()
    ecom_stages = copy.deepcopy(base_stages)
    # 带货/测评打标：强化垂直搜索、深看、收藏与主页停留
    ecom_stages[0].update({"daily_watch_min": 25, "max_views": 40, "max_searches": 4, "favorite_rate": 0.08, "max_favorites": 4, "profile_visit_rate": 0.12, "max_profile_visits": 5})
    ecom_stages[1].update({"daily_watch_min": 45, "session_min": 20, "max_views": 75, "max_searches": 6, "favorite_rate": 0.14, "max_favorites": 10, "profile_visit_rate": 0.18, "max_profile_visits": 12, "deep_min": 25.0, "deep_max": 55.0})
    ecom_stages[2].update({"daily_watch_min": 60, "session_min": 25, "max_views": 110, "max_searches": 6, "favorite_rate": 0.16, "max_favorites": 15, "profile_visit_rate": 0.20, "max_profile_visits": 15, "deep_min": 25.0, "deep_max": 55.0})

    keepalive_stages = copy.deepcopy(base_stages)
    for st in keepalive_stages:
        st.update({
            "daily_watch_min": 40, "session_min": 20, "max_views": 80, "max_searches": 3,
            "like_rate": 0.22, "max_likes": 20, "favorite_rate": 0.10, "max_favorites": 8,
            "follow_rate": 0.05, "max_follows": 4, "profile_visit_rate": 0.14, "max_profile_visits": 10,
            "comment_read_rate": 0.28, "max_comment_reads": 15,
            "comment_enabled": True, "comment_rate": 0.08, "max_comments": 4,
        })

    tiktok_niche_stages = copy.deepcopy(base_stages)
    tiktok_niche_stages[0].update({"max_searches": 3, "favorite_rate": 0.06, "max_favorites": 3})
    tiktok_niche_stages[1].update({"daily_watch_min": 40, "max_views": 70, "max_searches": 5, "favorite_rate": 0.12, "max_favorites": 8, "follow_rate": 0.07, "max_follows": 4, "comment_enabled": True, "comment_rate": 0.06, "max_comments": 3})
    tiktok_niche_stages[2].update({"daily_watch_min": 55, "max_views": 105, "max_searches": 6, "favorite_rate": 0.14, "max_favorites": 12, "follow_rate": 0.08, "max_follows": 6, "comment_enabled": True, "comment_rate": 0.10, "max_comments": 6})

    xhs_stages = copy.deepcopy(base_stages)
    xhs_stages[0].update({"daily_watch_min": 18, "session_min": 10, "max_views": 30, "max_searches": 2, "favorite_rate": 0.08, "max_favorites": 4})
    xhs_stages[1].update({"daily_watch_min": 30, "session_min": 15, "max_views": 55, "max_searches": 4, "favorite_rate": 0.14, "max_favorites": 10, "comment_enabled": True, "comment_rate": 0.05, "max_comments": 2})
    xhs_stages[2].update({"daily_watch_min": 45, "session_min": 20, "max_views": 85, "max_searches": 5, "favorite_rate": 0.16, "max_favorites": 14, "comment_enabled": True, "comment_rate": 0.08, "max_comments": 4})

    return [
        {
            "id": "douyin_newbie_cold",
            "name": "抖音 · 新号 7 天安全冷启动",
            "platform": "douyin",
            "description": "适合刚注册或新登录的抖音号：前 3 天仅模拟真人刷视频与极少量点赞（0 关注 0 评论），第 4 天起逐步解锁互动，降低新号风控风险。",
            "active_windows": default_active_windows(),
            "stagger_min_sec": 20,
            "stagger_max_sec": 150,
            "keywords": ["日常vlog", "美食探店", "周末去哪儿", "生活小技巧", "萌宠日常"],
            "comments": default_comments("douyin"),
            "stages": copy.deepcopy(base_stages),
            "llm_config": default_llm_config(),
            "profile_override": {},
            "battery_min": 15,
            "temp_max": 43.0,
        },
        {
            "id": "douyin_vertical_ecommerce",
            "name": "抖音 · 垂直带货/测评精准打标",
            "platform": "douyin",
            "description": "面向好物分享/家居/数码带货账号：提高垂直关键词搜索频率、延长深看完播与作者主页停留，快速强化推荐流标签权重。",
            "active_windows": [
                {"start": "09:30", "end": "12:00"},
                {"start": "14:00", "end": "17:30"},
                {"start": "20:00", "end": "23:00"},
            ],
            "stagger_min_sec": 25,
            "stagger_max_sec": 180,
            "keywords": ["家居好物", "开箱测评", "厨房收纳神器", "高性价比好物", "平价替代"],
            "comments": [
                "这个{设计|细节}还挺{实用|贴心}的",
                "刚好在找{kw}相关的分享，{收藏|马住}了",
                "看起来{质感|做工}不错，{感谢测评|很有参考价值}",
            ],
            "stages": ecom_stages,
            "llm_config": default_llm_config(),
            "profile_override": {},
            "battery_min": 15,
            "temp_max": 43.0,
        },
        {
            "id": "douyin_daily_keepalive",
            "name": "抖音 · 成熟老号日常活跃保活",
            "platform": "douyin",
            "description": "适合已过冷启动期的矩阵老号：全时段分散保活，均衡执行浏览、点赞、收藏、关注、主页回访及评论区互动（可接 LLM 评论）。",
            "active_windows": default_active_windows(),
            "stagger_min_sec": 15,
            "stagger_max_sec": 120,
            "keywords": ["热门精选", "行业干货", "真实生活", "今日美食", "城市风光"],
            "comments": default_comments("douyin"),
            "stages": keepalive_stages,
            "llm_config": default_llm_config(),
            "profile_override": {},
            "battery_min": 15,
            "temp_max": 43.0,
        },
        {
            "id": "tiktok_us_cold",
            "name": "TikTok · 欧美新号安全冷启动 (EN)",
            "platform": "tiktok",
            "description": "Conservative 7-day cold start for new TikTok accounts (Android & iOS): English lifestyle search, human swipe cadence, minimal early engagement.",
            "active_windows": [
                {"start": "08:30", "end": "11:30"},
                {"start": "13:30", "end": "17:30"},
                {"start": "19:30", "end": "23:00"},
            ],
            "stagger_min_sec": 30,
            "stagger_max_sec": 180,
            "keywords": ["daily vlog", "home cooking", "cozy room", "morning routine", "travel tips"],
            "comments": default_comments("tiktok"),
            "stages": copy.deepcopy(base_stages),
            "llm_config": default_llm_config(),
            "profile_override": {},
            "battery_min": 15,
            "temp_max": 43.0,
        },
        {
            "id": "tiktok_niche_growth",
            "name": "TikTok · 垂直垂类深度养号 (EN)",
            "platform": "tiktok",
            "description": "Interest-targeted TikTok warmup with deeper niche search, bookmarking, creator profile visits, and English template/LLM comment support.",
            "active_windows": [
                {"start": "09:00", "end": "12:30"},
                {"start": "15:00", "end": "18:30"},
                {"start": "20:00", "end": "23:30"},
            ],
            "stagger_min_sec": 20,
            "stagger_max_sec": 150,
            "keywords": ["amazon finds", "desk setup", "tech review", "kitchen gadgets", "unboxing"],
            "comments": [
                "{Love|Really like} this {setup|pick}, looks {super clean|so practical}!",
                "Where did you get this {kw}? {Looks awesome|Need one}.",
                "{Saved|Bookmarked} this for my next upgrade, thanks!",
            ],
            "stages": tiktok_niche_stages,
            "llm_config": default_llm_config(),
            "profile_override": {},
            "battery_min": 15,
            "temp_max": 43.0,
        },
        {
            "id": "custom_xhs_template",
            "name": "自定义模板 · 小红书双端养号示例",
            "platform": "custom",
            "description": "预填小红书 Android 包名与 iOS Bundle ID，支持直接套用或改成任意第三方 App 包名 / 绑定场景编排脚本。",
            "active_windows": default_active_windows(),
            "stagger_min_sec": 25,
            "stagger_max_sec": 150,
            "keywords": ["穿搭日常", "平价护肤", "家居灵感", "周末咖啡店"],
            "comments": [
                "{好好看|太有氛围了}，{码住|收藏}慢慢看",
                "这组{配色|分享}很{温柔|实用}，感谢分享",
            ],
            "stages": xhs_stages,
            "llm_config": default_llm_config(),
            "profile_override": {
                "android_package": "com.xingin.xhs",
                "ios_bundle_id": "com.xingin.discover",
            },
            "battery_min": 15,
            "temp_max": 43.0,
        },
        {
            "id": "custom_douyin_huoshan",
            "name": "抖音火山版 · 自动养号模板",
            "platform": "custom",
            "description": "面向抖音火山版 (com.ss.android.ugc.live) 的三阶段拟人养号，复用抖音互动控件选择器与风控熔断规则。",
            "active_windows": default_active_windows(),
            "stagger_min_sec": 20,
            "stagger_max_sec": 150,
            "keywords": ["日常记录", "美食做法", "民间手艺", "生活妙招", "风景打卡"],
            "comments": default_comments("douyin"),
            "stages": copy.deepcopy(base_stages),
            "llm_config": default_llm_config(),
            "profile_override": {
                "android_package": "com.ss.android.ugc.live",
                "ios_bundle_id": "com.ss.iphone.ugc.Live",
                "actions": copy.deepcopy(PROFILES["douyin"]["actions"]),
                "dismiss_popups": list(PROFILES["douyin"]["dismiss_popups"]),
                "risk_keywords": list(PROFILES["douyin"]["risk_keywords"]),
            },
            "battery_min": 15,
            "temp_max": 43.0,
        },
        {
            "id": "custom_douyin_jingxuan",
            "name": "抖音精选 · 自动养号模板",
            "platform": "custom",
            "description": "面向抖音精选 (com.ss.android.yumme.video) 中长深度内容养号，适当延长深度观看停留并强化收藏与主页停留。",
            "active_windows": default_active_windows(),
            "stagger_min_sec": 20,
            "stagger_max_sec": 150,
            "keywords": ["深度科普", "纪录片解说", "数码评测", "读书分享", "效率工具"],
            "comments": [
                "{讲得|梳理得}很{透彻|清晰}，收藏慢慢看",
                "这种{干货|硬核}分享太有收获了，感谢{up主|作者}",
                "{这个|这段}关于{kw}的观点很受启发",
            ],
            "stages": ecom_stages,
            "llm_config": default_llm_config(),
            "profile_override": {
                "android_package": "com.ss.android.yumme.video",
                "ios_bundle_id": "com.ss.iphone.ugc.AwemeJingxuan",
                "actions": copy.deepcopy(PROFILES["douyin"]["actions"]),
                "dismiss_popups": list(PROFILES["douyin"]["dismiss_popups"]),
                "risk_keywords": list(PROFILES["douyin"]["risk_keywords"]),
            },
            "battery_min": 15,
            "temp_max": 43.0,
        },
        {
            "id": "custom_kuaishou",
            "name": "快手 · 自动养号模板",
            "platform": "custom",
            "description": "面向快手 (com.smile.gifmaker / iOS com.jiangjia.gif) 的专属控件选择器与拟人化刷流、点赞、收藏、关注及评论养号模板。",
            "active_windows": default_active_windows(),
            "stagger_min_sec": 20,
            "stagger_max_sec": 150,
            "keywords": ["日常vlog", "美食教程", "乡村生活", "好物推荐", "搞笑日常"],
            "comments": default_comments("douyin"),
            "stages": copy.deepcopy(base_stages),
            "llm_config": default_llm_config(),
            "profile_override": {
                "android_package": "com.smile.gifmaker",
                "ios_bundle_id": "com.jiangjia.gif",
                "actions": {
                    "search_entry": {
                        "selectors": [
                            {"kind": "desc", "value": "搜索", "contains": True},
                            {"kind": "text", "value": "搜索", "contains": False},
                        ],
                        "android_pct": [0.92, 0.065],
                        "ios_pct": [0.91, 0.072],
                    },
                    "search_input": {
                        "selectors": [
                            {"kind": "class", "value": "android.widget.EditText", "contains": True},
                            {"kind": "desc", "value": "搜索", "contains": True},
                        ],
                        "android_pct": [0.46, 0.065],
                        "ios_pct": [0.44, 0.072],
                    },
                    "search_submit": {
                        "selectors": [
                            {"kind": "text", "value": "搜索", "contains": False},
                            {"kind": "desc", "value": "搜索", "contains": False},
                        ],
                        "android_pct": [0.91, 0.065],
                        "ios_pct": [0.90, 0.072],
                    },
                    "search_result": {"selectors": [], "android_pct": [0.28, 0.35], "ios_pct": [0.28, 0.36]},
                    "like": {
                        "selectors": [
                            {"kind": "desc", "value": "点赞", "contains": True},
                            {"kind": "desc", "value": "喜欢", "contains": True},
                        ],
                        "android_pct": [0.92, 0.56],
                        "ios_pct": [0.92, 0.55],
                    },
                    "favorite": {
                        "selectors": [
                            {"kind": "desc", "value": "收藏", "contains": True},
                        ],
                        "android_pct": [0.92, 0.72],
                        "ios_pct": [0.92, 0.71],
                    },
                    "follow": {
                        "selectors": [
                            {"kind": "desc", "value": "关注", "contains": True},
                            {"kind": "text", "value": "关注", "contains": False},
                        ],
                        "android_pct": [0.92, 0.46],
                        "ios_pct": [0.92, 0.45],
                    },
                    "author_profile": {
                        "selectors": [
                            {"kind": "desc", "value": "头像", "contains": True},
                        ],
                        "android_pct": [0.92, 0.41],
                        "ios_pct": [0.92, 0.40],
                    },
                    "comment_open": {
                        "selectors": [
                            {"kind": "desc", "value": "评论", "contains": True},
                        ],
                        "android_pct": [0.92, 0.64],
                        "ios_pct": [0.92, 0.63],
                    },
                    "comment_input": {
                        "selectors": [
                            {"kind": "text", "value": "说点什么", "contains": True},
                            {"kind": "text", "value": "发条评论", "contains": True},
                            {"kind": "class", "value": "android.widget.EditText", "contains": True},
                        ],
                        "android_pct": [0.42, 0.94],
                        "ios_pct": [0.42, 0.92],
                    },
                    "comment_send": {
                        "selectors": [
                            {"kind": "text", "value": "发送", "contains": False},
                            {"kind": "desc", "value": "发送", "contains": True},
                        ],
                        "android_pct": [0.91, 0.94],
                        "ios_pct": [0.91, 0.90],
                    },
                    "comment_close": {
                        "selectors": [{"kind": "desc", "value": "关闭", "contains": True}],
                        "android_pct": [0.50, 0.14],
                        "ios_pct": [0.92, 0.30],
                    },
                    "back_feed": {
                        "selectors": [{"kind": "desc", "value": "返回", "contains": True}],
                        "android_pct": [0.07, 0.07],
                        "ios_pct": [0.07, 0.07],
                    },
                },
                "dismiss_popups": [
                    "我知道了", "以后再说", "暂不升级", "暂不更新", "关闭青少年模式",
                    "跳过", "取消", "仅在使用中允许", "允许", "稍后再说",
                ],
                "risk_keywords": list(PROFILES["douyin"]["risk_keywords"]),
            },
            "battery_min": 15,
            "temp_max": 43.0,
        },
    ]


PRESET_TEMPLATES: list[dict[str, Any]] = _build_preset_templates()


def list_preset_templates() -> list[dict[str, Any]]:
    """返回全部预置常用养号方案模板（深拷贝，可安全用于套用与修改）。"""
    return copy.deepcopy(PRESET_TEMPLATES)


def get_preset_template(preset_id: str) -> Optional[dict[str, Any]]:
    pid = str(preset_id or "").strip()
    for p in PRESET_TEMPLATES:
        if p["id"] == pid:
            return copy.deepcopy(p)
    return None
