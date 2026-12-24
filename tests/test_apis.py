# tests/test_apis.py
from __future__ import annotations

import pytest

FILTERS = ["MTD", "YTD", "QTD", "PREVIOUS MONTH", "PREVIOUS QUARTER"]


# -----------------------------
# Helpers
# -----------------------------
def assert_has_keys(obj: dict, keys: list[str]):
    for k in keys:
        assert k in obj, f"Missing key '{k}'"


def assert_axis_ranges(range_list):
    assert isinstance(range_list, list)
    assert len(range_list) == 5
    assert all(isinstance(x, str) for x in range_list)


def label_to_number_value(x: str) -> float:
    x = str(x).strip()
    if x == "0":
        return 0.0
    if x.endswith("Cr"):
        return float(x.replace("Cr", "")) * 1_00_00_000
    if x.endswith("L"):
        return float(x.replace("L", "")) * 1_00_000
    return float(x)


def label_to_number_volume(x: str) -> float:
    x = str(x).strip()
    if x == "0":
        return 0.0
    if x.endswith("KLtrs"):
        return float(x.replace("KLtrs", "").strip()) * 1000.0
    if x.endswith("Ltrs"):
        return float(x.replace("Ltrs", "").strip())
    return float(x)


# -----------------------------
# Auth middleware tests
# -----------------------------
def test_auth_missing_key_401(client_auth_enabled):
    c_no, _, _ = client_auth_enabled
    r = c_no.get("/dealers/+91 90000 00000/sales/overall-summary?asOfDate=2026-01-19")
    assert r.status_code == 401


def test_auth_wrong_key_401(client_auth_enabled):
    c_no, _, _ = client_auth_enabled
    r = c_no.get(
        "/dealers/+91 90000 00000/sales/overall-summary?asOfDate=2026-01-19",
        headers={"x-api-key": "wrong"},
    )
    assert r.status_code == 401


def test_auth_correct_key_200(client_auth_enabled):
    _, c_yes, _ = client_auth_enabled
    r = c_yes.get("/dealers/+91 90000 00000/sales/overall-summary?asOfDate=2026-01-19")
    assert r.status_code == 200


def test_options_preflight_bypasses_auth(client_auth_enabled):
    c_no, _, _ = client_auth_enabled
    r = c_no.options(
        "/dealers/+91 90000 00000/sales/overall-summary",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "x-api-key",
        },
    )
    # Depending on Starlette/CORS config, can be 200/204 OR 405.
    # Critical assertion: auth must NOT block OPTIONS.
    assert r.status_code != 401


# -----------------------------
# Concurrency (AnyIO thread pool for sync routes)
# -----------------------------
def test_api_threadpool_size_from_env(monkeypatch):
    import src.api as api_mod

    monkeypatch.setenv("API_THREADPOOL_SIZE", "173")
    assert api_mod._api_threadpool_size() == 173


def test_api_threadpool_size_clamped_high(monkeypatch):
    import src.api as api_mod

    monkeypatch.setenv("API_THREADPOOL_SIZE", "5000")
    assert api_mod._api_threadpool_size() == 1024


def test_api_threadpool_size_clamped_low(monkeypatch):
    import src.api as api_mod

    monkeypatch.setenv("API_THREADPOOL_SIZE", "3")
    assert api_mod._api_threadpool_size() == 8


def test_api_threadpool_size_invalid_uses_fallback(monkeypatch):
    import src.api as api_mod

    monkeypatch.setenv("API_THREADPOOL_SIZE", "not-a-number")
    assert api_mod._api_threadpool_size() == 256


# -----------------------------
# Health
# -----------------------------
def test_health_ok(client):
    r = client.get("/health")
    assert r.status_code == 200
    js = r.json()
    assert js["status"] == "ok"
    assert "maxInvoiceDate" in js


def test_health_is_explicitly_public_in_openapi(client):
    r = client.get("/openapi.json")
    assert r.status_code == 200
    js = r.json()
    health_get = js["paths"]["/health"]["get"]
    # Explicitly public by design (for probes).
    assert health_get.get("security") == []


# -----------------------------
# Dealer exists / not exists
# -----------------------------
@pytest.mark.parametrize(
    "path",
    [
        "/dealers/MISSING/sales/overall-summary",
        "/dealers/MISSING/sales/top-products",
        "/dealers/MISSING/sales/category-breakdown",
        "/dealers/MISSING/sales/channel-split",
        "/dealers/MISSING/sales/subbrand-split",
        "/dealers/MISSING/sales/analytics",
        "/dealers/MISSING/sales/products/search?periodType=MTD&asOfDate=2026-01-19",
    ],
)
def test_missing_dealer_returns_404(client, path):
    r = client.get(path)
    assert r.status_code == 404


def test_dealer_no_data_branch_products_search_400(client):
    r = client.get("/dealers/NODATA/sales/products/search?periodType=MTD&asOfDate=2026-01-19")
    assert r.status_code == 400
    js = r.json()
    assert "detail" in js


# -----------------------------
# asOfDate behavior
# -----------------------------
def test_asofdate_defaults_to_dataset_max(client):
    r = client.get("/dealers/+91 90000 00000/sales/overall-summary")
    assert r.status_code == 200
    js = r.json()
    assert js["meta"]["asOfDate"] == "2026-01-19"


def test_asofdate_future_clamps_to_dataset_max(client):
    r = client.get("/dealers/+91 90000 00000/sales/overall-summary?asOfDate=2099-01-01")
    assert r.status_code == 200
    js = r.json()
    assert js["meta"]["asOfDate"] == "2026-01-19"


# -----------------------------
# overall-summary
# -----------------------------
def test_overall_summary_ok_shape_and_axis_formatting_boundaries(client):
    r = client.get("/dealers/+91 90000 00000/sales/overall-summary?asOfDate=2026-01-19&distributionChannel=All")
    assert r.status_code == 200
    js = r.json()

    assert_has_keys(js, ["chartConfig", "data", "meta"])
    assert_has_keys(js["chartConfig"], ["title", "xAxis", "yAxis", "fy"])

    x = js["chartConfig"]["xAxis"]
    for fk in FILTERS:
        assert fk in x

    by = js["chartConfig"]["yAxis"]["byFilter"]
    for fk in FILTERS:
        assert fk in by
        assert_axis_ranges(by[fk]["valueRange"])
        assert_axis_ranges(by[fk]["volumeRange"])

    # Strong formatting boundary checks for MTD (stub ensures max ~ 1L and 1KLtrs)
    mtd_v = by["MTD"]["valueRange"]
    mtd_vol = by["MTD"]["volumeRange"]
    assert mtd_v[-1] == "1L", f"Expected top value label to be 1L, got {mtd_v}"
    assert mtd_vol[-1].endswith("KLtrs"), f"Expected top volume label in KLtrs, got {mtd_vol}"

    # data rows shape
    assert isinstance(js["data"], list)
    if js["data"]:
        row = js["data"][0]
        assert_has_keys(row, ["xAxis", "value", "volume", "filter"])


def test_overall_summary_distribution_channel_parse_csv_edge_cases(client):
    # all/all/ALL should behave like no filter (not error)
    r1 = client.get("/dealers/+91 90000 00000/sales/overall-summary?asOfDate=2026-01-19&distributionChannel=all")
    r2 = client.get("/dealers/+91 90000 00000/sales/overall-summary?asOfDate=2026-01-19&distributionChannel=All")
    assert r1.status_code == 200 and r2.status_code == 200

    # dedupe and tolerate empties
    r3 = client.get("/dealers/+91 90000 00000/sales/overall-summary?asOfDate=2026-01-19&distributionChannel=, ,11,,11, 11,")
    assert r3.status_code == 200


def test_overall_summary_mtd_bucket_truncates_to_asofdate(client):
    # asOfDate=2026-01-19 -> expect 15th-19th bucket and not 15th-21st
    r = client.get("/dealers/+91 90000 00000/sales/overall-summary?asOfDate=2026-01-19")
    assert r.status_code == 200
    js = r.json()

    mtd_buckets = js["chartConfig"]["xAxis"]["MTD"]
    assert any("15th-19th" == b for b in mtd_buckets), f"MTD buckets missing truncation: {mtd_buckets}"
    assert all("15th-21st" != b for b in mtd_buckets), f"MTD buckets not truncated: {mtd_buckets}"


def test_overall_summary_ytd_always_q1_q4_and_zero_fill(client):
    r = client.get("/dealers/+91 90000 00000/sales/overall-summary?asOfDate=2026-01-19")
    assert r.status_code == 200
    js = r.json()

    assert js["chartConfig"]["xAxis"]["YTD"] == ["Q1", "Q2", "Q3", "Q4"]

    ytd_rows = [d for d in js["data"] if d["filter"] == "YTD"]
    assert len(ytd_rows) == 4, f"Expected 4 YTD points, got {len(ytd_rows)}"

    m = {r["xAxis"]: (r["value"], r["volume"]) for r in ytd_rows}
    # API must always return all quarters (stable UI); values depend on data.
    assert m["Q2"][0] != 0
    # Others may be zero or non-zero depending on dataset coverage.


def test_overall_summary_invalid_asofdate_400(client):
    r = client.get("/dealers/+91 90000 00000/sales/overall-summary?asOfDate=2026-99-99")
    assert r.status_code == 400


# -----------------------------
# top-products
# -----------------------------
def test_top_products_ok_shape(client):
    r = client.get("/dealers/+91 90000 00000/sales/top-products?asOfDate=2026-01-19&limit=5")
    assert r.status_code == 200
    js = r.json()

    assert_has_keys(js, ["chartConfig", "data", "meta"])
    assert_has_keys(js["chartConfig"], ["xAxis", "yAxis", "filters", "options"])
    assert "categoriesByFilter" in js["chartConfig"]["xAxis"]
    assert "byFilter" in js["chartConfig"]["yAxis"]

    by = js["chartConfig"]["yAxis"]["byFilter"]
    for fk in FILTERS:
        assert fk in by
        assert_axis_ranges(by[fk]["valueRange"])
        assert_axis_ranges(by[fk]["volumeRange"])


def test_top_products_axis_scales_to_max_of_current_and_previous(client):
    r = client.get("/dealers/+91 90000 00000/sales/top-products?asOfDate=2026-01-19&limit=5&distributionChannel=11")
    assert r.status_code == 200
    js = r.json()

    rows = js["data"]["PREVIOUS QUARTER"]
    max_needed = 0.0
    for rr in rows:
        max_needed = max(max_needed, float(rr.get("valuethisMonth", 0.0)), float(rr.get("valuelastMonth", 0.0)))

    v_range = js["chartConfig"]["yAxis"]["byFilter"]["PREVIOUS QUARTER"]["valueRange"]
    top = max(label_to_number_value(v) for v in v_range)

    assert top >= max_needed, f"Axis top {top} < required max {max_needed}. Range={v_range}"


def test_top_products_limit_bounds(client):
    assert client.get("/dealers/+91 90000 00000/sales/top-products?asOfDate=2026-01-19&limit=1").status_code == 200
    assert client.get("/dealers/+91 90000 00000/sales/top-products?asOfDate=2026-01-19&limit=50").status_code == 200
    # Query constraint should reject > 50 with 422
    assert client.get("/dealers/+91 90000 00000/sales/top-products?asOfDate=2026-01-19&limit=51").status_code == 422


# -----------------------------
# category-breakdown
# -----------------------------
def test_category_breakdown_includes_subcategory_split(client):
    r = client.get("/dealers/+91 90000 00000/sales/category-breakdown?asOfDate=2026-01-19&distributionChannel=11")
    assert r.status_code == 200
    js = r.json()

    assert isinstance(js["data"], list)
    blk = next((b for b in js["data"] if b["option"] == "Value" and b["filter"] == "MTD"), None)
    assert blk is not None
    assert "points" in blk and isinstance(blk["points"], list)
    if blk["points"]:
        p0 = blk["points"][0]
        assert "subCategorySplit" in p0
        assert isinstance(p0["subCategorySplit"], list)


def test_category_breakdown_percentages_ok(client):
    r = client.get("/dealers/+91 90000 00000/sales/category-breakdown?asOfDate=2026-01-19")
    assert r.status_code == 200
    js = r.json()

    blk = next((b for b in js["data"] if b["option"] == "Value" and b["filter"] == "MTD"), None)
    assert blk is not None
    total = float(blk["total"] or 0.0)
    if total > 0 and blk["points"]:
        s = sum(float(p.get("percentage", 0.0)) for p in blk["points"])
        assert 95 <= s <= 105, f"Percentages should sum ~100, got {s}"


# -----------------------------
# channel-split
# -----------------------------
def test_channel_split_ok(client):
    r = client.get("/dealers/+91 90000 00000/sales/channel-split?asOfDate=2026-01-19&distributionChannel=All")
    assert r.status_code == 200
    js = r.json()
    assert_has_keys(js, ["graphConfig", "data", "meta"])
    assert_has_keys(js["graphConfig"], ["xAxis", "yAxis", "filters"])
    assert isinstance(js["data"], list)


# -----------------------------
# subbrand-split
# -----------------------------
def test_subbrand_split_normalizes_blank_and_null_to_others(client):
    r = client.get("/dealers/+91 90000 00000/sales/subbrand-split?asOfDate=2026-01-19&distributionChannel=All")
    assert r.status_code == 200
    js = r.json()

    blocks = js["data"]
    assert isinstance(blocks, list)
    vb = next((b for b in blocks if b["option"] == "Value" and b["filter"] == "MTD"), None)
    assert vb is not None

    names = [p["subBrandName"] for p in vb["points"]]
    assert "Others" in names, f"Expected Others after normalization, got {names}"


def test_subbrand_split_returns_only_billed_subbrands_not_padded(client):
    """
    Stub returns exactly 3 subbrand rows.
    We ensure API doesn't pad to canonical list.
    """
    r = client.get("/dealers/+91 90000 00000/sales/subbrand-split?asOfDate=2026-01-19")
    assert r.status_code == 200
    js = r.json()

    vb = next((b for b in js["data"] if b["option"] == "Value" and b["filter"] == "MTD"), None)
    assert vb is not None, "MTD Value block missing"
    assert len(vb["points"]) == 3, f"Expected 3 points, got {len(vb['points'])}: {vb['points']}"


# -----------------------------
# analytics
# -----------------------------
def test_sales_analytics_ok(client):
    r = client.get("/dealers/+91 90000 00000/sales/analytics?asOfDate=2026-01-19&distributionChannel=11")
    assert r.status_code == 200
    js = r.json()
    assert_has_keys(js, ["data", "meta"])
    assert "Value" in js["data"] and "Volume" in js["data"]

    for fk in FILTERS:
        assert fk in js["data"]["Value"]
        assert_has_keys(js["data"]["Value"][fk], ["previous", "current", "growthPercentage"])


# -----------------------------
# products/search
# -----------------------------
def test_products_search_ok(client):
    r = client.get("/dealers/+91 90000 00000/sales/products/search?periodType=MTD&asOfDate=2026-01-19")
    assert r.status_code == 200
    js = r.json()
    assert_has_keys(js, ["periodType", "filters", "outputColumns", "pagination", "window", "data", "totals", "meta"])
    assert isinstance(js["data"], list)


def test_products_search_download_report_ignores_pagination(client):
    r = client.get(
        "/dealers/+91 90000 00000/sales/products/search?"
        "periodType=MTD&asOfDate=2026-01-19&downloadReport=true&page=5&pageSize=1"
    )
    assert r.status_code == 200
    js = r.json()
    # Stub universe count = 10
    assert js["pagination"]["page"] == 0
    assert js["pagination"]["pageSize"] == 10
    assert js["pagination"]["totalRows"] == 10
    assert js["pagination"]["totalPages"] in (0, 1, 10)  # depends on your exact logic; should not crash


def test_products_search_custom_invalid_date_format_400(client):
    r = client.get("/dealers/+91 90000 00000/sales/products/search?periodType=CUSTOM&startDate=2026-13-01&endDate=2026-01-31")
    assert r.status_code == 400


def test_products_search_custom_start_after_end_400(client):
    r = client.get("/dealers/+91 90000 00000/sales/products/search?periodType=CUSTOM&startDate=2026-02-01&endDate=2026-01-31")
    assert r.status_code == 400


def test_products_search_sort_growth_changes_order(client):
    r1 = client.get("/dealers/+91 90000 00000/sales/products/search?periodType=MTD&asOfDate=2026-01-19&sortBy=growth&sortOrder=desc")
    r2 = client.get("/dealers/+91 90000 00000/sales/products/search?periodType=MTD&asOfDate=2026-01-19&sortBy=growth&sortOrder=asc")
    assert r1.status_code == 200 and r2.status_code == 200
    js1, js2 = r1.json(), r2.json()
    if js1["data"] and js2["data"]:
        assert js1["data"][0]["productCode"] != js2["data"][0]["productCode"], "Expected different order for asc vs desc"


def test_products_search_filter_case_insensitive_validation(client):
    # Valid filters are ["Exterior","Interior"], ["One","Others"], ["11","12"] in stub
    # Provide lowercase to verify case-insensitive validation
    r = client.get(
        "/dealers/+91 90000 00000/sales/products/search?"
        "periodType=MTD&asOfDate=2026-01-19&category=exterior&subBrand=one&distributionChannel=11"
    )
    assert r.status_code == 200


def test_products_search_subbrand_prime_accepted_when_not_in_dealer_filter_list(client):
    """BUG-6: Prime is documented in OpenAPI; must 200 even if dealer has no Prime rows."""
    r = client.get(
        "/dealers/+91 90000 00000/sales/products/search?"
        "periodType=MTD&asOfDate=2026-01-19&subBrand=Prime"
    )
    assert r.status_code == 200


def test_products_search_subbrand_multi_one_prime_calista(client):
    r = client.get(
        "/dealers/+91 90000 00000/sales/products/search?"
        "periodType=MTD&asOfDate=2026-01-19&subBrand=One,Prime,Calista"
    )
    assert r.status_code == 200


def test_products_search_category_documented_not_in_dealer_filter_list_still_200(client):
    # Stub dealer filter discovery lists only Exterior, Interior; Waterproofing is still valid per OpenAPI.
    r = client.get(
        "/dealers/+91 90000 00000/sales/products/search?"
        "periodType=MTD&asOfDate=2026-01-19&category=Waterproofing"
    )
    assert r.status_code == 200


def test_products_search_xss_payload_is_escaped_in_error(client):
    r = client.get(
        "/dealers/+91 90000 00000/sales/products/search?"
        "periodType=MTD&asOfDate=2026-01-19&category=<script>alert(\"xss\")</script>"
    )
    assert r.status_code == 400
    js = r.json()
    d = js["detail"]
    assert "INVALID_FILTER_VALUE" == d["errorCode"]
    assert "<script>" not in d["message"]
    assert "&lt;script&gt;" in d["message"]
    assert all("<script>" not in v for v in d["details"]["invalid"])


def test_products_search_distribution_channel_multiselect_works(client):
    r = client.get(
        "/dealers/+91 90000 00000/sales/products/search?"
        "periodType=MTD&asOfDate=2026-01-19&distributionChannel=11,12"
    )
    assert r.status_code == 200


def test_products_search_distribution_channel_uses_global_allowed_values_not_only_dealer_filters(client):
    # Dealer-scoped filters can expose only "11", but API should still accept
    # globally documented channel ids (10,11,12,21) in request.
    r = client.get(
        "/dealers/CH11ONLY/sales/products/search?"
        "periodType=MTD&asOfDate=2026-01-19&distributionChannel=11,12"
    )
    assert r.status_code == 200


def test_products_search_large_page_short_circuits_to_empty_200(client):
    r = client.get(
        "/dealers/+91 90000 00000/sales/products/search?"
        "periodType=MTD&asOfDate=2026-01-19&page=999999&pageSize=25"
    )
    assert r.status_code == 200
    js = r.json()
    assert js["data"] == []
    assert js["pagination"]["page"] == 999999
    assert js["pagination"]["hasNext"] is False


def test_encoded_path_traversal_returns_400_not_connection_drop(client):
    r = client.get("/dealers/..%2F..%2Fetc%2Fpasswd/sales/overall-summary?asOfDate=2026-01-19")
    assert r.status_code == 400
    js = r.json()
    assert js["detail"]["errorCode"] == "INVALID_DEALER_ID"


def test_double_encoded_path_traversal_returns_400(client):
    r = client.get("/dealers/..%252F..%252Fetc%252Fpasswd/sales/overall-summary?asOfDate=2026-01-19")
    assert r.status_code == 400
    assert r.json()["detail"]["errorCode"] == "INVALID_DEALER_ID"


def test_dealer_id_with_dot_rejected_400(client):
    r = client.get("/dealers/6100004237.evil/sales/overall-summary?asOfDate=2026-01-19")
    assert r.status_code == 400
    assert r.json()["detail"]["errorCode"] == "INVALID_DEALER_ID"


def test_products_search_invalid_period_400(client):
    r = client.get("/dealers/+91 90000 00000/sales/products/search?periodType=BAD&asOfDate=2026-01-19")
    assert r.status_code == 400


def test_products_search_custom_requires_dates_400(client):
    r = client.get("/dealers/+91 90000 00000/sales/products/search?periodType=CUSTOM")
    assert r.status_code == 400


# -----------------------------
# Empty data windows / empty dealer behavior
# -----------------------------
@pytest.mark.parametrize(
    "path",
    [
        "/dealers/EMPTY/sales/overall-summary?asOfDate=2026-01-19",
        "/dealers/EMPTY/sales/top-products?asOfDate=2026-01-19",
        "/dealers/EMPTY/sales/category-breakdown?asOfDate=2026-01-19",
        "/dealers/EMPTY/sales/channel-split?asOfDate=2026-01-19",
        "/dealers/EMPTY/sales/subbrand-split?asOfDate=2026-01-19",
        "/dealers/EMPTY/sales/analytics?asOfDate=2026-01-19",
        "/dealers/EMPTY/sales/products/search?periodType=MTD&asOfDate=2026-01-19",
    ],
)
def test_endpoints_handle_empty_rows_gracefully(client, path):
    r = client.get(path)
    # products/search for EMPTY returns valid filters empty -> should still 200 or 400 depending on your logic
    assert r.status_code in (200, 400)


# -----------------------------
# growth percentage
# -----------------------------
def test_growth_pct_negative_to_positive_is_positive():
    from src.api import _growth_pct

    # prev negative, cur positive -> improvement should be positive %
    assert _growth_pct(47072.82, -11170.32) == 521.41


def test_growth_pct_normal_positive_baseline():
    from src.api import _growth_pct

    assert _growth_pct(150.0, 100.0) == 50.0
    assert _growth_pct(0.0, 0.0) == 0.0
    assert _growth_pct(100.0, 0.0) == 100.0


def test_growth_pct_both_negative_improvement():
    from src.api import _growth_pct

    # less negative than before -> positive growth
    assert _growth_pct(-50.0, -100.0) == 50.0