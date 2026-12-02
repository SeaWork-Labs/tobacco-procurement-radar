import argparse
import calendar
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


API_PATH = "/outer-gateway/bid/SearchProjectForAI"
TZ = dt.timezone(dt.timedelta(hours=8))
FIELDS = ("id", "newsTypeName", "title", "publishTime", "areaName", "projectMoney",
          "projectClass", "purchaseType", "siginUpStopDate", "bidStartDate", "collectUrl",
          "sbkjBidUrl", "proviceName", "cityName", "countyName", "projectClassName",
          "partAName", "partBName", "agentName")


class RejectRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        raise RuntimeError("服务返回重定向，已阻止向其他地址发送凭据")


def dates(mode, start, end):
    today = dt.datetime.now(TZ).date()
    if start or end:
        if not start or not end:
            raise ValueError("自定义日期必须同时提供--start-date和--end-date")
        lower, upper = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    elif mode == "analysis":
        month = today.year * 12 + today.month - 1 - 6
        year, month = divmod(month, 12)
        month += 1
        lower = dt.date(year, month, min(today.day, calendar.monthrange(year, month)[1]))
        upper = today
    else:
        lower, upper = today - dt.timedelta(days=29), today
    if lower > upper:
        raise ValueError("开始日期不得晚于结束日期")
    return lower.isoformat() + " 00:00:00", upper.isoformat() + " 23:59:59"


def origin():
    value = os.environ.get("BBIAO_SERVER_URL", "https://gate.gov-bid.com").rstrip("/")
    parsed = urllib.parse.urlsplit(value)
    if (parsed.scheme != "https" or parsed.hostname != "gate.gov-bid.com"
            or parsed.username or parsed.password or parsed.port not in (None, 443)
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("服务地址必须是已核实的HTTPS世舶服务域名")
    return "https://gate.gov-bid.com"


def request(base, key, payload, timeout):
    url = base + API_PATH + "?" + urllib.parse.urlencode({"key": key})
    req = urllib.request.Request(url, json.dumps(payload, ensure_ascii=False).encode(),
                                 {"Content-Type": "application/json", "Accept": "application/json"},
                                 method="POST")
    try:
        opener = urllib.request.build_opener(RejectRedirect())
        with opener.open(req, timeout=timeout) as response:
            if response.status != 200:
                raise RuntimeError("服务返回非成功HTTP状态")
            body = response.read(5 * 1024 * 1024 + 1)
            if len(body) > 5 * 1024 * 1024:
                raise RuntimeError("服务响应超过本地安全读取上限")
            obj = json.loads(body)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP请求失败（状态{exc.code}）；未将其视为无匹配") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise RuntimeError("网络请求失败或超时；未将其视为无匹配") from None
    if (not isinstance(obj, dict) or obj.get("code") != 200
            or obj.get("subCode") != "0000000000"):
        raise RuntimeError("接口或业务状态未明确成功；未将其视为无匹配")
    data = obj.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise RuntimeError("响应data.data列表缺失或类型异常；未将其视为无匹配")
    records, has_next = data["data"], data.get("hasNext")
    if data.get("pageId") != payload["pageId"]:
        raise RuntimeError("响应页码与请求不一致，已停止分页")
    if not isinstance(has_next, bool):
        raise RuntimeError("响应hasNext缺失或类型异常，已停止分页")
    if len(records) > payload["pageNumber"]:
        raise RuntimeError("返回记录数超过请求页大小，已停止分页")
    reported_size = data.get("pageNumber")
    if reported_size is not None and (not isinstance(reported_size, int) or reported_size < 0):
        raise RuntimeError("响应页大小格式异常")
    if not all(isinstance(row, dict) for row in records):
        raise RuntimeError("响应记录结构异常")
    return records, has_next, data.get("total"), reported_size


def main():
    parser = argparse.ArgumentParser(description="烟草行业招采首页查询及有限样本分析")
    parser.add_argument("mode", choices=("query", "analysis"))
    parser.add_argument("--area", default="")
    parser.add_argument("--keyword", default="烟草|烟叶|卷烟|复烤|烟用")
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument("--page", type=int, default=1)
    parser.add_argument("--page-size", type=int, default=10)
    parser.add_argument("--max-pages", type=int, default=5)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--timeout", type=int, default=25)
    args = parser.parse_args()
    if not 1 <= args.page_size <= 20 or not 1 <= args.max_pages <= 5 or args.page < 1:
        parser.error("页码须为正整数，每页须为1–20条，分析最多5页")
    start, end = dates(args.mode, args.start_date, args.end_date)
    payload = {"startDate": start, "endDate": end, "pageId": args.page,
               "pageNumber": args.page_size, "className": "招标信息,中标信息,采购意向",
               "OrderByType": "发布时间", "keyword": args.keyword}
    if args.area:
        payload["areaName"] = args.area
    if args.dry_run:
        print(json.dumps({"status": "plan_only", "query_executed": False,
                          "requests_attempted": 0, "filters": payload,
                          "pages_to_fetch": 1 if args.mode == "query" else args.max_pages},
                         ensure_ascii=False, indent=2))
        return 0
    key = os.environ.get("BBIAO_API_KEY", "").strip()
    if not key:
        print(json.dumps({"status": "error", "query_executed": False, "requests_attempted": 0,
                          "error": "未配置BBIAO_API_KEY，未发出业务查询请求"}, ensure_ascii=False))
        return 1
    try:
        base = origin()
        page_count = 1 if args.mode == "query" else args.max_pages
        collected, pages, has_next, total = [], [], None, None
        requests_attempted = 0
        for page in range(args.page, args.page + page_count):
            payload["pageId"] = page
            requests_attempted += 1
            rows, has_next, total, reported_size = request(base, key, payload, args.timeout)
            pages.append({"page": page, "raw_count": len(rows), "reported_page_size": reported_size,
                          "pagination_metadata_verified": reported_size == args.page_size})
            collected.extend({field: row[field] for field in FIELDS if field in row} for row in rows)
            if (args.mode == "query" or has_next is False or not rows
                    or reported_size != args.page_size):
                break
        output = {"status": "ok", "query_executed": True, "requests_attempted": requests_attempted,
                  "mode": args.mode, "filters": payload, "pages": pages,
                  "raw_count": sum(page["raw_count"] for page in pages),
                  "records": collected, "server_total": total, "has_next": has_next,
                  "date_field": "publishTime", "coverage": "默认首页，非全部数据" if args.mode == "query" else "最多5页有限样本，非全量"}
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, RuntimeError) as exc:
        attempted = locals().get("requests_attempted", 1 if "base" in locals() else 0)
        print(json.dumps({"status": "error", "query_executed": attempted > 0,
                          "requests_attempted": attempted,
                          "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
