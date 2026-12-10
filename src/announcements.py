"""Read-only, date-stamped official A-share disclosure headlines."""
from __future__ import annotations

from datetime import date, timedelta
from html import unescape
import re

import requests


_BASE = "https://www.cninfo.com.cn"
_REFERER = {"Referer": _BASE + "/new/fulltextSearch"}
_PDF = re.compile(r"finalpage/(\d{4}-\d{2}-\d{2})/\d+\.pdf", re.IGNORECASE)
_INDEX_CODES = {"000001", "000016", "000300", "000852", "000905"}


def fetch_recent_announcements(code: str, *, today: date | None = None) -> dict:
    """Never turn a provider failure or unsupported symbol into 'no events'."""
    end = today or date.today()
    start = end - timedelta(days=13)
    info = {"symbol": code, "source": "巨潮资讯网", "from": start.isoformat(), "through": end.isoformat(), "items": []}
    if not re.fullmatch(r"[036]\d{5}", code) or code.startswith("399") or code in _INDEX_CODES:
        return {**info, "status": "unsupported"}
    try:
        with requests.Session() as session:
            session.trust_env = False

            def query(path, params):
                response = session.post(_BASE + path, data=params, headers=_REFERER, timeout=(2, 5), allow_redirects=False)
                if response.status_code != 200:
                    raise ValueError("disclosure source unavailable")
                return response.json()

            candidates = query("/new/information/topSearch/query", {"keyWord": code, "maxNum": 5})
            identity = next((x for x in candidates if x.get("code") == code and x.get("category") == "A股"), None)
            org = str((identity or {}).get("orgId") or "")
            if not re.fullmatch(r"\d{5,20}", org):
                return {**info, "status": "unavailable"}
            payload = query("/new/hisAnnouncement/query", {
                "pageNum": 1, "pageSize": 20, "tabName": "fulltext",
                "stock": f"{code},{org}", "column": "sse" if code.startswith("6") else "szse",
                "seDate": f"{start.isoformat()}~{end.isoformat()}", "isHLtitle": "false",
            })
        rows = payload.get("announcements")
        if rows is None and payload.get("totalAnnouncement") == 0:
            return {**info, "status": "empty"}
        if not isinstance(rows, list) or (not rows and payload.get("totalAnnouncement") != 0):
            return {**info, "status": "unavailable"}
        items = []
        seen = set()
        malformed = False
        for row in rows:
            path = str(row.get("adjunctUrl") or "")
            match = _PDF.fullmatch(path)
            title = unescape(re.sub(r"<[^>]*>", "", str(row.get("announcementTitle") or ""))).strip()
            if row.get("secCode") != code or not match or not title:
                malformed = True
                continue
            if path in seen or not start <= date.fromisoformat(match[1]) <= end:
                continue
            seen.add(path)
            items.append({"title": title[:200], "published_date": match[1], "url": "https://static.cninfo.com.cn/" + path})
        items.sort(key=lambda item: item["published_date"], reverse=True)
        status = ("partial" if malformed else "ok") if items else ("unavailable" if rows else "empty")
        return {**info, "status": status, "items": items[:8], "has_more": len(items) > 8 or payload.get("hasMore") is True}
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        return {**info, "status": "unavailable"}
