"""Unit tests for official keyless 2025/2026 state statute parsers."""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import ingest_state_statutes as ss  # noqa: E402


def test_parse_ok_index_links_skips_repealed():
    html = (
        '<a href="DeliverDocument.asp?CiteID=71487">§ 1. Property Exempt from Forced Sale</a>'
        '<a href="DeliverDocument.asp?CiteID=71489">§ 1.2. Repealed</a>'
        '<a href="DeliverDocument.asp?CiteID=71491">§ 2. Homestead - Area and Value</a>'
    )
    links = ss.parse_ok_index_links(html)
    assert len(links) == 2
    assert links[0][0] == "1"
    assert links[1][0] == "2"


def test_parse_florida_chapter_html_extracts_sections_with_ord_zero():
    html = (
        "<p>83.56 Termination of rental agreement.—(1) If the landlord materially fails to comply with the rental agreement "
        "and the noncompliance continues for 7 days after delivery of written notice, the tenant may terminate the rental agreement.</p>"
        "<p>83.57 Termination of tenancy without specific term.—A tenancy without a specific duration may be terminated by either party "
        "giving written notice in the manner provided in s. 83.56(4).</p>"
    )
    recs = ss.parse_florida_chapter_html(html, "83", "https://www.leg.state.fl.us/statutes/", year="2025")
    assert len(recs) == 2
    assert recs[0]["work_id"] == "Fla. Stat. § 83.56"
    assert recs[0]["authority_level"] == "statute"
    assert recs[0]["chunks"][0]["ord"] == 0
    assert "Florida Statutes (2025)" in recs[0]["chunks"][0]["body"]


def test_parse_utah_xml_extracts_section_and_catchline():
    xml = """<part>
      <section number="78B-5-503">
        <catchline>Homestead exemption</catchline>
        <subsection>An individual is entitled to a homestead exemption consisting of property in this state in an amount not exceeding the statutory limit amended in 2025.</subsection>
      </section>
    </part>"""
    recs = ss.parse_utah_xml(xml, "https://le.utah.gov/xcode/Title78B/Chapter5/78B-5-P5.html")
    assert len(recs) == 1
    assert recs[0]["work_id"] == "Utah Code § 78B-5-503"
    assert recs[0]["jurisdiction"] == "us-ut"
    assert "Homestead exemption" in recs[0]["case_name"]


def test_parse_ca_law_section_line_filters_active_target_sections():
    row = "\t".join(
        [
            "`1`",
            "`LAB`",
            "`2922.`",
            "`1`",
            "`A`",
            "`B`",
            "`C`",
            "`D`",
            "`E`",
            "`F`",
            "`Y`",
            "<p>An employment, having no specified term, may be terminated at the will of either party on notice to the other. Employment for a specified term means an employment for a period greater than one month.</p>",
        ]
    )
    rec = ss.parse_ca_law_section_line(row, year="2025")
    assert rec is not None
    assert rec["work_id"] == "Cal. Lab. Code § 2922"
    assert rec["jurisdiction"] == "us-ca"
    assert rec["chunks"][0]["ord"] == 0
