"""Tests for Agent multi-format export (xlsx/csv/json/md) and dragged endpoint context."""

from __future__ import annotations

import io
import json
import zipfile
import xml.etree.ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from moltskin.services.core import agent, data_export, db, main
from moltskin.services.core.security import get_token


@pytest.fixture
def api(data_dir):
    db.init_db()
    with TestClient(main.app, headers={"Authorization": f"Bearer {get_token()}"}) as client:
        yield client


def test_export_dataset_all_formats():
    rows = [
        {"title": "热门视频 A", "likes": 1234, "author": "@alice", "tags": ["ai", "tech"]},
        {"title": "热门视频 B", "likes": 567, "author": "@bob", "tags": ["dev"]},
    ]
    # XLSX: valid zip containing required OOXML parts & Chinese strings
    xlsx_bytes, mime, fname = data_export.export_dataset("xlsx", title="TikTok 热门", rows=rows)
    assert "spreadsheetml.sheet" in mime and fname.endswith(".xlsx")
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        names = set(zf.namelist())
        assert {"[Content_Types].xml", "xl/workbook.xml", "xl/worksheets/sheet1.xml", "xl/styles.xml"} <= names
        sheet = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "热门视频 A" in sheet and "1234" in sheet and 'state="frozen"' in sheet

    # CSV: UTF-8 BOM + header + rows
    csv_bytes, csv_mime, csv_name = data_export.export_dataset("csv", title="TikTok 热门", rows=rows)
    assert "text/csv" in csv_mime and csv_name.endswith(".csv")
    assert csv_bytes.startswith(b"\xef\xbb\xbf")
    csv_text = csv_bytes.decode("utf-8-sig")
    assert "title,likes,author,tags" in csv_text and "热门视频 A" in csv_text

    # JSON
    json_bytes, json_mime, json_name = data_export.export_dataset("json", title="TikTok 热门", rows=rows)
    assert "application/json" in json_mime and json_name.endswith(".json")
    assert json.loads(json_bytes.decode("utf-8"))[0]["likes"] == 1234

    # Markdown
    md_bytes, md_mime, md_name = data_export.export_dataset("md", title="TikTok 热门", rows=rows, summary="共 2 条")
    assert "text/markdown" in md_mime and md_name.endswith(".md")
    md_text = md_bytes.decode("utf-8")
    assert "# TikTok 热门" in md_text and "| title | likes | author | tags |" in md_text

    with pytest.raises(ValueError):
        data_export.export_dataset("pdf", rows=rows)


def test_export_dataset_xlsx_sheet_name_with_quote_and_control_char():
    # A double quote in the export title used to break out of the sheet
    # name attribute in xl/workbook.xml, producing a corrupt .xlsx.
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    for title, expected in (('Sales "Q1" report', 'Sales "Q1" report'), ("Sales\x01Q1", "SalesQ1")):
        xlsx_bytes, _mime, _fname = data_export.export_dataset(
            "xlsx", title=title, rows=[{"title": "Video A", "likes": 1234}]
        )
        with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
            workbook = ET.fromstring(zf.read("xl/workbook.xml"))
        assert workbook.find(".//m:sheet", ns).get("name") == expected


def test_agent_export_endpoint_returns_downloadable_files(api):
    rows = [{"name": "Item 1", "score": 99}]
    for fmt, expected_ext in (("xlsx", ".xlsx"), ("csv", ".csv"), ("json", ".json"), ("md", ".md")):
        res = api.post("/api/v1/agent/export-data", json={"format": fmt, "title": "测试导出", "rows": rows})
        assert res.status_code == 200
        assert expected_ext in res.headers.get("content-disposition", "")
        assert len(res.content) > 10
    bad = api.post("/api/v1/agent/export-data", json={"format": "exe", "rows": rows})
    assert bad.status_code == 422


def test_scoped_messages_include_all_module_awareness(api):
    msgs = agent.build_scoped_llm_messages(
        [{"role": "user", "content": "看一下窗口列表"}],
        pinned_profile_ids=[],
        touched_profile_ids=set(),
        workspace="base",
    )
    sys_prompt = msgs[0]["content"]
    assert "默认掌握 Moltskin 全部业务模块" in sys_prompt


def test_agent_export_data_table_and_create_profile_tools(api):
    # 1) export_data_table produces a scrape_data card with rows for Excel/CSV/JSON/MD export
    tbl = agent.execute_agent_tool(
        "export_data_table",
        {
            "title": "Amazon Kitchen BestSellers",
            "rows": [
                {"rank": 1, "title": "HydroJug 40oz", "price": "31.99"},
                {"rank": 2, "title": "Owala 24oz", "price": "27.99"},
            ],
            "summary": "浏览器手动整理",
        },
    )
    assert tbl["result"]["ok"] is True
    assert tbl["card"]["card_type"] == "scrape_data"
    assert tbl["card"]["count"] == 2 and len(tbl["card"]["rows"]) == 2

    # 2) create_profile creates a fresh isolated window (and deduplicates names)
    c1 = agent.execute_agent_tool("create_profile", {"name": "AI 新建独立窗", "module": "social"})
    assert c1["result"]["ok"] is True
    p1 = c1["result"]["profile"]
    assert p1["name"] == "AI 新建独立窗"
    assert c1["profile"]["id"] == p1["id"]

    c2 = agent.execute_agent_tool("create_profile", {"name": "AI 新建独立窗", "module": "social"})
    assert c2["result"]["profile"]["name"] == "AI 新建独立窗-2"
