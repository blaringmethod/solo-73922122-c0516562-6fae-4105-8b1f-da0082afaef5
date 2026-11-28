#!/usr/bin/env python3
"""One-shot demo of the copy API against a running instance.

Usage:
    python demo/seed.py [BASE_URL]

Default BASE_URL is http://127.0.0.1:8000.  The script only uses the public
HTTP API, so it can also be replayed step by step from /docs.
Start from an empty database for the expected release ids.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")


def call(method: str, path: str, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read()
            return response.status, json.loads(body) if body else None
    except urllib.error.HTTPError as error:
        body = error.read()
        return error.code, json.loads(body) if body else None


def show(title: str, status: int, body, limit: int = 900) -> None:
    print(f"\n=== {title} -> HTTP {status}")
    print(json.dumps(body, ensure_ascii=False, indent=2)[:limit])


PAGES = ["welcome", "tickets", "visit"]

COPY_V1 = {
    "pages": PAGES,
    "fallback_order": {
        "zh": ["en"],
        "en": ["zh"],
        "fr": ["en", "zh"],
        "ja": ["en", "zh"],
    },
    "copy": {
        "welcome": {
            "zh": "欢迎，{visitor_name}！请在屏幕上选择您要办理的业务。",
            "en": "Welcome, {visitor_name}! Please choose a service.",
        },
        "tickets": {
            "zh": "您预约的 {ticket_type} 票，参观日期 {visit_date}，共 {group_size} 人。",
            "en": "Your {ticket_type} ticket for {visit_date}, party of {group_size}.",
            "ja": "{visit_date} の {ticket_type} チケット、{group_size} 名様。",
        },
        "visit": {
            "zh": "今日展览：{exhibit_name}，位于 {floor} 层。",
            "en": "Today's exhibition: {exhibit_name}, floor {floor}.",
            "ja": "本日の展覧会：{exhibit_name}、{floor} 階。",
        },
    },
    "note": "2026 春季文案",
}

# A revision that introduces {gallery}: no kiosk declares that parameter,
# so the release can serve none of the enabled model's languages.
COPY_V2_BAD = {
    **COPY_V1,
    "note": "改稿：新增展厅参数 {gallery}",
    "copy": {
        **COPY_V1["copy"],
        "visit": {
            "zh": "今日展览：{exhibit_name}（{gallery}），位于 {floor} 层。",
            "en": "Today's exhibition: {exhibit_name} ({gallery}), floor {floor}.",
            "ja": "本日の展覧会：{exhibit_name}（{gallery}）、{floor} 階。",
        },
    },
}

# The revised draft drops {gallery} *and* drops {floor} from the Chinese /
# English visit page, so the old kiosk (which cannot supply {floor}) becomes
# serviceable and can be enabled after this version is published.
COPY_V2_GOOD = {
    **COPY_V1,
    "note": "改稿完成：zh/en 的 visit 页去掉楼层参数，老机型也能服务",
    "copy": {
        **COPY_V1["copy"],
        "visit": {
            "zh": "今日展览：{exhibit_name}，请按现场指引前往。",
            "en": "Today's exhibition: {exhibit_name}. Please follow the signs.",
            "ja": "本日の展覧会：{exhibit_name}、{floor} 階。",
        },
    },
}

MODEL_2024 = {
    "key": "kiosk-2024",
    "name": "2024 款自助机",
    "required_languages": ["zh", "en", "fr"],
    "page_params": {
        "welcome": ["visitor_name", "member_id"],
        "tickets": ["visit_date", "ticket_type", "group_size"],
        "visit": ["exhibit_name", "floor"],
    },
}

MODEL_2019 = {
    "key": "kiosk-2019",
    "name": "2019 款自助机（无楼层数据）",
    "required_languages": ["zh", "en"],
    "page_params": {
        "welcome": ["visitor_name"],
        "tickets": ["visit_date", "ticket_type", "group_size"],
        "visit": ["exhibit_name"],  # cannot fill {floor}
    },
}

# A mid-size machine without floor data, used for the takeover demo once v2
# (which no longer needs {floor}) is active.
MODEL_MINI = {
    "key": "kiosk-mini",
    "name": "小型自助机（无楼层数据）",
    "required_languages": ["zh", "en"],
    "page_params": {
        "welcome": ["visitor_name"],
        "tickets": ["visit_date", "ticket_type", "group_size"],
        "visit": ["exhibit_name"],
    },
}


def main() -> int:
    print(f"demo against {BASE}")

    show("1. 申报新老两种机型", *call("PUT", "/api/models/kiosk-2024", MODEL_2024), limit=200)
    show("   老机型 visit 页只保证 exhibit_name，无 floor", *call("PUT", "/api/models/kiosk-2019", MODEL_2019), limit=200)

    status, body = call("POST", "/api/releases", COPY_V1)
    show("2. 提交文案 v1（草稿 + 服务能力预览）", status, body)
    v1 = body["release"]["id"]

    show("3. 发布 v1", *call("POST", f"/api/releases/{v1}/publish"), limit=300)

    show("4. 启用新机型 kiosk-2024（fr 回退到 en）", *call("POST", "/api/models/kiosk-2024/enable"))
    show("5. 启用老机型 kiosk-2019：该版 zh/en 都用 floor，报出不能服务的语种，暂不启用", *call("POST", "/api/models/kiosk-2019/enable"), limit=1400)

    show("6. 终端 kiosk-2024 取 zh", *call("GET", "/api/kiosk/kiosk-2024/copy?language=zh"))
    show("7. 终端 kiosk-2024 取 fr（整套使用 en）", *call("GET", "/api/kiosk/kiosk-2024/copy?language=fr"))
    show("8. 未启用的 kiosk-2019 取文案被拒", *call("GET", "/api/kiosk/kiosk-2019/copy?language=zh"), limit=300)

    status, body = call("POST", "/api/releases", COPY_V2_BAD)
    show("9. 提交改稿 v2（新增 {gallery}，预览指出现役机型不可服务）", status, body)
    v2 = body["release"]["id"]

    show("10. 发布 v2：拒绝并指出机型与语种，v1 继续生效", *call("POST", f"/api/releases/{v2}/publish"), limit=2200)
    show("   当前生效版本仍是 v1", *call("GET", "/api/releases/active"), limit=300)

    show("11. 修改草稿 v2（去掉 {gallery}）", *call("PUT", f"/api/releases/{v2}", COPY_V2_GOOD), limit=400)
    show("12. 再次发布 v2", *call("POST", f"/api/releases/{v2}/publish"), limit=300)
    show("13. 终端 kiosk-2024 取 fr（新版本，仍整套使用 en）", *call("GET", "/api/kiosk/kiosk-2024/copy?language=fr"))

    show("14. 改稿发布后启用老机型 kiosk-2019（zh/en 的 visit 页已不再需要 floor）", *call("POST", "/api/models/kiosk-2019/enable"), limit=700)
    show("15. 终端 kiosk-2019 取 zh（整套可用）", *call("GET", "/api/kiosk/kiosk-2019/copy?language=zh"), limit=700)

    show("16. 退回 v1：v1 的 zh/en 需要 floor，会弄停老机型，应被拒绝", *call("POST", f"/api/releases/{v1}/rollback"), limit=1200)
    show("   当前生效版本仍是 v2，老机型仍可取文案", *call("GET", "/api/kiosk/kiosk-2019/copy?language=en"), limit=400)

    # ---- 续办：访客换机 ----
    show("17. 申报小型自助机 kiosk-mini（visit 页无 floor）", *call("PUT", "/api/models/kiosk-mini", MODEL_MINI), limit=300)

    status, body = call(
        "POST",
        "/api/sessions",
        {"terminal_id": "K-2024-03", "model": "kiosk-2024", "language": "fr"},
    )
    show("18. 访客在 K-2024-03 开办（fr 整套回退到 en，同时发续办码）", status, body, limit=900)
    code = body["code"]

    show("19. 读完第 1 页 welcome 并确认", *call("POST", f"/api/sessions/{code}/confirm", {"terminal_id": "K-2024-03", "page": "welcome"}), limit=500)
    show("   同一页重发：duplicate=true，只记一次", *call("POST", f"/api/sessions/{code}/confirm", {"terminal_id": "K-2024-03", "page": "welcome"}), limit=500)
    show("   乱序确认 visit 被拒，并指出下一页", *call("POST", f"/api/sessions/{code}/confirm", {"terminal_id": "K-2024-03", "page": "visit"}), limit=500)

    show("20. 用未启用的接手机型接手：被拒，原机与续办码不受影响",
         *call("POST", f"/api/sessions/{code}/resume", {"terminal_id": "K-MINI-01", "model": "kiosk-mini"}), limit=700)

    show("21. 启用小型机 kiosk-mini（v2 的 visit 页不再要 floor，可启用）", *call("POST", "/api/models/kiosk-mini/enable"), limit=600)

    status, body = call(
        "POST",
        f"/api/sessions/{code}/resume",
        {"terminal_id": "K-MINI-01", "model": "kiosk-mini"},
    )
    show("22. 同一访客到 K-MINI-01 扫码接手（仍用 v2 与 en）", status, body, limit=700)
    if status != 200:
        print("\n接手失败，演示到此为止；请确认 v2 已发布且 kiosk-mini 覆盖 visit 页。")
        return 1

    show("23. 原机 K-2024-03 的迟到确认被退回", *call("POST", f"/api/sessions/{code}/confirm", {"terminal_id": "K-2024-03", "page": "tickets"}), limit=500)
    show("24. 接手终端 K-MINI-01 继续确认余下页面", *call("POST", f"/api/sessions/{code}/confirm", {"terminal_id": "K-MINI-01", "page": "tickets"}), limit=500)
    show("   确认最后一页 visit，会话完成", *call("POST", f"/api/sessions/{code}/confirm", {"terminal_id": "K-MINI-01", "page": "visit"}), limit=600)
    show("25. 同一续办码再换第三台机器：被拒（只准换机一次）",
         *call("POST", f"/api/sessions/{code}/resume", {"terminal_id": "K-MINI-02", "model": "kiosk-mini"}), limit=500)
    show("   接手终端重扫取回剩余页（已确认的页不再出现）",
         *call("POST", f"/api/sessions/{code}/resume", {"terminal_id": "K-MINI-01", "model": "kiosk-mini"}), limit=600)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
