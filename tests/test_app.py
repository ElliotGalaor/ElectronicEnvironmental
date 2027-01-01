import io
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT))
os.environ["RRC_DB_PATH"] = str(Path(tempfile.mkdtemp()) / "test.db")
# Most tests change the database without an account; the edit access tests turn this off.
os.environ["RRC_OPEN_EDITING"] = "1"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.importer import import_table  # noqa: E402
from app.main import app  # noqa: E402
from app.tables import parse_bom  # noqa: E402

client = TestClient(app)


@pytest.fixture(autouse=True, scope="module")
def seeded():
    with db.session() as conn:
        conn.execute("DELETE FROM components")
        import_table(conn, (ROOT / "data" / "seed_components.csv").read_bytes(), "seed.csv")


def analyze_text(text: str, name="bom.csv", **params):
    r = client.post("/api/analyze", files={"file": (name, text.encode("utf-8"))}, data=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_home_page_and_example_bom():
    page = client.get("/").text
    assert 'id="tab-home"' in page and 'id="btnExample"' in page
    r = client.get("/examples/bom_example.csv")
    assert r.status_code == 200 and r.content == (ROOT / "examples" / "bom_example.csv").read_bytes()
    # The example offered on the home page is a BOM the analysis reads without manual mapping
    report = analyze_text(r.text, name="bom_example.csv")
    assert report["summary"]["lines"] > 10 and report["summary"]["not_found"] <= 2


def test_manufacturer_normalisation():
    assert db.normalize_manufacturer("TI") == "texas instruments"
    assert db.normalize_manufacturer("Texas Instruments Inc.") == "texas instruments"
    assert db.normalize_manufacturer("ON Semiconductor") == "onsemi"
    assert db.normalize_manufacturer("Würth Elektronik") == "wurth elektronik"


def test_example_bom_verdicts():
    rep = analyze_text((ROOT / "examples" / "bom_example.csv").read_text(encoding="utf-8"))
    s = rep["summary"]
    assert s["rohs2"]["verdict"] == "non_compliant"
    assert s["rohs3"]["verdict"] == "non_compliant"
    assert s["dnp"] == 1
    by_mpn = {l["bom_mpn"]: l for l in rep["lines"]}
    assert by_mpn["STM32F103C8T6"]["match"] == "exact"
    assert by_mpn["LM1117IMPX-3.3/NOPB"]["match"] == "exact"  # "TI" alias
    assert by_mpn["RC0603FR-0710KL"]["rohs3"] == "exemption"
    assert by_mpn["RC0603FR-0710KL"]["reach"] == "svhc"
    assert by_mpn["BSS138LT1G"]["match"] == "exact"   # present in the LCSC data
    assert by_mpn["DEMO-RELAY-12V"]["rohs2"] == "compliant"
    assert by_mpn["DEMO-RELAY-12V"]["rohs3"] == "non_compliant"
    assert by_mpn["RC0603FR-07100KL"]["match"] == "exact"   # present in the LCSC data
    assert by_mpn["SRR1260-470M"]["match"] == "not_found"
    # Part number not in the database but close to a known one: suggestions are offered
    near = analyze_text("MPN,Manufacturer\nRC0603FR-0710KZ,Yageo\n")["lines"][0]
    assert near["match"] == "not_found" and near["suggestions"]


def test_partial_match_on_suffix():
    # Known base part number + unknown packaging suffix: partial match, needs review
    line = analyze_text("MPN,Manufacturer\nBSS138-ZZTEST,onsemi\n")["lines"][0]
    assert line["match"] == "partial" and line["rohs3"] == "needs_review"


def test_lcsc_components_imported():
    with db.session() as conn:
        n = conn.execute("SELECT COUNT(*) FROM components WHERE source LIKE 'LCSC C%'").fetchone()[0]
        bad = conn.execute("SELECT COUNT(*) FROM components WHERE source LIKE 'LCSC C%' AND reach != 'unknown'").fetchone()[0]
    assert n >= 100 and bad == 0   # REACH not published by LCSC: never filled in from this source


def test_fully_compliant_bom():
    rep = analyze_text("MPN,Manufacturer,Qty\nNE555P,Texas Instruments,1\nLM358DR,TI,2\n")
    assert rep["summary"]["overall"] == "compliant"


def test_kicad_headers_reference_is_a_designator():
    text = "Reference,Value,Footprint,Qty,MPN\n\"R1,R2\",10k,R_0603,2,RC0603FR-0710KL\nU1,NE555,DIP-8,1,NE555P\n"
    lines, mapping = parse_bom(text.encode(), "bom.csv")
    assert mapping.headers[mapping.columns["designator"]] == "Reference"
    assert mapping.headers[mapping.columns["mpn"]] == "MPN"
    assert lines[0].designator == "R1,R2"


def test_french_headers_and_title_row():
    # BOMs exported by French-language tools must still be recognised
    text = "Nomenclature carte X;;;\n;;;\nRepère;Quantité;Fabricant;Référence fabricant\nU1;1;ST;L7805CV\n"
    lines, mapping = parse_bom(text.encode("cp1252"), "bom.csv")
    assert mapping.header_row == 2
    assert lines[0].mpn == "L7805CV" and lines[0].manufacturer == "ST"


def test_dnp_fitted_column():
    text = "MPN,Fitted\nNE555P,Yes\nLM358DR,No\n"
    lines, _ = parse_bom(text.encode(), "bom.csv")
    assert [l.dnp for l in lines] == [False, True]


def test_excel_bom():
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append(["Designator", "Manufacturer Part Number", "Manufacturer"])
    ws.append(["U1", "ATMEGA328P-AU", "Microchip Technology"])
    buf = io.BytesIO()
    wb.save(buf)
    r = client.post("/api/analyze", files={"file": ("bom.xlsx", buf.getvalue())})
    assert r.status_code == 200
    assert r.json()["lines"][0]["match"] == "exact"


def test_column_override():
    text = "Col A,Col B\nNE555P,TI\n"
    r = client.post("/api/analyze", files={"file": ("b.csv", text.encode())})
    assert r.status_code == 422  # no recognised MPN column
    rep = analyze_text(text, mapping='{"mpn": "Col A", "manufacturer": "Col B"}')
    assert rep["lines"][0]["match"] == "exact"


def test_xlsx_and_csv_export():
    text = (ROOT / "examples" / "bom_example.csv").read_bytes()
    for fmt in ("xlsx", "csv"):
        r = client.post(f"/api/analyze?format={fmt}", files={"file": ("bom.csv", text)})
        assert r.status_code == 200 and len(r.content) > 500


def test_csv_report_keeps_the_dash_of_a_line_not_populated():
    text = (ROOT / "examples" / "bom_example.csv").read_bytes()
    r = client.post("/api/analyze?format=csv", files={"file": ("bom.csv", text)})
    rows = [line.split(";") for line in r.content.decode("utf-8-sig").splitlines()]
    match = rows[0].index("Match")
    cells = [row[match] for row in rows[1:]]
    assert "-" in cells and "'-" not in cells


def test_component_crud():
    r = client.post("/api/components", json={"mpn": "TEST-123", "manufacturer": "Acme", "rohs2": "yes", "rohs3": "Compliant", "reach": "SVHC"})
    assert r.status_code == 201, r.text
    comp = r.json()
    assert (comp["rohs2"], comp["rohs3"], comp["reach"]) == ("compliant", "compliant", "svhc")
    assert client.post("/api/components", json={"mpn": "test-123", "manufacturer": "ACME"}).status_code == 422  # duplicate
    assert client.post("/api/components", json={"mpn": "X", "rohs2": "maybe"}).status_code == 422
    r = client.put(f"/api/components/{comp['id']}", json={**comp, "reach": "compliant"})
    assert r.json()["reach"] == "compliant"
    assert client.delete(f"/api/components/{comp['id']}").status_code == 204
    assert client.get(f"/api/components/{comp['id']}").status_code == 404


def test_french_and_legacy_status_values_are_accepted():
    # Files from French-language tools, and databases exported before v2.0.0
    for raw, status in (("oui", "compliant"), ("conforme", "compliant"), ("non conforme", "non_compliant"),
                        ("inconnu", "unknown"), ("Non-compliant", "non_compliant")):
        assert db.clean_status(raw, db.ROHS_STATUSES, "rohs2") == status


def test_rohs2_inferred_from_rohs3():
    with db.session() as conn:
        db.upsert(conn, {"mpn": "INFER-1", "manufacturer": "Acme", "rohs2": "unknown", "rohs3": "compliant", "reach": "compliant"})
    rep = analyze_text("MPN,Manufacturer\nINFER-1,Acme\n")
    line = rep["lines"][0]
    assert line["rohs2"] == "compliant" and line["rohs2_inferred"]


# ---------------------------------------------------------------- PDF datasheets

from pdfgen import make_pdf  # noqa: E402

from app import datasheet_ai  # noqa: E402

TI_PDF = make_pdf(
    [
        ["LM358B, LM2904B", "Industry-Standard Dual Operational Amplifiers", "1 Features", "- Supply 3 V to 36 V", "www.ti.com"],
        [
            "Orderable Device  Status  Package  Eco Plan",
            "LM358BIDR  ACTIVE  SOIC  RoHS & Green",
            "LM358BIPWR  ACTIVE  TSSOP  RoHS & Green",
            "RoHS: compliant with the current EU RoHS requirements for all 10 RoHS",
            "substances. REACH: no SVHC above 0.1% by weight.",
            "Copyright (c) 2023, Texas Instruments Incorporated",
        ],
    ],
    title="LM358B Dual Operational Amplifiers datasheet",
)
YAGEO_PDF = make_pdf([[
    "Chip Resistor Surface Mount RC Series 0603", "Example: RC0603FR-0710KL",
    "- RoHS compliant with exemption 7(c)-I",
    "- Contains lead (CAS 7439-92-1), an SVHC under REACH, above 0.1% w/w", "www.yageo.com",
]])


def extract_pdf(data: bytes, name: str, **params):
    return client.post("/api/datasheet/extract", files={"file": (name, data, "application/pdf")}, params=params)


def test_ti_datasheet(monkeypatch):
    monkeypatch.setattr(datasheet_ai, "available", lambda: False)
    r = extract_pdf(TI_PDF, "lm358b.pdf")
    assert r.status_code == 200, r.text
    d = r.json()
    f = d["fields"]
    assert d["method"] == "heuristic"
    assert f["mpn"] == "LM358B" and f["manufacturer"] == "Texas Instruments"
    assert "Operational Amplifiers" in f["description"]
    assert (f["rohs2"], f["rohs3"], f["reach"]) == ("compliant", "compliant", "compliant")
    assert "LM358BIDR" in [c["value"] for c in d["candidates"]["mpn"]]
    assert d["evidence"]["rohs3"]


def test_datasheet_exemption_and_svhc(monkeypatch):
    monkeypatch.setattr(datasheet_ai, "available", lambda: False)
    f = extract_pdf(YAGEO_PDF, "RC0603FR-0710KL.pdf").json()
    assert f["existing_id"]  # already in the demo database
    f = f["fields"]
    assert f["mpn"] == "RC0603FR-0710KL" and f["manufacturer"] == "Yageo"
    assert f["rohs2"] == "exemption" and f["rohs_exemptions"] == "7(c)-I"
    assert f["rohs3"] == "unknown"  # 2015/863 not mentioned
    assert f["reach"] == "svhc" and "7439-92-1" in f["svhc_list"]


def test_datasheet_without_compliance(monkeypatch):
    monkeypatch.setattr(datasheet_ai, "available", lambda: False)
    d = extract_pdf(make_pdf([["AW-2000X Precision Sensor Module", "RoHS-friendly packaging: Pb-free"]]), "s.pdf").json()
    assert d["fields"]["rohs2"] == "unknown"
    assert any("lead-free" in n for n in d["notes"])


def test_datasheet_negated_rohs_and_svhc_phrases(monkeypatch):
    monkeypatch.setattr(datasheet_ai, "available", lambda: False)

    def fields_for(line: str) -> dict:
        data = make_pdf([["LM358 Dual Operational Amplifier", "Texas Instruments www.ti.com", line]])
        r = extract_pdf(data, "x.pdf")
        assert r.status_code == 200, r.text
        return r.json()["fields"]

    assert fields_for("RoHS compliance: Not compliant")["rohs2"] == "non_compliant"
    for line in ("RoHS: Non-compliant", "RoHS status: Not compliant"):
        f = fields_for(line)
        assert f["rohs2"] == "non_compliant" and f["rohs3"] == "non_compliant", line
    assert fields_for("REACH: Not compliant")["reach"] == "non_compliant"
    assert fields_for("Contains SVHC: No")["reach"] == "compliant"
    assert fields_for("Pb-free, RoHS compliant, SVHC > 0.1%: none")["reach"] == "compliant"
    assert fields_for("RoHS 2011/65/EU compliant; 2015/863 not compliant")["rohs3"] == "non_compliant"

    f = fields_for("The device is not RoHS compliant with exemption 6(c).")
    assert f["rohs2"] == "non_compliant" and f["rohs_exemptions"] == ""


def test_datasheet_negation_stays_in_its_own_clause(monkeypatch):
    """A "no" or a "not compliant" about something else does not change the RoHS / SVHC reading."""
    monkeypatch.setattr(datasheet_ai, "available", lambda: False)

    def fields_for(*lines: str) -> dict:
        data = make_pdf([["LM358 Dual Operational Amplifier", "Texas Instruments www.ti.com", *lines]])
        r = extract_pdf(data, "x.pdf")
        assert r.status_code == 200, r.text
        return r.json()["fields"]

    # The N of a substance name is not "No": these are on the Candidate List
    for name in ("N,N-dimethylformamide", "N,N-dimethylacetamide", "N-methylacetamide"):
        assert fields_for(f"Contains SVHC: {name}")["reach"] == "svhc", name
    assert fields_for("Contains SVHC lead. Halogen: No")["reach"] == "svhc"
    assert fields_for("Contains SVHC (lead), conflict minerals: no")["reach"] == "svhc"
    # Another regulation, or another standard, negated after a RoHS directive
    assert fields_for("RoHS compliant to 2015/863, REACH not compliant")["rohs3"] == "compliant"
    assert fields_for("RoHS 2015/863 compliant", "REACH: not compliant")["rohs3"] == "compliant"
    f = fields_for("RoHS 2011/65/EU and 2015/863 compliant, UL 94 V-0 not compliant")
    assert (f["rohs2"], f["rohs3"]) == ("compliant", "compliant")
    # Both directives negated together
    f = fields_for("RoHS 2011/65/EU and 2015/863 not compliant")
    assert (f["rohs2"], f["rohs3"]) == ("non_compliant", "non_compliant")


def test_datasheet_invalid_file():
    assert extract_pdf(b"not a pdf", "x.pdf").status_code == 422


def test_datasheet_ai_unavailable(monkeypatch):
    monkeypatch.setattr(datasheet_ai, "available", lambda: False)
    assert extract_pdf(TI_PDF, "lm358b.pdf", method="ai").status_code == 400


def test_datasheet_ai_completed_by_heuristic(monkeypatch):
    def fake(data, name):
        return {
            "method": "ai", "model": "test",
            "fields": {"mpn": "LM358BIDR", "manufacturer": "", "description": "Dual op-amp", "rohs2": "compliant",
                       "rohs3": "compliant", "reach": "unknown", "rohs_exemptions": "", "svhc_list": "", "source": "x"},
            "candidates": {"mpn": [{"value": "LM358BIDR"}], "manufacturer": []},
            "evidence": {}, "notes": [], "warnings": [],
        }
    monkeypatch.setattr(datasheet_ai, "available", lambda: True)
    monkeypatch.setattr(datasheet_ai, "extract", fake)
    d = extract_pdf(TI_PDF, "lm358b.pdf").json()
    assert d["method"] == "ai"
    assert d["fields"]["mpn"] == "LM358BIDR"
    assert d["fields"]["manufacturer"] == "Texas Instruments"  # filled in by the heuristic


def test_datasheet_ai_error_falls_back(monkeypatch):
    def boom(data, name):
        raise datasheet_ai.AIExtractionError("quota")
    monkeypatch.setattr(datasheet_ai, "available", lambda: True)
    monkeypatch.setattr(datasheet_ai, "extract", boom)
    d = extract_pdf(TI_PDF, "lm358b.pdf").json()
    assert d["method"] == "heuristic" and any("quota" in w for w in d["warnings"])


# ---------------------------------------------------------------- ECCN and country of origin

import sqlite3  # noqa: E402


def test_eccn_and_country_normalisation():
    assert db.normalize_eccn("5a992.C") == "5A992.c"
    assert db.normalize_eccn("ear 99") == "EAR99"
    assert db.normalize_eccn("") == ""
    assert db.normalize_country("Malaysia") == "MY"
    assert db.normalize_country("Malaisie") == "MY"  # French name
    assert db.normalize_country("united states") == "US"
    assert db.normalize_country("tw") == "TW"
    for bad in ("5Z999", "ECCN"):
        with pytest.raises(db.ValidationError):
            db.normalize_eccn(bad)
    with pytest.raises(db.ValidationError):
        db.normalize_country("Atlantis")


def test_eccn_country_crud():
    r = client.post("/api/components", json={"mpn": "EXP-1", "manufacturer": "Acme", "eccn": "3a991.a.1", "country_of_origin": "Japan"})
    assert r.status_code == 201, r.text
    assert (r.json()["eccn"], r.json()["country_of_origin"]) == ("3A991.a.1", "JP")
    assert client.post("/api/components", json={"mpn": "EXP-2", "eccn": "wrong"}).status_code == 422
    client.delete(f"/api/components/{r.json()['id']}")


def test_import_eccn_country_columns():
    csv_text = "Part Number;Manufacturer;ECCN;Country of Origin\nIMP-ECCN-1;Acme;EAR99;Germany\nIMP-ECCN-2;Acme;5A002;Mars\n"
    with db.session() as conn:
        res = import_table(conn, csv_text.encode(), "base.csv")
        row = conn.execute("SELECT eccn, country_of_origin FROM components WHERE mpn = 'IMP-ECCN-1'").fetchone()
    assert res["created"] == 1 and res["error_count"] == 1  # "Mars" rejected
    assert tuple(row) == ("EAR99", "DE")


def test_existing_database_migration(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(db.SCHEMA.replace("    eccn              TEXT NOT NULL DEFAULT '',\n", "").replace(
        "    country_of_origin TEXT NOT NULL DEFAULT '',\n", ""))
    conn.execute("INSERT INTO components (mpn, mpn_norm, mpn_loose, updated_at) VALUES ('OLD1', 'OLD1', 'OLD1', 'x')")
    conn.commit()
    conn.close()
    with db.session(path) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(components)")}
        assert {"eccn", "country_of_origin"} <= cols
        assert conn.execute("SELECT mpn, eccn FROM components").fetchone()["mpn"] == "OLD1"


def test_french_status_values_migrated(tmp_path):
    # Databases created up to v1.1.0 store French statuses; they are converted when opened
    path = tmp_path / "v1.db"
    conn = sqlite3.connect(path)
    conn.executescript(db.SCHEMA)
    conn.execute("INSERT INTO components (mpn, mpn_norm, mpn_loose, rohs2, rohs3, reach, updated_at) "
                 "VALUES ('V1', 'V1', 'V1', 'conforme', 'non_conforme', 'inconnu', 'x')")
    conn.execute("INSERT INTO users (email, password_hash, created_at) VALUES ('a@example.com', 'x', 'x')")
    conn.execute("INSERT INTO bom_history (user_id, filename, file_data, summary, created_at, updated_at) VALUES "
                 "(1, 'b.csv', x'00', '{\"overall\": \"a_verifier\", \"rohs2\": \"conforme\"}', 'x', 'x')")
    conn.commit()
    conn.close()
    from app import history as history_mod

    with db.session(path) as conn:
        row = conn.execute("SELECT rohs2, rohs3, reach FROM components WHERE mpn = 'V1'").fetchone()
        assert tuple(row) == ("compliant", "non_compliant", "unknown")
        summary = history_mod.list_for(conn, 1)[0]["summary"]
        assert (summary["overall"], summary["rohs2"]) == ("needs_review", "compliant")


def test_analysis_export_summary():
    rep = analyze_text("MPN,Manufacturer\nDEMO-LEADED-DIP8,Example Corp\nDEMO-RELAY-12V,Example Corp\nNE555P,TI\n")
    ex = rep["summary"]["export"]
    assert ex["eccn_controlled"] == 1 and ex["eccn_ear99"] == 2 and ex["eccn_unknown"] == 0
    assert ex["countries"] == {"TW": 1, "CN": 1}
    line = next(l for l in rep["lines"] if l["bom_mpn"] == "DEMO-LEADED-DIP8")
    assert any("5A992.c" in n for n in line["notes"])


def test_datasheet_eccn_country(monkeypatch):
    monkeypatch.setattr(datasheet_ai, "available", lambda: False)
    pdf = make_pdf([["XYZ123A Sensor", "www.ti.com", "ECCN: EAR99", "Country of Origin: Malaysia"]])
    f = extract_pdf(pdf, "xyz123a.pdf").json()["fields"]
    assert (f["eccn"], f["country_of_origin"]) == ("EAR99", "MY")


# ---------------------------------------------------------------- manufacturers

def test_manufacturer_list():
    mfrs = {m["key"]: m for m in client.get("/api/manufacturers").json()}
    ti = mfrs["texas instruments"]
    assert ti["name"] == "Texas Instruments" and ti["website"] == "https://www.ti.com" and ti["country"] == "US"
    assert ti["stats"]["components"] >= 4
    assert mfrs["example"]["website"] == ""  # fictitious manufacturer: no known website


def test_manufacturer_page_groups_aliases():
    client.post("/api/components", json={"mpn": "ALIAS-TEST-1", "manufacturer": "TI"})
    d = client.get("/api/manufacturers/texas instruments").json()
    assert "ALIAS-TEST-1" in [c["mpn"] for c in d["components"]]
    assert "TI" in d["aliases"]
    assert all(c["manufacturer_key"] == "texas instruments" for c in d["components"])
    assert client.get("/api/manufacturers/nonexistent-xyz").status_code == 404


def test_edit_unknown_manufacturer_is_refused():
    before = len(client.get("/api/manufacturers").json())
    assert client.put("/api/manufacturers/zzznew", json={"name": "Zzz"}).status_code == 404
    assert client.put("/api/manufacturers/qqq", json={}).status_code == 404
    assert client.get("/api/manufacturers/zzznew").status_code == 404
    assert len(client.get("/api/manufacturers").json()) == before


def test_edit_manufacturer():
    r = client.put("/api/manufacturers/murata", json={"website": "example.com", "country": "France", "notes": "fictitious"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["website"], d["country"], d["notes"]) == ("https://example.com", "FR", "fictitious")
    assert not d["website_is_default"]
    assert client.put("/api/manufacturers/murata", json={"website": "not a website"}).status_code == 422
    # Emptied field: back to the known default value
    d = client.put("/api/manufacturers/murata", json={"website": ""}).json()
    assert d["website"] == "https://www.murata.com" and d["website_is_default"]


def test_edit_manufacturer_keeps_equivalent_counts():
    before = client.get("/api/manufacturers/ti").json()["components"]
    assert any(c["equivalents"] for c in before)
    after = client.put("/api/manufacturers/ti", json={"notes": "same counts"}).json()["components"]
    assert {c["id"]: c["equivalents"] for c in after} == {c["id"]: c["equivalents"] for c in before}


# ---------------------------------------------------------------- equivalents and replacements

from app import alternates  # noqa: E402


def comp_id(mpn: str) -> int:
    return client.get("/api/components", params={"q": mpn}).json()["items"][0]["id"]


def test_attribute_extraction():
    a = alternates.extract("Ceramic capacitor 10 µF 25 V X5R 0805")
    assert (a.category, a.package, a.dielectric) == ("capacitor", "0805", "X5R")
    assert a.primary() == pytest.approx(10e-6) and a.max("V") == 25
    m = alternates.extract("MOSFET N-channel 50 V 220 mA, SOT-23")
    assert (m.category, m.channel, m.package) == ("mosfet", "N", "SOT23")
    # Descriptions written in French are understood too
    f = alternates.extract("Condensateur céramique 10 µF 25 V X5R 0805")
    assert (f.category, f.dielectric) == ("capacitor", "X5R")


def test_equivalents_same_value_other_manufacturer():
    alts = client.get(f"/api/components/{comp_id('RC0603FR-0710KL')}/alternatives").json()["alternatives"]
    mpns = [a["component"]["mpn"] for a in alts]
    assert "CRCW060310K0FKEA" in mpns            # same value, same package, other manufacturer
    assert "RC0805FR-07100RL" not in mpns        # same manufacturer and other value


def test_no_automatic_suggestion_for_mcus():
    alts = client.get(f"/api/components/{comp_id('STM32F103C8T6')}/alternatives").json()["alternatives"]
    assert alts == []


def test_compliant_equivalent_for_non_compliant_component():
    alts = client.get(f"/api/components/{comp_id('DEMO-LEADED-DIP8')}/alternatives").json()["alternatives"]
    lm = next(a for a in alts if a["component"]["mpn"] == "LM358DR")
    assert lm["compliant"] and any("package" in d for d in lm["differences"])


def test_alternatives_for_line_not_in_database():
    r = client.get("/api/alternatives", params={"mpn": "XYZ-10K", "manufacturer": "Acme", "description": "Resistor 10 kΩ 1 % 0603"}).json()
    assert {"RC0603FR-0710KL", "CRCW060310K0FKEA"} <= {a["component"]["mpn"] for a in r["alternatives"]}


def test_confirm_equivalence():
    a, b = comp_id("NE555P"), comp_id("L7805CV")
    assert client.post(f"/api/components/{a}/equivalents", json={"other_id": b}).status_code == 204
    alts = client.get(f"/api/components/{b}/alternatives").json()["alternatives"]
    assert alts[0]["component"]["id"] == a and alts[0]["confirmed"]  # symmetric and first
    assert client.delete(f"/api/components/{a}/equivalents/{b}").status_code == 204
    assert all(x["component"]["id"] != a for x in client.get(f"/api/components/{b}/alternatives").json()["alternatives"])
    assert client.post(f"/api/components/{a}/equivalents", json={"other_id": a}).status_code == 422


def test_component_id_beyond_64_bits_is_not_found():
    big = 99999999999999999999
    for path in ("", "/sheet", "/alternatives"):
        assert client.get(f"/api/components/{big}{path}").status_code == 404
    assert client.put(f"/api/components/{big}", json={"mpn": "a", "manufacturer": "b"}).status_code == 404
    assert client.delete(f"/api/components/{big}").status_code == 404
    a = comp_id("NE555P")
    assert client.post(f"/api/components/{a}/equivalents", json={"other_id": big}).status_code == 422
    assert client.delete(f"/api/components/{a}/equivalents/{big}").status_code == 204


def test_component_list_offset_beyond_64_bits_is_rejected_not_a_server_error():
    assert client.get("/api/components?offset=99999999999999999999").status_code == 422
    r = client.get("/api/components?offset=9223372036854775807")
    assert r.status_code == 200 and r.json()["items"] == []


BOM_SWAP = "Designator;Manufacturer;MPN\nU1;Example Corp;DEMO-LEADED-DIP8\nR1;Yageo;RC0603FR-0710KL\n"


def test_replacement_in_the_bom():
    lm = comp_id("LM358DR")
    rep = analyze_text(BOM_SWAP, substitutions=json.dumps({"2": lm}))
    line = rep["lines"][0]
    assert line["bom_mpn"] == "LM358DR" and line["original_mpn"] == "DEMO-LEADED-DIP8"
    assert line["rohs3"] == "compliant" and rep["summary"]["substituted"] == 1
    assert rep["summary"]["rohs3"]["verdict"] != "non_compliant"


def test_modified_bom_note_column_name_is_unique():
    lm = comp_id("LM358DR")
    bom = "Ref;MPN;Manufacturer;Qty;Replaces\nR1;DEMO-LEADED-DIP8;Example Corp;2;old note\n"
    r = client.post("/api/analyze?format=bom", files={"file": ("c.csv", bom.encode())},
                    data={"substitutions": json.dumps({"2": lm})})
    lines = r.content.decode("utf-8-sig").splitlines()
    assert lines[0] == "Ref;MPN;Manufacturer;Qty;Replaces;Replaces (2)"
    assert lines[1].startswith("R1;LM358DR;") and ";old note;DEMO-LEADED-DIP8" in lines[1]


def test_modified_bom_export():
    lm = comp_id("LM358DR")
    r = client.post("/api/analyze?format=bom", files={"file": ("b.csv", BOM_SWAP.encode())},
                    data={"substitutions": json.dumps({"2": lm})})
    lines = r.content.decode("utf-8-sig").splitlines()
    assert lines[0].endswith(";Replaces")
    assert lines[1] == "U1;Texas Instruments;LM358DR;DEMO-LEADED-DIP8 (Example Corp)"
    assert lines[2] == "R1;Yageo;RC0603FR-0710KL;"


def test_modified_bom_export_replaces_the_description():
    ne = comp_id("NE555P")
    bom = "MPN;Manufacturer;Description\nCC0603KRX7R9BB104;Yageo;Capacitor 100 nF\n"
    r = client.post("/api/analyze?format=bom", files={"file": ("b.csv", bom.encode())},
                    data={"substitutions": json.dumps({"2": ne})})
    lines = r.content.decode("utf-8-sig").splitlines()
    assert lines[1] == "NE555P;Texas Instruments;Single bipolar timer, DIP-8;CC0603KRX7R9BB104 (Yageo)"


def test_modified_bom_keeps_signed_cells_of_the_original():
    bom = "Ref;MPN;Manufacturer;Qty;Value\nR1;AO3400A;AOS;1;-5V\nR2;LM358DR;TI;2;+3.3V\n"
    r = client.post("/api/analyze?format=bom", files={"file": ("c.csv", bom.encode())},
                    data={"substitutions": json.dumps({"2": comp_id("NE555P")})})
    lines = r.content.decode("utf-8-sig").splitlines()
    assert lines[1].startswith("R1;NE555P;Texas Instruments;1;-5V;")
    assert lines[2] == "R2;LM358DR;TI;2;+3.3V;"


def test_invalid_replacement():
    r = client.post("/api/analyze", files={"file": ("b.csv", BOM_SWAP.encode())}, data={"substitutions": '{"99": 1}'})
    assert r.status_code == 422
    for bad in ('{"1": 1e999}', '{"2": Infinity}'):  # infinite numbers: 400, not a server error
        r = client.post("/api/analyze", files={"file": ("b.csv", BOM_SWAP.encode())}, data={"substitutions": bad})
        assert r.status_code == 400
    r = client.post("/api/analyze", files={"file": ("b.csv", BOM_SWAP.encode())}, data={"substitutions": "not json"})
    assert r.status_code == 400


# ---------------------------------------------------------------- ECCN codes

from app import eccn as eccn_mod  # noqa: E402


def test_eccn_blank_code_is_rejected():
    for blank in ("%20", "%20%20"):
        r = client.get("/api/eccn/" + blank)
        assert r.status_code == 422, blank
    assert client.get("/api/eccn/EAR99").status_code == 200


def test_eccn_explanation_keeps_us_acronym():
    assert "controlled for: US unilateral controls (9xx)." in eccn_mod.describe("3A991.a.2")["explanation"]
    assert "controlled for: national security" in eccn_mod.describe("3A001")["explanation"]


def test_eccn_breakdown():
    d = eccn_mod.describe("5A992.c")
    labels = {p["label"]: p for p in d["parts"]}
    assert labels["Category"]["code"] == "5" and "Telecommunications" in labels["Category"]["name"]
    assert labels["Product group"]["code"] == "A"
    assert "unilateral" in labels["Reason for control"]["name"]
    assert labels["Sub-paragraph"]["code"] == ".c"
    assert d["official_heading"].startswith("Equipment not controlled by 5A002")
    assert d["links"][0]["url"].startswith("https://www.ecfr.gov/") and "part-774" in d["links"][0]["url"]
    assert "Wassenaar" in eccn_mod.describe("3A001")["parts"][2]["name"]


def test_ear99():
    d = eccn_mod.describe("EAR99")
    assert not d["controlled"] and "section-734.3" in d["links"][0]["url"]


def test_eccn_api():
    codes = {e["code"]: e for e in client.get("/api/eccn").json()["codes"]}
    assert codes["5A992.c"]["controlled"] and codes["5A992.c"]["components"] >= 1
    assert all(m["key"] and m["name"] for m in codes["5A992.c"]["manufacturer_links"])
    d = client.get("/api/eccn/5a992.C").json()       # normalised code
    assert d["code"] == "5A992.c" and "DEMO-LEADED-DIP8" in [c["mpn"] for c in d["components"]]
    assert sum(m["count"] for m in d["manufacturer_links"]) == len(d["components"])
    assert client.get("/api/eccn/not-a-code").status_code == 422
    r = client.put("/api/eccn/5A992.c", json={"title": "Mass-market encryption", "notes": "ENC"})
    assert r.status_code == 200 and r.json()["title"] == "Mass-market encryption"


# ---------------------------------------------------------------- accounts and history

import uuid  # noqa: E402

from app import auth as auth_mod  # noqa: E402
from app import history as history_mod  # noqa: E402


def new_client_with_account(password="password123"):
    c = TestClient(app)
    email = f"user-{uuid.uuid4().hex[:8]}@example.com"
    r = c.post("/api/auth/register", json={"email": email, "password": password, "name": "Tester"})
    assert r.status_code == 201, r.text
    return c, email


def test_password_hashing():
    h = auth_mod.hash_password("secret-123")
    assert h.startswith("scrypt$") and "secret-123" not in h
    assert auth_mod.verify_password("secret-123", h) and not auth_mod.verify_password("other", h)


def test_register_login_logout():
    c, email = new_client_with_account()
    assert c.get("/api/auth/me").json()["email"] == email          # signed in after registering
    assert c.post("/api/auth/logout").status_code == 204
    assert c.get("/api/auth/me").json() is None
    assert c.post("/api/auth/login", json={"email": email.upper(), "password": "wrong-password"}).status_code == 401
    r = c.post("/api/auth/login", json={"email": email.upper(), "password": "password123"})
    assert r.status_code == 200 and c.get("/api/auth/me").json()["email"] == email
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie


def test_lone_surrogate_in_sign_up_is_refused_not_a_500():
    c = TestClient(app, raise_server_exceptions=False)
    head = {"content-type": "application/json"}
    r = c.post("/api/auth/register", content='{"email":"a@example.test","password":"\\ud800xxxxxxxx"}', headers=head)
    assert r.status_code == 422 and "password" in r.json()["detail"]
    r = c.post("/api/auth/register", content='{"email":"\\ud800@example.test","password":"xxxxxxxxxx"}', headers=head)
    assert r.status_code == 422
    with db.session() as conn:
        with pytest.raises(db.ValidationError):
            auth_mod._set_password_hash(conn, 1, "\ud800xxxxxxxx")


def test_lone_surrogate_and_control_characters_in_a_component_are_refused():
    c = TestClient(app, raise_server_exceptions=False)
    head = {"content-type": "application/json"}
    for body in ('{"mpn":"\\ud800"}', '{"mpn":"OK-1","description":"a\\ud800b"}'):
        assert c.post("/api/components", content=body, headers=head).status_code == 422, body
    r = c.post("/api/components", content='{"mpn":"A\\u0000B"}', headers=head)
    assert r.status_code == 422 and "Invalid characters" in r.json()["detail"]
    assert c.post("/api/components", content='{"mpn":"TAB-OK","description":"a\\tb\\nc"}', headers=head).status_code == 201
    from app.importer import plan_row
    with db.session() as conn:
        assert plan_row(conn, {"mpn": "A\x00B"})["action"] == "error"
        assert plan_row(conn, {"mpn": "A\ud800B"})["action"] == "error"


def test_invalid_registration():
    c, email = new_client_with_account()
    assert TestClient(app).post("/api/auth/register", json={"email": email, "password": "password123"}).status_code == 409
    assert TestClient(app).post("/api/auth/register", json={"email": "not-an-email", "password": "password123"}).status_code == 422
    assert TestClient(app).post("/api/auth/register", json={"email": "short@example.com", "password": "short"}).status_code == 422


def test_login_throttling():
    _, email = new_client_with_account()
    c = TestClient(app)
    for _ in range(5):
        assert c.post("/api/auth/login", json={"email": email, "password": "wrong"}).status_code == 401
    assert c.post("/api/auth/login", json={"email": email, "password": "password123"}).status_code == 429


def test_failed_sign_ins_limited_per_client():
    """One password tried against many accounts from the same client is slowed down too, and addresses that
    were only checked are not kept in memory."""
    c, spray = TestClient(app), [f"spray-{i}-{uuid.uuid4().hex[:6]}@example.com" for i in range(12)]
    for email in spray[:10]:
        assert c.post("/api/auth/login", json={"email": email, "password": "Summer2026!"}).status_code == 401
    assert c.post("/api/auth/login", json={"email": spray[10], "password": "Summer2026!"}).status_code == 429
    _, mine = new_client_with_account()
    # Blocked for this client, even with a right password (signing in would otherwise reset the count)...
    assert c.post("/api/auth/login", json={"email": mine, "password": "password123"}).status_code == 429
    # ...but not for other clients
    other = TestClient(app, client=("198.51.100.20", 50000))
    assert other.post("/api/auth/login", json={"email": mine, "password": "password123"}).status_code == 200
    assert other.post("/api/auth/login", json={"email": spray[11], "password": "Summer2026!"}).status_code == 401
    from app import main
    assert set(main._failures_by_email.events) == set(spray[:10]) | {spray[11]}

    limit = main.RateLimit(1, 0.0)  # every event is already outside the window
    limit.PRUNE_AT = 3
    for key in "abcd":
        limit.add(key)
    assert list(limit.events) == ["d"]  # stale keys dropped once there are many


# ---------------------------------------------------------------- sign-up confirmed by e-mail, captcha

import re  # noqa: E402
import urllib.error  # noqa: E402
import urllib.parse  # noqa: E402

from app import captcha as captcha_mod  # noqa: E402
from app import mailer as mailer_mod  # noqa: E402
from app import main as main_mod  # noqa: E402

SIGNUP_ENV = ("RRC_MAIL_LOG", "RRC_BREVO_API_KEY", "RRC_MAIL_FROM", "RRC_PUBLIC_URL", "RENDER_EXTERNAL_URL",
              "RRC_TURNSTILE_SITE_KEY", "RRC_TURNSTILE_SECRET_KEY", "RRC_ADMIN_EMAIL", "RRC_DAILY_ADDITIONS")
# Cloudflare's documented test keys and the token their widget produces
TS_SITE, TS_SECRET, TS_TOKEN = "1x00000000000000000000AA", "1x0000000000000000000000000000000AA", "XXXX.DUMMY.TOKEN.XXXX"


@pytest.fixture(autouse=True)
def fresh_limits(monkeypatch):
    """Every test starts with empty sign-up and sign-in limits: all test clients share one address."""
    for name in ("_signups_by_client", "_failures_by_client", "_failures_by_email"):
        old = getattr(main_mod, name)
        monkeypatch.setattr(main_mod, name, main_mod.RateLimit(old.limit, old.window))


@pytest.fixture
def clean_signup_env(monkeypatch):
    for key in SIGNUP_ENV:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def mailbox(clean_signup_env, monkeypatch):
    """Sign-up confirmed by e-mail; the messages are captured instead of being sent."""
    sent = []
    monkeypatch.setenv("RRC_MAIL_LOG", "1")
    monkeypatch.setattr(mailer_mod, "send", lambda to, subject, html: sent.append({"to": to, "subject": subject, "html": html}))
    return sent


def link_token(mail) -> str:
    return re.search(r"#confirm/([\w-]+)", mail["html"]).group(1)


def new_email() -> str:
    return f"new-{uuid.uuid4().hex[:8]}@example.com"


def test_auth_routes_refuse_oversized_fields():
    c = TestClient(app)
    ok = {"email": "a@example.test", "password": "password123"}
    cases = [
        ("/api/auth/register", {**ok, "email": "x" * 100000 + "@example.test"}),
        ("/api/auth/register", {**ok, "password": "a" * 1001}),
        ("/api/auth/login", {**ok, "email": "x" * 255}),
        ("/api/auth/login", {**ok, "password": "a" * 1001}),
        ("/api/auth/confirm", {"token": "t" * 201, "password": "password123"}),
        ("/api/auth/password-reset/request", {"email": "x" * 255}),
        ("/api/auth/password-reset", {"token": "t" * 201, "password": "password123"}),
    ]
    for url, body in cases:
        assert c.post(url, json=body).status_code == 422, url


def test_signup_settings_default(clean_signup_env):
    cfg = client.get("/api/auth/config").json()
    assert cfg["email_confirmation"] is False and cfg["captcha_site_key"] is None and cfg["edit_requests"] is False


def test_signup_confirmed_by_email(mailbox):
    c, email = TestClient(app), new_email()
    r = c.post("/api/auth/register", json={"email": email.upper(), "password": "password123", "name": "Ann <b>Spam</b>"})
    assert r.status_code == 202 and r.json() == {"pending": True, "email": email, "hours": 24}
    assert "set-cookie" not in r.headers and c.get("/api/auth/me").json() is None
    [mail] = mailbox
    token = link_token(mail)
    assert mail["to"] == email and "Spam" not in mail["html"]             # the typed name never reaches the e-mail
    assert mail["html"].count(f"http://testserver/#confirm/{token}") == 2  # link + address to copy

    # No sign-in before confirmation; a clear message when the password is the one of the sign-up
    assert c.post("/api/auth/login", json={"email": email, "password": "password123"}).status_code == 403
    assert c.post("/api/auth/login", json={"email": email, "password": "another-pass"}).status_code == 401

    assert c.post("/api/auth/confirm", json={"token": token, "password": "another-pass"}).status_code == 400
    r = c.post("/api/auth/confirm", json={"token": token, "password": "password123"})
    assert r.status_code == 200 and r.json()["name"] == "Ann <b>Spam</b>"
    assert c.get("/api/auth/me").json()["email"] == email

    # The link works once
    assert TestClient(app).post("/api/auth/confirm", json={"token": token, "password": "password123"}).status_code == 400


def test_signup_does_not_reveal_existing_accounts(mailbox):
    """Same answer for an address that has an account and for a new one: only the owner of the mailbox learns
    which it is, from the e-mail."""
    existing = new_email()
    with db.session() as conn:
        auth_mod.create_user(conn, existing, "owner-password")
    answers = [TestClient(app).post("/api/auth/register", json={"email": e, "password": "password123"})
               for e in (existing.upper(), new_email())]
    assert [r.status_code for r in answers] == [202, 202]
    assert answers[0].json() == {"pending": True, "email": existing, "hours": 24}
    told, confirm = mailbox
    assert told["to"] == existing and "already has an account" in told["html"] and "#confirm/" not in told["html"]
    assert "http://testserver/" in told["html"] and "#confirm/" in confirm["html"]
    # Signing in afterwards does not tell them apart either
    for email in (existing, confirm["to"]):
        assert TestClient(app).post("/api/auth/login", json={"email": email, "password": "password123"}).status_code == 403
    # The owner's account is untouched
    assert TestClient(app).post("/api/auth/login", json={"email": existing, "password": "owner-password"}).status_code == 200
    # Nor does the limit per address: 3 e-mails, then the same refusal
    for email in (existing, confirm["to"]):
        for _ in range(2):
            assert TestClient(app).post("/api/auth/register", json={"email": email, "password": "password123"}).status_code == 202
        r = TestClient(app).post("/api/auth/register", json={"email": email, "password": "password123"})
        assert r.status_code == 429 and "mailbox" in r.json()["detail"]


def test_signup_cannot_be_taken_over(mailbox):
    """Someone who signs up first with another person's address never gets the account."""
    email = new_email()
    assert TestClient(app).post("/api/auth/register", json={"email": email, "password": "attacker-pass"}).status_code == 202
    assert TestClient(app).post("/api/auth/register", json={"email": email, "password": "owner-password"}).status_code == 202
    attacker_link, owner_link = (link_token(m) for m in mailbox)

    owner = TestClient(app)
    # The owner opens the wrong e-mail first: their password does not match that attempt
    assert owner.post("/api/auth/confirm", json={"token": attacker_link, "password": "owner-password"}).status_code == 400
    assert owner.post("/api/auth/confirm", json={"token": owner_link, "password": "owner-password"}).status_code == 200
    # The other attempts are dropped: the attacker's password opens nothing
    assert TestClient(app).post("/api/auth/confirm", json={"token": attacker_link, "password": "attacker-pass"}).status_code == 400
    assert TestClient(app).post("/api/auth/login", json={"email": email, "password": "attacker-pass"}).status_code == 401


def test_signup_link_expiry_and_limit_per_address(mailbox):
    email = new_email()
    for _ in range(3):
        assert TestClient(app).post("/api/auth/register", json={"email": email, "password": "password123"}).status_code == 202
    r = TestClient(app).post("/api/auth/register", json={"email": email, "password": "password123"})
    assert r.status_code == 429 and "mailbox" in r.json()["detail"]

    with db.session() as conn:
        conn.execute("UPDATE signup_requests SET expires_at = '2000-01-01T00:00:00+00:00' WHERE email = ?", (email,))
    r = TestClient(app).post("/api/auth/confirm", json={"token": link_token(mailbox[0]), "password": "password123"})
    assert r.status_code == 400 and "expired" in r.json()["detail"]
    # Expired attempts no longer count
    assert TestClient(app).post("/api/auth/register", json={"email": email, "password": "password123"}).status_code == 202


def test_signup_limit_per_connection(mailbox):
    c = TestClient(app)
    for _ in range(10):
        assert c.post("/api/auth/register", json={"email": new_email(), "password": "password123"}).status_code == 202
    assert c.post("/api/auth/register", json={"email": new_email(), "password": "password123"}).status_code == 429


def test_signup_limit_ignores_forged_forwarded_for(mailbox, monkeypatch):
    """Render's proxy appends to the X-Forwarded-For sent by the visitor: its leftmost entry is forged at will.
    The limit is keyed on the address Cloudflare gives (RRC_CLIENT_IP_HEADER) or, without it, on the rightmost
    hop that is not one of Render's internal proxies, with the uvicorn settings of render.yaml."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    config = (ROOT / "render.yaml").read_text(encoding="utf-8")
    trusted = re.search(r'key: FORWARDED_ALLOW_IPS\s+value: "([^"]+)"', config).group(1)
    assert trusted != "*" and re.search(r"key: RRC_CLIENT_IP_HEADER\s+value: CF-Connecting-IP$", config, re.MULTILINE)
    # The application behind uvicorn as on Render, reached through an internal proxy (private address)
    behind_render = TestClient(ProxyHeadersMiddleware(app, trusted_hosts=trusted), client=("10.17.0.4", 41000))

    def sign_up(forged, visitor="198.51.100.7", cloudflare=None):
        headers = {"X-Forwarded-For": f"{forged}, {visitor}, 172.71.0.9, 10.17.3.2", "X-Forwarded-Proto": "https"}
        if cloudflare:
            headers["CF-Connecting-IP"] = cloudflare
        return behind_render.post("/api/auth/register", json={"email": new_email(), "password": "password123"},
                                  headers=headers).status_code

    for i in range(10):
        assert sign_up(f"203.0.113.{i}") == 202
    assert sign_up("203.0.113.99") == 429   # a new forged value does not give a fresh limit

    monkeypatch.setenv("RRC_CLIENT_IP_HEADER", "CF-Connecting-IP")
    for i in range(10):
        assert sign_up(f"203.0.113.{i}", cloudflare="198.51.100.7") == 202
    assert sign_up("203.0.113.99", cloudflare="198.51.100.7") == 429
    assert sign_up("203.0.113.99", visitor="198.51.100.8", cloudflare="198.51.100.8") == 202  # another visitor

    # HTTPS seen through the trusted proxy, or a public address in https: the session cookie is Secure
    monkeypatch.delenv("RRC_MAIL_LOG")
    r = behind_render.post("/api/auth/register", json={"email": new_email(), "password": "password123"},
                           headers={"X-Forwarded-For": "198.51.100.9, 10.17.3.2", "X-Forwarded-Proto": "https"})
    assert r.status_code == 201 and "secure" in r.headers["set-cookie"].lower()
    r = TestClient(app).post("/api/auth/register", json={"email": new_email(), "password": "password123"})
    assert r.status_code == 201 and "secure" not in r.headers["set-cookie"].lower()
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://rohs-checker.onrender.com")
    r = TestClient(app).post("/api/auth/register", json={"email": new_email(), "password": "password123"})
    assert r.status_code == 201 and "secure" in r.headers["set-cookie"].lower()


def test_signup_email_not_sent(mailbox, monkeypatch):
    def fail(*_):
        raise mailer_mod.MailError("Brevo HTTP 401")
    monkeypatch.setattr(mailer_mod, "send", fail)
    email = new_email()
    assert TestClient(app).post("/api/auth/register", json={"email": email, "password": "password123"}).status_code == 502
    with db.session() as conn:  # the attempt is not kept
        assert conn.execute("SELECT COUNT(*) FROM signup_requests WHERE email = ?", (email,)).fetchone()[0] == 0


def test_signup_link_uses_public_address(mailbox, monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://rohs-checker.onrender.com")
    TestClient(app).post("/api/auth/register", json={"email": new_email(), "password": "password123"})
    monkeypatch.setenv("RRC_PUBLIC_URL", "https://bom.example.org/")
    TestClient(app).post("/api/auth/register", json={"email": new_email(), "password": "password123"})
    assert "https://rohs-checker.onrender.com/#confirm/" in mailbox[0]["html"]
    assert "https://bom.example.org/#confirm/" in mailbox[1]["html"]


def test_captcha_on_signup(clean_signup_env, monkeypatch):
    monkeypatch.setenv("RRC_TURNSTILE_SITE_KEY", TS_SITE)
    monkeypatch.setenv("RRC_TURNSTILE_SECRET_KEY", TS_SECRET)
    calls = []

    def fake_siteverify(req, timeout):  # Cloudflare's answer, as with its test keys
        fields = urllib.parse.parse_qs(req.data.decode())
        calls.append((req.full_url, fields))
        ok = fields["response"] == [TS_TOKEN]
        return io.BytesIO(json.dumps({"success": ok, "error-codes": [] if ok else ["invalid-input-response"]}).encode())
    monkeypatch.setattr(captcha_mod.urllib.request, "urlopen", fake_siteverify)

    assert client.get("/api/auth/config").json()["captcha_site_key"] == TS_SITE
    body = {"email": new_email(), "password": "password123"}
    assert TestClient(app).post("/api/auth/register", json=body).status_code == 400            # no token: Cloudflare not called
    assert calls == []
    assert TestClient(app).post("/api/auth/register", json=body | {"captcha": "forged"}).status_code == 400
    c = TestClient(app)
    assert c.post("/api/auth/register", json=body | {"captcha": TS_TOKEN}).status_code == 201
    assert c.get("/api/auth/me").json()["email"] == body["email"]
    url, fields = calls[-1]
    assert url == captcha_mod.SITEVERIFY_URL and fields["secret"] == [TS_SECRET] and fields["remoteip"] == ["testclient"]


def test_brevo_request(clean_signup_env, monkeypatch):
    monkeypatch.setenv("RRC_BREVO_API_KEY", "xkeysib-test")
    monkeypatch.setenv("RRC_MAIL_FROM", "sender@example.org")
    requests = []

    def fake_brevo(req, timeout):
        requests.append(req)
        return io.BytesIO(b'{"messageId": "<1@relay>"}')
    monkeypatch.setattr(mailer_mod.urllib.request, "urlopen", fake_brevo)
    assert mailer_mod.available()
    mailer_mod.send("to@example.com", "Subject", "<p>Hello</p>")
    [req] = requests
    assert req.full_url == "https://api.brevo.com/v3/smtp/email" and req.get_method() == "POST"
    assert req.get_header("Api-key") == "xkeysib-test" and req.get_header("Content-type") == "application/json"
    assert json.loads(req.data) == {"sender": {"name": "RoHS / REACH Checker", "email": "sender@example.org"},
                                    "to": [{"email": "to@example.com"}], "subject": "Subject", "htmlContent": "<p>Hello</p>"}

    def refused(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", None, io.BytesIO(b'{"code": "unauthorized"}'))
    monkeypatch.setattr(mailer_mod.urllib.request, "urlopen", refused)
    with pytest.raises(mailer_mod.MailError):
        mailer_mod.send("to@example.com", "Subject", "<p>Hello</p>")


# ---------------------------------------------------------------- edit access, approved by the administrator

from app import editors as editors_mod  # noqa: E402

ADMIN = "admin@example.org"


@pytest.fixture
def protected(mailbox, monkeypatch):
    """Database changes reserved for approved accounts; e-mails captured in the mailbox."""
    monkeypatch.delenv("RRC_OPEN_EDITING", raising=False)
    monkeypatch.setenv("RRC_ADMIN_EMAIL", ADMIN)
    return mailbox


def signed_in(email=None, password="password123"):
    email = email or new_email()
    with db.session() as conn:
        if not conn.execute("SELECT 1 FROM users WHERE email = ?", (auth_mod.normalize_email(email),)).fetchone():
            auth_mod.create_user(conn, email, password)
    c = TestClient(app)
    assert c.post("/api/auth/login", json={"email": email, "password": password}).status_code == 200
    return c, email


def review_token(mail) -> str:
    return re.search(r"#review/([\w-]+)", mail["html"]).group(1)


def test_database_changes_need_an_approved_account(protected):
    anonymous = TestClient(app)
    assert anonymous.post("/api/components", json={"mpn": "EDIT-ANON"}).status_code == 401
    assert anonymous.put("/api/exemptions/7(c)-I", json={"notes": "x"}).status_code == 401
    assert anonymous.get("/api/components?q=NE555P").status_code == 200       # browsing stays open
    assert analyze_text("MPN,Manufacturer\nNE555P,TI\n")["summary"]["found"] == 1

    c, _ = signed_in()
    r = c.post("/api/components", json={"mpn": "EDIT-USER"})
    assert r.status_code == 403 and "request edit access" in r.json()["detail"]
    me = c.get("/api/auth/me").json()
    assert me["can_edit"] is False and me["edit_access"] == "" and me["is_admin"] is False
    assert c.get("/api/auth/config").json()["edit_requests"] is True


def test_edit_access_request_and_approval(protected):
    c, email = signed_in()
    r = c.post("/api/edit-access/request")
    assert r.status_code == 200 and r.json()["edit_access"] == "pending"
    [mail] = protected
    token = review_token(mail)
    assert mail["to"] == ADMIN and email in mail["html"] and f"http://testserver/#review/{token}" in mail["html"]
    assert c.post("/api/edit-access/request").status_code == 409                # one pending request at a time

    reviewer, _ = signed_in(ADMIN)  # the link together with the administrator's session
    assert reviewer.post("/api/edit-access/lookup", json={"token": "forged"}).status_code == 404
    assert reviewer.post("/api/edit-access/lookup", json={"token": token}).json()["email"] == email
    r = reviewer.post("/api/edit-access/review", json={"token": token, "approve": True})
    assert r.json() == {"email": email, "edit_access": "approved"}
    assert protected[-1]["to"] == email and "approved" in protected[-1]["html"]  # the user is told
    assert reviewer.post("/api/edit-access/review", json={"token": token, "approve": False}).status_code == 404

    me = c.get("/api/auth/me").json()
    assert me["can_edit"] is True and me["additions_left"] == 20
    created = c.post("/api/components", json={"mpn": "EDIT-APPROVED-1", "manufacturer": "Acme"})
    assert created.status_code == 201
    assert c.put(f"/api/components/{created.json()['id']}", json={"mpn": "EDIT-APPROVED-1", "manufacturer": "Acme",
                                                                   "description": "edited"}).status_code == 200
    r = c.delete(f"/api/components/{created.json()['id']}")
    assert r.status_code == 403 and "administrator" in r.json()["detail"]


def test_edit_access_refused(protected):
    c, email = signed_in()
    c.post("/api/edit-access/request")
    admin, _ = signed_in(ADMIN)
    assert admin.post("/api/edit-access/review", json={"token": review_token(protected[0]), "approve": False}).status_code == 200
    assert "not approved" in protected[-1]["html"]
    assert c.get("/api/auth/me").json()["edit_access"] == "refused"
    assert c.post("/api/components", json={"mpn": "EDIT-REFUSED"}).status_code == 403
    r = c.post("/api/edit-access/request")
    assert r.status_code == 409 and "tomorrow" in r.json()["detail"]
    with db.session() as conn:  # one request per day
        conn.execute("UPDATE users SET edit_requested_at = '2000-01-01T00:00:00+00:00' WHERE email = ?", (email,))
    assert c.post("/api/edit-access/request").status_code == 200


def test_edit_access_review_needs_the_administrator(protected):
    """The e-mailed link alone does not let anyone decide (forwarded e-mail, shared screen): the token only
    works together with the administrator's session, and nothing about the request is shown to anyone else."""
    c, email = signed_in()
    c.post("/api/edit-access/request")
    [mail] = protected
    token = review_token(mail)
    assert "sign in with your administrator account" in mail["html"]
    anonymous, other = TestClient(app), signed_in()[0]
    for who, status in ((anonymous, 401), (other, 403), (c, 403)):  # nor can the requester approve themself
        r = who.post("/api/edit-access/lookup", json={"token": token})
        assert r.status_code == status and email not in r.text
        r = who.post("/api/edit-access/review", json={"token": token, "approve": True})
        assert r.status_code == status and "administrator" in r.json()["detail"]
    me = c.get("/api/auth/me").json()
    assert me["can_edit"] is False and me["edit_access"] == "pending" and len(protected) == 1

    admin, _ = signed_in(ADMIN.upper())
    assert admin.post("/api/edit-access/lookup", json={"token": token}).json()["email"] == email
    assert admin.post("/api/edit-access/review", json={"token": token, "approve": True}).json()["edit_access"] == "approved"
    assert c.get("/api/auth/me").json()["can_edit"] is True


def test_administrator(protected):
    c, _ = signed_in(ADMIN.upper())
    me = c.get("/api/auth/me").json()
    assert me["is_admin"] is True and me["can_edit"] is True and me["additions_left"] is None
    assert c.post("/api/edit-access/request").status_code == 409
    comp = c.post("/api/components", json={"mpn": "EDIT-ADMIN-1", "manufacturer": "Acme"}).json()
    assert c.delete(f"/api/components/{comp['id']}").status_code == 204


def test_daily_limit_on_added_components(protected, monkeypatch):
    monkeypatch.setenv("RRC_DAILY_ADDITIONS", "3")
    c, email = signed_in()
    with db.session() as conn:
        assert editors_mod.set_access(conn, email, approved=True)        # as with "python cli.py approve"
    for i in range(3):
        assert c.post("/api/components", json={"mpn": f"LIMIT-{email}-{i}"}).status_code == 201
    r = c.post("/api/components", json={"mpn": f"LIMIT-{email}-3"})
    assert r.status_code == 429 and "Daily limit" in r.json()["detail"]
    assert c.get(f"/api/components?q=LIMIT-{email}-3").json()["total"] == 0  # nothing kept

    existing = c.get(f"/api/components?q=LIMIT-{email}-0").json()["items"][0]
    assert c.put(f"/api/components/{existing['id']}", json={"mpn": existing["mpn"], "description": "edit"}).status_code == 200

    csv = f"mpn,manufacturer\nLIMIT-{email}-A,Acme\nLIMIT-{email}-B,Acme\n".encode()
    r = c.post("/api/components/import", files={"file": ("new.csv", csv)})
    assert r.status_code == 429 and "you can add 0 more" in r.json()["detail"]
    assert c.get(f"/api/components?q=LIMIT-{email}-A").json()["total"] == 0  # the whole import is cancelled

    with db.session() as conn:  # additions older than 24 hours no longer count
        conn.execute("UPDATE additions SET created_at = '2000-01-01T00:00:00+00:00'")
    r = c.post("/api/components/import", files={"file": ("new.csv", csv)})
    assert r.status_code == 200 and r.json()["created"] == 2
    assert c.get("/api/auth/me").json()["additions_left"] == 1


def test_edit_access_requests_not_set_up(clean_signup_env, monkeypatch):
    monkeypatch.delenv("RRC_OPEN_EDITING", raising=False)
    c, _ = signed_in()
    assert c.post("/api/edit-access/request").status_code == 503
    assert c.post("/api/components", json={"mpn": "EDIT-NO-ADMIN"}).status_code == 403


def test_users_of_older_databases_get_edit_columns(tmp_path):
    path = tmp_path / "old.db"
    import sqlite3
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE, "
                "name TEXT NOT NULL DEFAULT '', password_hash TEXT NOT NULL, created_at TEXT NOT NULL)")
    old.execute("INSERT INTO users (email, password_hash, created_at) VALUES ('old@example.com', 'x', '2026-01-01')")
    old.commit()
    old.close()
    with db.session(path) as conn:
        row = conn.execute("SELECT * FROM users").fetchone()
        assert row["edit_access"] == "" and row["edit_token_hash"] is None


def test_history_saved_and_isolated():
    c, _ = new_client_with_account()
    bom = "MPN,Manufacturer\nNE555P,TI\nDEMO-LEADED-DIP8,Example Corp\n"
    r = c.post("/api/analyze", files={"file": ("my_board.csv", bom.encode())}, data={"save": "1"}).json()
    hid = r["history_id"]
    items = c.get("/api/history").json()
    assert [i["filename"] for i in items] == ["my_board.csv"] and items[0]["summary"]["overall"] == "non_compliant"
    assert c.get(f"/api/history/{hid}/file").content == bom.encode()

    # The same entry is updated (replacement) rather than a new one created
    lm = comp_id("LM358DR")
    r2 = c.post("/api/analyze", files={"file": ("my_board.csv", bom.encode())},
                data={"history_id": str(hid), "substitutions": json.dumps({"3": lm})}).json()
    assert r2["history_id"] == hid
    items = c.get("/api/history").json()
    assert len(items) == 1 and items[0]["substitutions"] == {"3": lm} and items[0]["summary"]["substituted"] == 1

    # Another user does not see this BOM
    other, _ = new_client_with_account()
    assert other.get("/api/history").json() == []
    assert other.get(f"/api/history/{hid}/file").status_code == 404
    assert other.delete(f"/api/history/{hid}").status_code == 404

    assert c.delete(f"/api/history/{hid}").status_code == 204
    assert c.get("/api/history").json() == []


def test_history_without_sign_in():
    anon = TestClient(app)
    r = anon.post("/api/analyze", files={"file": ("b.csv", b"MPN\nNE555P\n")}, data={"save": "1"}).json()
    assert "history_id" not in r
    assert anon.get("/api/history").status_code == 401


def test_history_limit():
    c, _ = new_client_with_account()
    for i in range(history_mod.MAX_PER_USER + 3):
        c.post("/api/analyze", files={"file": (f"bom{i}.csv", b"MPN\nNE555P\n")}, data={"save": "1"})
    items = c.get("/api/history").json()
    assert len(items) == history_mod.MAX_PER_USER
    assert items[0]["filename"] == f"bom{history_mod.MAX_PER_USER + 2}.csv"   # most recent first


# ---------------------------------------------------------------- RoHS exemptions

from app import exemptions as ex_mod  # noqa: E402


def test_exemption_code_normalisation():
    assert ex_mod.normalize_key("7(c)-I") == ex_mod.normalize_key("7 c)-I") == ex_mod.normalize_key("7c-I") == "7C-I"
    assert ex_mod.normalize_key("Annex IV 37") == ex_mod.normalize_key("Annexe IV 37") == ex_mod.normalize_key("IV-37") == "IV-37"
    assert ex_mod.split_codes("7(a), 7(c)-I; 6(c)") == ["7(a)", "7(c)-I", "6(c)"]


def test_official_exemption_text():
    d = ex_mod.describe("7(c)-I")
    assert d["found"] and d["annex"] == "III" and d["code"] == "7(c)-I"
    assert "lead in a glass" in d["description"] and d["substances"] == ["lead"]
    assert d["dates"] and all(len(x) == 10 for x in d["dates"])
    assert d["links"][0]["url"].startswith("https://eur-lex.europa.eu/legal-content/EN/")
    assert not ex_mod.describe("99z")["found"]
    assert ex_mod.describe("IV-1")["annex"] == "IV"


def test_expiry_status(monkeypatch):
    assert ex_mod._status([])["kind"] == "no_date"
    assert ex_mod._status(["2000-01-01"])["kind"] == "expired"
    assert ex_mod._status(["2999-01-01"])["kind"] == "in_force"


def test_exemptions_api():
    rows = {e["key"]: e for e in client.get("/api/exemptions").json()["exemptions"]}
    assert rows["7C-I"]["components"] >= 2 and "Yageo" in rows["7C-I"]["manufacturers"]
    # Link to the manufacturer's page
    assert any(m["key"] == "yageo" and m["name"] == "Yageo" for m in rows["7C-I"]["manufacturer_links"])
    d = client.get("/api/exemptions/7(c)-I").json()
    assert "RC0603FR-0710KL" in [c["mpn"] for c in d["components"]]
    yageo = next(m for m in d["manufacturer_links"] if m["key"] == "yageo")
    assert yageo["name"] == "Yageo" and yageo["count"] >= 1
    r = client.put("/api/exemptions/7(c)-I", json={"notes": "Renewal requested by the manufacturer"})
    assert r.status_code == 200 and r.json()["notes"].startswith("Renewal")


def test_duplicate_normalized_exemptions_are_counted_and_noted_once():
    response = client.post("/api/components", json={
        "mpn": "DUP-EXEMPT-1",
        "manufacturer": "TestCo",
        "rohs2": "exemption",
        "rohs3": "exemption",
        "reach": "compliant",
        "rohs_exemptions": "7(c)-I, 7c-I",
    })
    assert response.status_code == 201, response.text

    detail = client.get("/api/exemptions/7(c)-I").json()
    matches = [component for component in detail["components"] if component["mpn"] == "DUP-EXEMPT-1"]
    assert len(matches) == 1
    assert detail["manufacturers"]["TestCo"] == 1

    line = analyze_text("MPN,Manufacturer\nDUP-EXEMPT-1,TestCo\n")["lines"][0]
    assert sum(note.startswith("RoHS exemption") for note in line["notes"]) == 1


# ------------------------------------------------------------------ manual column mapping (#15)

UNUSUAL_BOM = (
    "Sensor board bill of materials;;\n"
    "Revision B;;\n"
    "Supplier item code;Company;Designation\n"
    "GRM188R71H104KA93D;Murata;Capacitor 100 nF\n"
    "RC0603FR-0710KL;Yageo;Resistor 10 k\n"
)


def preview(text: str, kind="bom", mapping=None, name="file.csv"):
    data = {"mapping": json.dumps(mapping)} if mapping is not None else {}
    return client.post(f"/api/table/preview?kind={kind}", files={"file": (name, text.encode("utf-8"))}, data=data)


def test_unknown_bom_headers_report_a_column_error():
    r = client.post("/api/analyze", files={"file": ("bom.csv", UNUSUAL_BOM.encode())})
    assert r.status_code == 422
    assert r.headers["X-Error-Kind"] == "columns"  # the interface opens the column mapping dialog
    assert "column mapping" in r.json()["detail"]


def test_bom_preview_offers_fields_and_flags_missing_mpn():
    r = preview(UNUSUAL_BOM, mapping={"_header_row": 3})
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["header_row"] == 3 and p["total_rows"] == 5
    assert p["headers"] == ["Supplier item code", "Company", "Designation"]
    assert p["missing"] == ["mpn"]
    assert [f["key"] for f in p["fields"] if f["required"]] == ["mpn"]
    assert p["rows"][3] == ["GRM188R71H104KA93D", "Murata", "Capacitor 100 nF"]


def test_bom_analysed_with_manual_mapping():
    mapping = {"_header_row": 3, "mpn": "Supplier item code", "manufacturer": "Company", "description": "Designation"}
    rep = analyze_text(UNUSUAL_BOM, mapping=json.dumps(mapping))
    assert rep["mapping"]["header_row"] == 3
    assert rep["mapping"]["columns"]["mpn"] == "Supplier item code"
    by_mpn = {l["bom_mpn"]: l for l in rep["lines"]}
    assert by_mpn["GRM188R71H104KA93D"]["component"]["manufacturer"] == "Murata"
    assert by_mpn["RC0603FR-0710KL"]["line"] == 5  # file row numbers kept


def test_bom_without_header_row():
    text = "GRM188R71H104KA93D;Murata;2\nRC0603FR-0710KL;Yageo;4\n"
    p = preview(text, mapping={"_header_row": 0}).json()
    assert p["header_row"] == 0 and p["headers"] == ["Column 1", "Column 2", "Column 3"]
    mapping = {"_header_row": 0, "mpn": "Column 1", "manufacturer": "Column 2", "quantity": "Column 3"}
    rep = analyze_text(text, mapping=json.dumps(mapping))
    assert [l["line"] for l in rep["lines"]] == [1, 2]
    # Modified BOM: a header row is added
    r = client.post("/api/analyze?format=bom", files={"file": ("bom.csv", text.encode())}, data={"mapping": json.dumps(mapping)})
    assert r.content.decode("utf-8-sig").splitlines()[0] == "Column 1;Column 2;Column 3;Replaces"


def test_empty_or_duplicate_columns_get_a_unique_name():
    text = "Ref;;Ref\nGRM188R71H104KA93D;x;y\n"
    p = preview(text, mapping={"_header_row": 1}).json()
    assert p["headers"] == ["Ref", "Column 2", "Ref (column 3)"]
    rep = analyze_text(text, mapping=json.dumps({"_header_row": 1, "mpn": "Ref (column 3)"}))
    assert rep["lines"][0]["bom_mpn"] == "y"


def test_invalid_mapping():
    files = {"file": ("bom.csv", UNUSUAL_BOM.encode())}
    assert client.post("/api/analyze", files=files, data={"mapping": "[1, 2]"}).status_code == 400
    r = client.post("/api/analyze", files=files, data={"mapping": json.dumps({"colour": "Company"})})
    assert r.status_code == 422 and "Unknown field" in r.json()["detail"]
    r = client.post("/api/analyze", files=files, data={"mapping": json.dumps({"_header_row": 99})})
    assert r.status_code == 422 and "outside the file" in r.json()["detail"]
    r = client.post("/api/analyze", files=files, data={"mapping": json.dumps({"_header_row": 3, "mpn": "Nonexistent"})})
    assert r.status_code == 422 and "not found" in r.json()["detail"]


def test_a_detected_field_can_be_ignored():
    text = "MPN;Manufacturer\nGRM188R71H104KA93D;Wrong Manufacturer\n"
    rep = analyze_text(text, mapping=json.dumps({"manufacturer": "__none__"}))
    assert "manufacturer" not in rep["mapping"]["columns"]
    assert rep["lines"][0]["bom_manufacturer"] == ""


def test_database_import_with_manual_mapping():
    text = "ERP export of 2026-11-08\nItem code;Company;RoHS 3 status;Classification\nMAP-IMP-1;Acme;compliant;EAR99\n"
    p = preview(text, kind="components").json()
    assert p["header_row"] == 1 and p["missing"] == ["mpn"]  # no recognised header: everything must be selected
    files = {"file": ("erp.csv", text.encode())}
    r = client.post("/api/components/import", files=files)
    assert r.status_code == 422 and r.headers["X-Error-Kind"] == "columns"
    mapping = {"_header_row": 2, "mpn": "Item code", "manufacturer": "Company", "rohs3": "RoHS 3 status", "eccn": "Classification"}
    r = client.post("/api/components/import", files=files, data={"mapping": json.dumps(mapping)})
    assert r.status_code == 200, r.text
    assert r.json()["created"] == 1 and r.json()["error_count"] == 0
    comp = client.get("/api/components?q=MAP-IMP-1").json()["items"][0]
    assert (comp["manufacturer"], comp["rohs3"], comp["eccn"]) == ("Acme", "compliant", "EAR99")
    client.delete(f"/api/components/{comp['id']}")


def test_database_import_detects_header_after_a_title():
    text = "Component database\nmpn;manufacturer;rohs2\nMAP-IMP-2;Acme;compliant\n"
    p = preview(text, kind="components").json()
    assert p["header_row"] == 2 and p["columns"] == {"mpn": "mpn", "manufacturer": "manufacturer", "rohs2": "rohs2"}
    with db.session() as conn:
        assert import_table(conn, text.encode(), "base.csv")["created"] == 1
        conn.execute("DELETE FROM components WHERE mpn = 'MAP-IMP-2'")


# ------------------------------------------------------------------ preview of the result and of the changes

def test_bom_preview_shows_lines_read_and_database_presence():
    mapping = {"_header_row": 3, "mpn": "Supplier item code", "manufacturer": "Company"}
    p = preview(UNUSUAL_BOM, mapping=mapping).json()
    assert p["detected"] == {"description": "Designation"}  # proposed automatically; mpn and manufacturer chosen by hand
    r = p["result"]
    assert r["counts"] == {"lines": 2, "in_base": 2, "dnp": 0}
    assert r["lines"][0] == {"line": 4, "values": {"mpn": "GRM188R71H104KA93D", "manufacturer": "Murata", "description": "Capacitor 100 nF"}, "in_base": True}


def test_bom_preview_without_mpn_gives_no_result():
    p = preview(UNUSUAL_BOM, mapping={"_header_row": 3}).json()
    assert p["result"]["lines"] == [] and p["result"]["counts"]["lines"] == 0


def test_import_preview_simulates_creations_changes_and_errors():
    with db.session() as conn:
        import_table(conn, b"mpn;manufacturer;rohs2;rohs3;eccn\nSIM-1;Acme;compliant;compliant;EAR99\nSIM-2;Acme;compliant;compliant;\n", "base.csv")
    text = "Code;Company;RoHS3\nSIM-1;Acme;non-compliant\nSIM-2;Acme;compliant\nSIM-3;Acme;yes\nSIM-4;Acme;maybe\n"
    mapping = {"mpn": "Code", "manufacturer": "Company", "rohs3": "RoHS3"}
    p = preview(text, kind="components", mapping=mapping).json()
    r = p["result"]
    assert r["counts"] == {"create": 1, "update": 1, "unchanged": 1, "error": 1}
    by_line = {l["line"]: l for l in r["lines"]}
    assert by_line[2]["action"] == "update" and by_line[2]["changes"] == {"rohs3": ["compliant", "non_compliant"]}
    assert by_line[3]["action"] == "unchanged"
    assert by_line[4]["action"] == "create" and by_line[4]["values"]["rohs3"] == "compliant"
    assert by_line[5]["action"] == "error" and "rohs3" in by_line[5]["error"]
    with db.session() as conn:  # the preview writes nothing
        assert conn.execute("SELECT rohs3 FROM components WHERE mpn = 'SIM-1'").fetchone()[0] == "compliant"
        assert conn.execute("SELECT COUNT(*) FROM components WHERE mpn = 'SIM-3'").fetchone()[0] == 0


def test_import_only_changes_fields_mapped_to_a_column():
    text = "Code;Company;RoHS3\nSIM-1;Acme;non-compliant\nSIM-2;Acme;compliant\n"
    mapping = {"mpn": "Code", "manufacturer": "Company", "rohs3": "RoHS3"}
    r = client.post("/api/components/import", files={"file": ("update.csv", text.encode())}, data={"mapping": json.dumps(mapping)})
    assert r.status_code == 200, r.text
    assert (r.json()["updated"], r.json()["unchanged"], r.json()["created"]) == (1, 1, 0)
    with db.session() as conn:
        row = conn.execute("SELECT rohs2, rohs3, eccn FROM components WHERE mpn = 'SIM-1'").fetchone()
        assert tuple(row) == ("compliant", "non_compliant", "EAR99")  # RoHS 2 and ECCN kept
        conn.execute("DELETE FROM components WHERE mpn LIKE 'SIM-%'")


def test_import_reports_a_row_with_data_but_no_mpn():
    text = "mpn;manufacturer;rohs2\n;Acme;compliant\nIMP-NOMPN-OK;;compliant\n;\n"
    p = preview(text, kind="components").json()["result"]
    assert p["counts"] == {"create": 1, "update": 0, "unchanged": 0, "error": 1}
    with db.session() as conn:
        r = import_table(conn, text.encode(), "i2.csv")
        assert r["created"] == 1
        assert r["errors"] == ["Row 2: The manufacturer part number (mpn) is required"]
        assert r["error_count"] == 1
        conn.execute("DELETE FROM components WHERE mpn = 'IMP-NOMPN-OK'")


def test_import_empty_cell_does_not_replace_a_value():
    with db.session() as conn:
        import_table(conn, b"mpn;manufacturer;rohs3;eccn\nSIM-V;Acme;compliant;EAR99\n", "base.csv")
    text = "mpn;manufacturer;rohs3;eccn\nSIM-V;Acme;;5A992.c\n"
    line = preview(text, kind="components").json()["result"]["lines"][0]
    assert line["changes"] == {"eccn": ["EAR99", "5A992.c"]} and line["values"]["rohs3"] == "compliant"
    with db.session() as conn:
        import_table(conn, text.encode(), "update.csv")
        row = conn.execute("SELECT rohs3, eccn FROM components WHERE mpn = 'SIM-V'").fetchone()
        assert tuple(row) == ("compliant", "5A992.c")
        conn.execute("DELETE FROM components WHERE mpn = 'SIM-V'")


# ------------------------------------------------------------------ RoHS / REACH statuses declared in the BOM

def test_bom_rohs_and_reach_column_detection():
    from app.tables import detect_columns

    def detected(header):
        rows = [header, ["X"] * len(header)]
        return {role: header[i] for role, i in detect_columns(rows).columns.items()}

    assert detected(["MPN", "RoHS 2", "RoHS 3", "REACH"]) == {"mpn": "MPN", "rohs2": "RoHS 2", "rohs3": "RoHS 3", "reach": "REACH"}
    # "RoHS" alone means RoHS 3 (directive in force), and does not take the "RoHS 2" column
    assert detected(["Part Number", "RoHS Status", "REACH SVHC"]) == {"mpn": "Part Number", "rohs3": "RoHS Status", "reach": "REACH SVHC"}
    assert detected(["MPN", "RoHS 2"]) == {"mpn": "MPN", "rohs2": "RoHS 2"}
    fields = [f["key"] for f in preview("MPN;RoHS\nA;yes\n").json()["fields"]]
    assert {"rohs2", "rohs3", "reach"} <= set(fields)


BOM_STATUSES = (
    "MPN;Manufacturer;RoHS 2;RoHS 3;REACH\n"
    "ZZ-ABSENT-1;Acme;yes;yes;no\n"               # not in the database: statuses taken from the BOM
    "CC0603KRX7R9BB104;Yageo;;;yes\n"            # REACH unknown in the database: completed by the BOM
    "GRM188R71H104KA93D;Murata;yes;no;yes\n"     # RoHS 3: disagrees with the database
    "ZZ-ABSENT-2;Acme;maybe;;\n"                 # unrecognised value
)


def test_analysis_uses_statuses_declared_in_the_bom():
    lines = {l["bom_mpn"]: l for l in analyze_text(BOM_STATUSES)["lines"]}

    absent = lines["ZZ-ABSENT-1"]
    assert (absent["rohs2"], absent["rohs3"], absent["reach"]) == ("compliant", "compliant", "non_compliant")
    assert absent["from_bom"] == ["rohs2", "rohs3", "reach"]
    assert any("Statuses taken from the BOM" in n for n in absent["notes"])

    completed = lines["CC0603KRX7R9BB104"]
    assert completed["reach"] == "compliant" and completed["from_bom"] == ["reach"]
    assert completed["rohs3"] == "compliant"  # comes from the database

    conflict = lines["GRM188R71H104KA93D"]
    assert conflict["rohs3"] == "needs_review" and conflict["from_bom"] == []
    assert any("the BOM declares “non-compliant”, the database says “compliant”" in n for n in conflict["notes"])
    assert conflict["rohs2"] == "compliant" and conflict["reach"] == "compliant"  # BOM and database agree

    invalid = lines["ZZ-ABSENT-2"]
    assert invalid["rohs2"] == "needs_review" and invalid["from_bom"] == []
    assert any("Unrecognised" in n for n in invalid["notes"])


def test_bom_statuses_in_preview_and_report():
    p = preview(BOM_STATUSES).json()
    assert p["result"]["lines"][0]["values"]["reach"] == "non_compliant"  # normalised for display
    assert p["result"]["lines"][3]["values"]["rohs2"] == "maybe"           # unrecognised: shown as is
    r = client.post("/api/analyze?format=csv", files={"file": ("bom.csv", BOM_STATUSES.encode())})
    assert "Compliant (from the BOM)" in r.content.decode("utf-8-sig")


def test_bom_without_status_columns_unchanged():
    lines = analyze_text("MPN;Manufacturer\nZZ-ABSENT-1;Acme\n")["lines"]
    assert (lines[0]["rohs3"], lines[0]["from_bom"]) == ("needs_review", [])


def test_distributor_status_wording_is_understood():
    # Longer values written by distributors and PLM tools
    rohs, reach = db.ROHS_STATUSES, db.REACH_STATUSES
    for raw, allowed, status in (
        ("Compliant(YES)_", rohs, "compliant"), ("Compliant(YES)_", reach, "compliant"),
        ("Non-Compliant(NO)_", rohs, "non_compliant"), ("ROHS3 Compliant", rohs, "compliant"),
        ("RoHS Compliant By Exemption", rohs, "exemption"), ("Compliant, no exemption", rohs, "compliant"),
        ("Not RoHS Compliant", rohs, "non_compliant"), ("REACH Unaffected", reach, "compliant"),
        ("Contains SVHC > 0.1%", reach, "svhc"), ("SVHC free", reach, "compliant"),
        ("Vendor undefined", rohs, "unknown"), ("Not applicable", reach, "unknown"),
        # French negation: "pas" (not)
        ("Pas conforme", rohs, "non_compliant"), ("Pas conforme", reach, "non_compliant"),
        ("Ne pas conforme", rohs, "non_compliant"), ("Pas conforme RoHS", rohs, "non_compliant"),
        ("Pas de SVHC", reach, "compliant"),
    ):
        assert db.clean_status(raw, allowed, "status") == status, raw
    with pytest.raises(db.ValidationError):
        db.clean_status("Pb-free", rohs, "rohs3")


def test_not_exempt_is_not_an_exemption():
    rohs, reach = db.ROHS_STATUSES, db.REACH_STATUSES
    for raw in ("Compliant, not exempt", "Compliant, non exempt", "Compliant, not exempted",
                "Compliant, Exempt: no", "Compliant, Exemption: none"):
        assert db.clean_status(raw, rohs, "rohs3") == "compliant", raw
        assert db.clean_status(raw, reach, "reach") == "compliant", raw
    # "Not exempt" alone says nothing about the compliance: not a status
    for raw in ("Not exempt", "Exemption: none"):
        for allowed in (rohs, reach):
            with pytest.raises(db.ValidationError):
                db.clean_status(raw, allowed, "status")
    assert db.clean_status("Compliant with exemption", rohs, "rohs3") == "exemption"
    assert db.clean_status("Exempt", rohs, "rohs3") == "exemption"


def test_status_text_meaning_not_known_is_unknown():
    for raw in ("no information", "not known", "not specified", "Not yet assessed", "No info provided",
                "Not declared", "unconfirmed", "incomplete"):
        assert db.clean_status(raw, db.ROHS_STATUSES, "rohs3") == "unknown", raw
        assert db.clean_status(raw, db.REACH_STATUSES, "reach") == "unknown", raw
    assert db.clean_status("Not RoHS compliant, as declared", db.ROHS_STATUSES, "rohs3") == "non_compliant"
    assert db.clean_status("Declared compliant", db.ROHS_STATUSES, "rohs3") == "compliant"


def test_xlsb_bom_with_long_headers():
    data = (ROOT / "tests" / "data" / "bom_long_headers.xlsb").read_bytes()
    r = client.post("/api/analyze", files={"file": ("bom.xlsb", data)})
    assert r.status_code == 200, r.text
    xlsb_lines = r.json()["lines"]
    lines = {line["bom_mpn"]: line for line in xlsb_lines}
    assert lines["NE555P"]["match"] == "exact"
    absent = lines["XYZ-UNKNOWN-42"]  # not in the database: statuses "Compliant(YES)_" taken from the BOM
    assert (absent["rohs3"], absent["reach"], absent["from_bom"]) == ("compliant", "compliant", ["rohs3", "reach"])
    old = lines["ABC-OLD-7"]
    assert (old["rohs3"], old["reach"]) == ("non_compliant", "svhc")
    # The same table saved as CSV gives the same result
    csv_lines = analyze_text((ROOT / "tests" / "data" / "bom_long_headers.csv").read_text(encoding="utf-8"))["lines"]
    assert [(x["bom_mpn"], x["rohs3"], x["reach"]) for x in csv_lines] == \
        [(x["bom_mpn"], x["rohs3"], x["reach"]) for x in xlsb_lines]


def test_xls_bom():
    # Excel 97-2003 workbook (made with Excel from the CSV): same reading and same result as the CSV
    from app.tables import read_rows
    data_dir = ROOT / "tests" / "data"
    csv_rows = read_rows((data_dir / "bom_long_headers.csv").read_bytes(), "bom.csv")
    xls = (data_dir / "bom_long_headers.xls").read_bytes()
    assert read_rows(xls, "bom.xls") == csv_rows
    r = client.post("/api/analyze", files={"file": ("bom.xls", xls)})
    assert r.status_code == 200, r.text
    assert {x["bom_mpn"]: (x["rohs3"], x["reach"]) for x in r.json()["lines"]}["ABC-OLD-7"] == ("non_compliant", "svhc")
    p = client.post("/api/table/preview", files={"file": ("bom.xls", xls)}).json()
    assert p["columns"]["mpn"].startswith("Manufacturer Part Number")


def test_excel_format_read_from_the_content():
    import openpyxl

    from app.tables import TableError, read_rows
    data_dir = ROOT / "tests" / "data"
    csv_rows = read_rows((data_dir / "bom_long_headers.csv").read_bytes(), "bom.csv")
    wb = openpyxl.Workbook()
    for row in csv_rows:
        wb.active.append(row)
    xlsx = io.BytesIO()
    wb.save(xlsx)
    # The extension does not matter: a workbook saved under another Excel extension, or a text file named .xls
    assert read_rows(xlsx.getvalue(), "bom.xls") == csv_rows
    assert read_rows((data_dir / "bom_long_headers.xlsb").read_bytes(), "bom.xlsx") == csv_rows
    assert read_rows((data_dir / "bom_long_headers.csv").read_bytes(), "bom.xls") == csv_rows
    # Web and ERP exports: an HTML table saved as .xls (the largest table of the page is read)
    html = read_rows((data_dir / "bom_html_export.xls").read_bytes(), "export.xls")
    assert html[0][0] == "Manufacturer Part Number" and html[2] == ["LM358DR", "Texas Instruments", "U2, U3", "2", "Compliant(YES)_"]
    lines = {line["bom_mpn"]: line for line in client.post(
        "/api/analyze", files={"file": ("export.xls", (data_dir / "bom_html_export.xls").read_bytes())}).json()["lines"]}
    assert lines["XYZ-UNKNOWN-42"]["rohs3"] == "non_compliant" and lines["NE555P"]["match"] == "exact"
    # Damaged workbooks: a clear message
    for data, name in ((b"PK\x03\x04damaged", "bom.xlsx"), (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600, "bom.xls")):
        with pytest.raises(TableError, match="Unreadable Excel file"):
            read_rows(data, name)
        assert client.post("/api/analyze", files={"file": (name, data)}).status_code == 422


# ------------------------------------------------------------------ feedback from testing: new features

REVIEW_BOM = (
    "MPN;Internal Ref;Manufacturer;RoHS;REACH\n"
    "NE555P;INT-001;Texas Instruments;;\n"
    "ZZ-REVIEW-1;INT-002;Acme;maybe;\n"
    "ZZ-REVIEW-2;INT-003;Acme;maybe;\n"
    "ZZ-REVIEW-3;INT-004;Acme;;\n"
)


def test_needs_review_reasons_and_statuses_given_by_hand():
    lines = {line["bom_mpn"]: line for line in analyze_text(REVIEW_BOM)["lines"]}
    # Lines needing review for the same reason have the same reason text: they can be classified together
    assert lines["ZZ-REVIEW-1"]["review"]["rohs3"] == lines["ZZ-REVIEW-2"]["review"]["rohs3"]
    assert "“maybe”" in lines["ZZ-REVIEW-1"]["review"]["rohs3"]
    assert lines["ZZ-REVIEW-3"]["review"]["rohs3"] == "Not in the database, no status in the BOM"
    assert lines["NE555P"]["review"] == {}

    manual = json.dumps({"3": {"rohs3": "compliant"}, "4": {"rohs3": "compliant", "reach": "svhc"}, "2": {"rohs3": "non_compliant"}})
    rep = analyze_text(REVIEW_BOM, classifications=manual)
    by_line = {line["line"]: line for line in rep["lines"]}
    assert (by_line[3]["rohs3"], by_line[3]["manual"]) == ("compliant", ["rohs3"])
    assert (by_line[4]["rohs3"], by_line[4]["reach"], by_line[4]["manual"]) == ("compliant", "svhc", ["rohs3", "reach"])
    assert by_line[2]["rohs3"] == "compliant" and by_line[2]["manual"] == []  # only lines that need review change
    assert any("classified by hand" in n for n in by_line[3]["notes"])
    assert rep["summary"]["classified"] == 2
    # The database is not changed
    assert client.get("/api/components", params={"q": "ZZ-REVIEW-1"}).json()["total"] == 0

    csv_text = client.post("/api/analyze?format=csv", files={"file": ("bom.csv", REVIEW_BOM.encode())},
                           data={"classifications": manual}).content.decode("utf-8-sig")
    assert "Compliant (classified by hand)" in csv_text
    for bad in ('{"3": {"rohs3": "svhc"}}', '{"3": {"other": "compliant"}}', "[1]", "{"):
        r = client.post("/api/analyze", files={"file": ("bom.csv", REVIEW_BOM.encode())}, data={"classifications": bad})
        assert r.status_code == 400, bad


def test_history_keeps_the_statuses_given_by_hand():
    c, _ = new_client_with_account()
    manual = json.dumps({"3": {"rohs3": "compliant"}})
    r = c.post("/api/analyze", files={"file": ("b.csv", REVIEW_BOM.encode())}, data={"save": "1", "classifications": manual})
    hid = r.json()["history_id"]
    item = next(i for i in c.get("/api/history").json() if i["id"] == hid)
    assert item["classifications"] == {"3": {"rohs3": "compliant"}}


def test_internal_reference_column():
    rep = analyze_text(REVIEW_BOM)
    assert rep["mapping"]["columns"]["internal_ref"] == "Internal Ref"
    assert [line["internal_ref"] for line in rep["lines"]] == ["INT-001", "INT-002", "INT-003", "INT-004"]
    csv_text = client.post("/api/analyze?format=csv", files={"file": ("bom.csv", REVIEW_BOM.encode())}).content.decode("utf-8-sig")
    assert csv_text.splitlines()[0].split(";")[3] == "Internal reference" and "INT-002" in csv_text
    # A BOM without an internal reference keeps the usual columns
    plain = client.post("/api/analyze?format=csv", files={"file": ("bom.csv", b"MPN\nNE555P\n")}).content.decode("utf-8-sig")
    assert "Internal reference" not in plain
    for header in ("Code article", "CPN", "Internal Part Number"):
        assert parse_bom(f"MPN;{header}\nNE555P;X-1\n".encode(), "b.csv")[0][0].internal_ref == "X-1", header


def test_number_of_equivalents_on_the_buttons():
    items = client.get("/api/components", params={"limit": 200}).json()["items"]
    some = [c for c in items if c["equivalents"]][:3]
    assert some, "the demo database has components with equivalents"
    for c in some:  # the same number as the Equivalents dialog lists
        assert c["equivalents"] == len(client.get(f"/api/components/{c['id']}/alternatives").json()["alternatives"])
    rep = analyze_text("MPN;Manufacturer;Description\nNE555P;Texas Instruments;\nZZ-NEW-RES;Acme;Resistor 10k 0603 1%\n")
    by_mpn = {line["bom_mpn"]: line for line in rep["lines"]}
    alt = client.get("/api/alternatives", params={"mpn": "ZZ-NEW-RES", "manufacturer": "Acme", "description": "Resistor 10k 0603 1%"})
    assert by_mpn["ZZ-NEW-RES"]["equivalents"] == len(alt.json()["alternatives"]) > 0
    exempt = client.get("/api/exemptions/7(c)-I").json()
    assert all("equivalents" in c for c in exempt["components"])


def test_component_page():
    cid = client.get("/api/exemptions/7(c)-I").json()["components"][0]["id"]
    s = client.get(f"/api/components/{cid}/sheet").json()
    assert s["component"]["id"] == cid and "equivalents" in s["component"]
    assert any(e["key"] == "7C-I" and e["found"] for e in s["exemptions"])
    assert s["eccn"] is None or s["eccn"]["code"] == s["component"]["eccn"]
    assert set(s["svhc_list"]) >= {"available", "version", "url"}
    assert client.get("/api/components/999999/sheet").status_code == 404


@pytest.fixture
def sample_candidate_list(monkeypatch):
    """The Candidate List converted from a small sample of ECHA's export."""
    sys.path.insert(0, str(ROOT / "tools"))
    from extract_svhc_candidate_list import convert

    from app import svhc
    data = convert(ROOT / "tests" / "data" / "echa_candidate_list_sample.csv")
    svhc._patterns.cache_clear()
    monkeypatch.setattr(svhc, "_data", lambda: data)
    yield data
    svhc._patterns.cache_clear()


def test_candidate_list_conversion(sample_candidate_list):
    subs = {s["id"]: s for s in sample_candidate_list["substances"]}
    lead = subs["lead"]
    assert (lead["ec"], lead["cas"], lead["date"]) == (["231-100-4"], ["7439-92-1"], "2018-06-27")
    hbcdd = subs["hexabromocyclododecane-hbcdd"]
    assert hbcdd["cas"] == ["25637-99-4", "3194-55-6"] and hbcdd["aliases"] == ["HBCDD"]
    assert hbcdd["date"] == "2008-10-28"  # dates written 28/10/2008 or 28-Oct-2008
    # A group entry split into several rows by ECHA gives one substance with all its numbers
    anhydride = subs["hexahydromethylphthalic-anhydride"]
    assert (anhydride["ec"], anhydride["cas"]) == (["247-094-1"], ["25550-51-0"]) and len(subs) == 5
    assert sample_candidate_list["version"] == "2018-06-27"  # latest inclusion


def test_svhc_tab(sample_candidate_list):
    from app import svhc
    assert [s["id"] for s in svhc.match_text("Plomb (CAS 7439-92-1) and DEHP in the sleeve")] == \
        ["lead", "bis-2-ethylhexyl-phthalate-dehp"]
    assert svhc.match_text("Leaded finish") == [] and svhc.match_text("") == []

    listing = client.get("/api/svhc").json()
    assert listing["available"]
    counts = {s["id"]: s["components"] for s in listing["substances"]}
    assert counts["lead"] >= 2 and counts["bis-2-ethylhexyl-phthalate-dehp"] >= 1
    lead = client.get("/api/svhc/lead").json()
    assert lead["name"] == "Lead" and "DEMO-LEADED-DIP8" in [c["mpn"] for c in lead["components"]]
    assert all("equivalents" in c for c in lead["components"])
    assert client.get("/api/svhc/not-a-substance").status_code == 404

    cid = next(c["id"] for c in lead["components"])
    assert "lead" in [x["id"] for x in client.get(f"/api/components/{cid}/sheet").json()["svhc"]]


def test_svhc_alias_needs_a_space_before_the_parenthesis():
    from app import svhc
    svhc._patterns.cache_clear()
    assert svhc.match_text("Class II") == [] and svhc.match_text("none (O2 free)") == []
    assert [x["id"] for x in svhc.match_text("Cobalt(II) sulphate")] == ["cobalt-ii-sulphate"]
    assert "bis-2-ethylhexyl-phthalate-dehp" in [x["id"] for x in svhc.match_text("DEHP")]
    sys.path.insert(0, str(ROOT / "tools"))
    from extract_svhc_candidate_list import ALIAS_RE
    assert ALIAS_RE.findall("Lead(II) bis(methanesulfonate)") == []
    assert ALIAS_RE.findall("Bis(2-ethylhexyl) phthalate (DEHP)") == ["DEHP"]


def test_svhc_generic_word_after_no_does_not_hide_the_next_substance():
    from app import svhc
    svhc._patterns.cache_clear()
    def ids(t):
        return [x["id"] for x in svhc.match_text(t)]
    for text in ("No SVHC, DEHP 0.3 %", "Contains no SVHC, DEHP 0.3%", "without SVHC, DEHP 0.1%"):
        assert "bis-2-ethylhexyl-phthalate-dehp" in ids(text), text
    assert "bis-2-ethylhexyl-phthalate-dehp" not in ids("no DEHP")


def test_svhc_tab_without_the_list(monkeypatch):
    from app import svhc
    monkeypatch.setattr(svhc, "_data", lambda: {"substances": []})
    monkeypatch.setattr(svhc, "_patterns", lambda: [])
    listing = client.get("/api/svhc").json()
    assert not listing["available"] and listing["substances"] == [] and listing["components_with_svhc"] >= 1
    assert client.get("/api/svhc/lead").status_code == 404


def test_candidate_list_data_file():
    # data/svhc_candidate_list.json, converted from ECHA's export
    from app import svhc
    subs = {s["id"]: s for s in svhc.substances()}
    assert len(subs) > 400 and subs["lead"]["cas"] == ["7439-92-1"]
    assert all(len(s["date"]) == 10 and s["name"] for s in subs.values())


def test_excel_report_dates_are_sortable_dd_mm_yyyy():
    import openpyxl
    bom = b"MPN;Manufacturer\nNE555P;Texas Instruments\nZZ-NOT-IN-DB;Acme\n"
    with db.session() as conn:
        stored = conn.execute("SELECT last_checked FROM components WHERE mpn = 'NE555P'").fetchone()[0]
    assert len(stored) == 10 and stored[4] == "-"  # stored YYYY-MM-DD
    xlsx = client.post("/api/analyze?format=xlsx", files={"file": ("b.csv", bom)}).content
    ws = openpyxl.load_workbook(io.BytesIO(xlsx))["Detail"]
    col = [c.value for c in ws[1]].index("Last checked") + 1
    cell = ws.cell(2, col)  # NE555P: a real Excel date (sortable), shown dd-mm-yyyy
    assert cell.value.date().isoformat() == stored and cell.number_format == "dd-mm-yyyy"
    assert ws.cell(3, col).value is None  # not in the database: no date
    # The CSV report is unchanged
    csv_text = client.post("/api/analyze?format=csv", files={"file": ("b.csv", bom)}).content.decode("utf-8-sig")
    assert f";{stored};" in csv_text


def test_excel_report_quantity_is_a_number_when_plain_integer():
    import openpyxl
    bom = b"MPN;Manufacturer;Qty\nNE555P;Texas Instruments;10\nZZ-NOT-IN-DB;Acme;2 pcs\nLM358;Texas Instruments;1,5\n"
    xlsx = client.post("/api/analyze?format=xlsx", files={"file": ("b.csv", bom)}).content
    ws = openpyxl.load_workbook(io.BytesIO(xlsx))["Detail"]
    col = [c.value for c in ws[1]].index("Qty") + 1
    assert ws.cell(2, col).value == 10 and isinstance(ws.cell(2, col).value, int)
    assert ws.cell(3, col).value == "2 pcs" and ws.cell(4, col).value == "1,5"
    csv_text = client.post("/api/analyze?format=csv", files={"file": ("b.csv", bom)}).content.decode("utf-8-sig")
    assert ";10;" in csv_text


# ------------------------------------------------------------------ status values chosen in the column mapping

VALUES_BOM = "MPN;Manufacturer;RoHS;REACH\nZZ-V-1;Acme;Status A;Free\nZZ-V-2;Acme;status a;Free\nZZ-V-3;Acme;Compliant(YES)_;Contains SVHC\n"
VALUES_MAPPING = {"_status_values": {"rohs": {"Status A": "compliant", "Compliant(YES)_": "unknown"},
                                     "reach": {"Free": "compliant"}}}


def test_status_values_listed_in_the_preview():
    p = client.post("/api/table/preview?kind=bom", files={"file": ("b.csv", VALUES_BOM.encode())}).json()
    rohs = {v["value"]: v for v in p["status_values"]["rohs"]}
    assert rohs["Status A"]["auto"] is None and rohs["Compliant(YES)_"]["auto"] == "compliant"
    assert {v["value"]: v["count"] for v in p["status_values"]["reach"]} == {"Free": 2, "Contains SVHC": 1}
    p = client.post("/api/table/preview?kind=bom", files={"file": ("b.csv", VALUES_BOM.encode())},
                    data={"mapping": json.dumps(VALUES_MAPPING)}).json()
    rohs = {v["value"]: v["chosen"] for v in p["status_values"]["rohs"]}
    assert rohs == {"Status A": "compliant", "status a": "compliant", "Compliant(YES)_": "unknown"}  # case ignored
    assert [line["values"]["rohs3"] for line in p["result"]["lines"]] == ["compliant", "compliant", "unknown"]


def test_status_values_chosen_for_the_analysis_and_the_import():
    lines = {line["bom_mpn"]: line for line in analyze_text(VALUES_BOM, mapping=json.dumps(VALUES_MAPPING))["lines"]}
    assert (lines["ZZ-V-1"]["rohs3"], lines["ZZ-V-1"]["reach"]) == ("compliant", "compliant")
    assert lines["ZZ-V-2"]["rohs3"] == "compliant"
    # "Not accepted": as if the BOM gave no status
    assert lines["ZZ-V-3"]["rohs3"] == "needs_review" and "rohs3" not in lines["ZZ-V-3"]["from_bom"]
    assert lines["ZZ-V-3"]["reach"] == "svhc"  # automatic recognition for the values not chosen

    imp = "mpn;manufacturer;rohs3;reach\nZZ-VAL-IMP;Acme;Status A;Free\n"
    r = client.post("/api/components/import", files={"file": ("i.csv", imp.encode())}, data={"mapping": json.dumps(VALUES_MAPPING)})
    assert r.status_code == 200 and r.json()["created"] == 1
    comp = client.get("/api/components", params={"q": "ZZ-VAL-IMP"}).json()["items"][0]
    assert (comp["rohs3"], comp["reach"]) == ("compliant", "compliant")

    for bad in ({"rohs": {"x": "svhc"}}, {"other": {"x": "compliant"}}, ["compliant"]):
        r = client.post("/api/analyze", files={"file": ("b.csv", VALUES_BOM.encode())},
                        data={"mapping": json.dumps({"_status_values": bad})})
        assert r.status_code == 422, bad


# ------------------------------------------------------------------ server unavailable

def test_health_check():
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_database_unavailable_gives_a_clear_answer(monkeypatch):
    import sqlite3

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "search", broken)
    r = client.get("/api/components")
    assert r.status_code == 503 and r.headers["X-Error-Kind"] == "database"
    assert r.json()["detail"].startswith("The database is not available")
    monkeypatch.setattr(db, "connect", broken)
    r = client.get("/api/health")
    assert r.status_code == 503 and r.headers["X-Error-Kind"] == "database"


def test_unexpected_server_error_gives_a_clear_answer(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("bug")

    monkeypatch.setattr(db, "stats", broken)
    r = TestClient(app, raise_server_exceptions=False).get("/api/stats")
    assert r.status_code == 500 and r.headers["X-Error-Kind"] == "server"
    assert r.json()["detail"].startswith("Server error")
    # Expected errors keep their own status and message
    assert client.get("/api/components/999999").status_code == 404


# ------------------------------------------------------------------ fixes from the end-to-end tests

FORMULA_BOM = (
    'Designator;Manufacturer;MPN;Description\n'
    'U1;Texas Instruments;LM358DR;=HYPERLINK("http://example.invalid/?"&A2,"Datasheet")\n'
    'U2;Acme;=1+1;-12V converter\n'
    'U3;@SUM(1+1);+XYZ;-5\n'
)


def test_exports_never_contain_formulas():
    # Excel report: no formula cell, the text is kept as written
    import openpyxl
    xlsx = client.post("/api/analyze?format=xlsx", files={"file": ("f.csv", FORMULA_BOM.encode())}).content
    wb = openpyxl.load_workbook(io.BytesIO(xlsx))
    assert not [c.coordinate for ws in wb.worksheets for row in ws.iter_rows() for c in row if c.data_type == "f"]
    values = [c.value for row in wb["Detail"].iter_rows() for c in row]
    assert "=1+1" in values and '=HYPERLINK("http://example.invalid/?"&A2,"Datasheet")' in values
    # CSV report and modified BOM: cells that a spreadsheet would evaluate start with an apostrophe
    report = client.post("/api/analyze?format=csv", files={"file": ("f.csv", FORMULA_BOM.encode())}).content.decode("utf-8-sig")
    assert "'=1+1" in report and "'+XYZ" in report and "'-12V converter" in report and "'@SUM(1+1)" in report
    assert ";-5;" in report  # a signed number stays a number
    lm = comp_id("LM358DR")
    bom = client.post("/api/analyze?format=bom", files={"file": ("f.csv", FORMULA_BOM.encode())},
                      data={"substitutions": json.dumps({"3": lm})}).content.decode("utf-8-sig")
    assert "'=HYPERLINK" in bom and "'@SUM(1+1)" in bom
    # Database export
    client.post("/api/components", json={"mpn": "FORMULA-1", "manufacturer": "Acme", "description": "=1+2", "source": "@SUM(1)"})
    export = client.get("/api/components/export").content.decode("utf-8-sig")
    assert "'=1+2" in export and "'@SUM(1)" in export


def test_csv_with_any_line_endings():
    bom = "Designator;Manufacturer;MPN;Description\rU1;Texas Instruments;LM358DR;op-amp\rU2;Murata;GRM188R71H104KA93D;cap\r"
    for text in (bom, bom.replace("\r", "\r\n"), "Designator;Manufacturer;MPN;Description\r\nU1;Texas Instruments;LM358DR;op-amp\rdual\r\n"):
        r = client.post("/api/analyze", files={"file": ("mac.csv", text.encode())})
        assert r.status_code == 200, (text, r.text)
        assert r.json()["lines"][0]["bom_mpn"] == "LM358DR"
    assert [l["bom_mpn"] for l in analyze_text(bom)["lines"]] == ["LM358DR", "GRM188R71H104KA93D"]
    # A binary file renamed .csv: a clear message, not a server error
    r = client.post("/api/analyze", files={"file": ("photo.csv", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x01")})
    assert r.status_code == 422 and "neither a text table" in r.json()["detail"]
    r = client.post("/api/components/import", files={"file": ("mac.csv", "mpn;manufacturer\rMAC-1;Acme\r".encode())})
    assert r.status_code == 200 and r.json()["created"] == 1


def test_downloads_with_any_file_name():
    from urllib.parse import quote
    for name in ("物料清单.csv", "Схема_платы.csv", "bom_Ω.csv"):
        for fmt in ("xlsx", "csv", "bom"):
            r = client.post(f"/api/analyze?format={fmt}", files={"file": (name, b"MPN;Manufacturer\nNE555P;Texas Instruments\n")})
            assert r.status_code == 200, (name, fmt, r.text)
            assert quote(name.rsplit(".", 1)[0], safe="") in r.headers["content-disposition"]
            assert "filename*=UTF-8''" in r.headers["content-disposition"]
    c, _ = new_client_with_account()
    hid = c.post("/api/analyze", files={"file": ("物料清单.csv", b"MPN\nNE555P\n")}, data={"save": "1"}).json()["history_id"]
    r = c.get(f"/api/history/{hid}/file")
    assert r.status_code == 200 and r.content == b"MPN\nNE555P\n"


def test_excel_sheet_holding_the_bom_is_read():
    import openpyxl

    def workbook(build) -> bytes:
        wb = openpyxl.Workbook()
        build(wb)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def cover_first(wb):
        cover = wb.active
        cover.title = "Cover"
        for row in (["Project", "Sensor board"], ["Revision", "B"], ["Author", "QA"]):
            cover.append(row)
        bom = wb.create_sheet("BOM")
        bom.append(["Designator", "Qty", "Manufacturer", "Manufacturer Part Number", "Description"])
        bom.append(["U1", 1, "Texas Instruments", "LM358DR", "Op-amp"])
        bom.append(["C1", 1, "Murata", "GRM188R71H104KA93D", "Cap"])

    def hidden_lists_first(wb):
        lists = wb.active
        lists.title = "Lists"
        for row in (["Status"], ["Compliant"], ["Non-compliant"]):
            lists.append(row)
        lists.sheet_state = "hidden"
        bom = wb.create_sheet("BOM")
        bom.append(["Designator", "Manufacturer", "Manufacturer Part Number"])
        bom.append(["U1", "Texas Instruments", "LM358DR"])

    for build, mpns in ((cover_first, ["LM358DR", "GRM188R71H104KA93D"]), (hidden_lists_first, ["LM358DR"])):
        r = client.post("/api/analyze", files={"file": ("book.xlsx", workbook(build))})
        assert r.status_code == 200, (build.__name__, r.text)
        assert [line["bom_mpn"] for line in r.json()["lines"]] == mpns


def test_replacement_does_not_keep_the_statuses_declared_for_the_original_part():
    ao = comp_id("AO3400A")
    bom = "Designator;Manufacturer;MPN;Description;RoHS;REACH\nQ1;Acme;ACME-MOSFET-1;MOSFET N-Channel 30V SOT-23;Compliant;Compliant\n"
    line = analyze_text(bom, substitutions=json.dumps({"2": ao}))["lines"][0]
    assert line["bom_mpn"] == "AO3400A" and line["from_bom"] == []
    with db.session() as conn:
        base = conn.execute("SELECT reach FROM components WHERE id = ?", (ao,)).fetchone()[0]
    assert line["reach"] == ("needs_review" if base == "unknown" else base)
    # Reverse case: a non-compliance declared for the replaced part does not follow the replacement
    yageo = comp_id("CC0603KRX7R9BB104")
    bom = "Designator;Manufacturer;MPN;Description;RoHS\nC1;Murata;GRM188R71H104KA93D;Capacitor 100 nF;no\nC2;Yageo;CC0603KRX7R9BB104;Capacitor 100 nF;\n"
    lines = analyze_text(bom, substitutions=json.dumps({"2": yageo}))["lines"]
    assert lines[0]["rohs3"] == lines[1]["rohs3"] == "compliant"
    # Modified BOM: the declared statuses of a replaced row are emptied
    out = client.post("/api/analyze?format=bom", files={"file": ("b.csv", bom.encode())},
                      data={"substitutions": json.dumps({"2": yageo})}).content.decode("utf-8-sig").splitlines()
    assert out[1].split(";")[4] == "" and out[1].endswith("GRM188R71H104KA93D (Murata)")


def test_status_given_by_hand_follows_the_part_reviewed():
    bom = "Designator;Manufacturer;MPN;Alternate MPN;Description\nU1;Acme;XYZ-PRIMARY-1;XYZ-ALTERNATE-1;Sensor\n"
    manual = json.dumps({"2": {"rohs3": "compliant", "mpn": "XYZ-PRIMARY-1"}})
    line = analyze_text(bom, classifications=manual)["lines"][0]
    assert (line["rohs3"], line["manual"]) == ("compliant", ["rohs3"])
    # Another part number column: the new part is judged on its own
    other = analyze_text(bom, classifications=manual, mapping=json.dumps({"mpn": "Alternate MPN"}))["lines"][0]
    assert (other["bom_mpn"], other["rohs3"], other["manual"]) == ("XYZ-ALTERNATE-1", "needs_review", [])
    # Replacement by an equivalent: same
    lm = comp_id("LM358DR")
    replaced = analyze_text(bom, classifications=manual, substitutions=json.dumps({"2": lm}))["lines"][0]
    assert replaced["bom_mpn"] == "LM358DR" and replaced["manual"] == []
    # Statuses saved without a part number (older history entries) still apply by line
    assert analyze_text(bom, classifications=json.dumps({"2": {"rohs3": "compliant"}}))["lines"][0]["manual"] == ["rohs3"]
    r = client.post("/api/analyze", files={"file": ("b.csv", bom.encode())}, data={"classifications": json.dumps({"2": {"mpn": 3}})})
    assert r.status_code == 400


def test_rohs2_inferred_from_the_rohs3_declared_in_the_bom():
    rep = analyze_text("MPN;Manufacturer;RoHS\nXYZ-NOT-IN-DB-1;Acme;Compliant\nXYZ-NOT-IN-DB-2;Acme;RoHS3 Compliant\n")
    for line in rep["lines"]:
        assert (line["rohs3"], line["rohs2"], line["rohs2_inferred"]) == ("compliant", "compliant", True)
        assert "rohs2" not in line["review"]
    assert rep["summary"]["rohs2"]["verdict"] == rep["summary"]["rohs3"]["verdict"] == "compliant"
    line = analyze_text("MPN;Manufacturer;RoHS 2\nXYZ-NOT-IN-DB-3;Acme;Not RoHS Compliant\n")["lines"][0]
    assert (line["rohs2"], line["rohs3"], line["rohs3_inferred"]) == ("non_compliant", "non_compliant", True)


def test_exemption_list_with_unknown_codes_of_any_shape():
    client.post("/api/components", json={"mpn": "EXEMPT-TYPO-1", "manufacturer": "Acme", "rohs2": "exemption", "rohs_exemptions": "15(b)"})
    client.post("/api/components", json={"mpn": "EXEMPT-TYPO-2", "manufacturer": "Acme", "rohs2": "exemption", "rohs_exemptions": "TBD"})
    r = client.get("/api/exemptions")
    assert r.status_code == 200, r.text
    keys = [e["key"] for e in r.json()["exemptions"]]
    assert {"15B", "TBD"} <= set(keys) and keys.index("15B") < keys.index("TBD")


def test_page_has_no_duplicate_ids():
    # Two elements with the same id: the script reaches the wrong one (the component form emptied the
    # Manufacturers tab through a shared "mfrList" id)
    import re
    page = client.get("/").text
    ids = re.findall(r'\bid="([^"]+)"', page)
    assert sorted({i for i in ids if ids.count(i) > 1}) == []
    assert 'list="mfrOptions"' in page and 'id="mfrOptions"' in page


def test_last_checked_dates_normalised(tmp_path):
    imp = ("Référence fabricant;Fabricant;Désignation;RoHS 2;RoHS 3;REACH;Date\n"
           "DATE-FR-1;Date Test Ltd;Capacitor 100 nF 0402;Oui;Oui;Conforme;03/10/2026\n")
    r = client.post("/api/components/import", files={"file": ("dates.csv", imp.encode())})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    comp = client.get("/api/components", params={"q": "DATE-FR-1"}).json()["items"][0]
    assert comp["last_checked"] == "2026-10-03"  # day first, stored YYYY-MM-DD (shown by the date field)
    r = client.post("/api/components", json={"mpn": "DATE-BAD-1", "manufacturer": "Acme", "last_checked": "yesterday-ish"})
    assert r.status_code == 422 and "Invalid date" in r.json()["detail"]
    r = client.post("/api/components", json={"mpn": "DATE-FUT-1", "manufacturer": "Acme", "last_checked": "2999-01-01"})
    assert r.status_code == 422 and "future" in r.json()["detail"]
    # Dates stored as written by older versions are converted at start-up
    path = tmp_path / "old.db"
    with db.session(path) as conn:
        conn.execute("INSERT INTO components (mpn, mpn_norm, mpn_loose, manufacturer, manufacturer_norm, last_checked, updated_at) "
                     "VALUES ('OLD-1', 'OLD1', 'OLD1', 'Acme', 'acme', '10.03.2026', '')")
        conn.execute("INSERT INTO components (mpn, mpn_norm, mpn_loose, manufacturer, manufacturer_norm, last_checked, updated_at) "
                     "VALUES ('OLD-2', 'OLD2', 'OLD2', 'Acme', 'acme', 'soon', '')")
    with db.session(path) as conn:
        assert dict(conn.execute("SELECT mpn, last_checked FROM components").fetchall()) == {"OLD-1": "2026-03-10", "OLD-2": "soon"}


# ------------------------------------------------------------------ minor fixes from the end-to-end tests

def test_garbled_link_tokens_are_unknown_tokens(protected):
    # A token with accents (hand-edited or garbled link) is an unknown token, not a server error
    admin, _ = signed_in(ADMIN)  # review links are used with the administrator's session
    for c, path, body in ((client, "/api/auth/confirm", {"token": "été", "password": "password123"}),
                          (admin, "/api/edit-access/lookup", {"token": "été"}),
                          (admin, "/api/edit-access/review", {"token": "été", "approve": True})):
        r = c.post(path, json=body)
        assert r.status_code in (400, 404), (path, r.status_code, r.text)
        assert "X-Error-Kind" not in r.headers
    # A lone surrogate (sent as a JSON escape) cannot be encoded either
    r = admin.post("/api/edit-access/lookup", content=b'{"token": "\\ud800"}', headers={"Content-Type": "application/json"})
    assert r.status_code == 404, r.text


def test_empty_notes_and_unknown_codes_add_no_reference_row():
    def exemption_keys():
        return {e["key"] for e in client.get("/api/exemptions").json()["exemptions"]}

    def eccn_codes():
        return {e["code"] for e in client.get("/api/eccn").json()["codes"]}

    # Exemption used by no component: saving empty notes stores nothing
    r = client.put("/api/exemptions/7(b)", json={"notes": ""})
    assert r.status_code == 200, r.text
    key = r.json()["key"]
    assert key not in exemption_keys()
    # Real notes list it; emptying them removes it again
    client.put("/api/exemptions/7(b)", json={"notes": "Watch the renewal"})
    assert key in exemption_keys()
    client.put("/api/exemptions/7(b)", json={"notes": "  "})
    assert key not in exemption_keys()
    # A code that is not in the annexes and used by no component cannot be annotated
    r = client.put("/api/exemptions/ZZZ-99", json={"notes": "x"})
    assert r.status_code == 422 and "not in Annexes III and IV" in r.json()["detail"]
    assert "ZZZ-99" not in exemption_keys()
    # Empty rows stored by older versions are not listed
    with db.session() as conn:
        conn.execute("INSERT OR REPLACE INTO exemption_notes (key, notes, updated_at) VALUES ('7B', '', '')")
        conn.execute("INSERT OR REPLACE INTO eccn_codes (code, title, notes, updated_at) VALUES ('9A998', '', '', '')")
    assert "7B" not in exemption_keys() and "9A998" not in eccn_codes()
    # ECCN: an empty title and notes store nothing; emptying them removes the code from the tab
    assert client.put("/api/eccn/9A999", json={"title": "", "notes": ""}).status_code == 200
    assert "9A999" not in eccn_codes()
    client.put("/api/eccn/9A999", json={"title": "Test entry", "notes": ""})
    assert "9A999" in eccn_codes()
    client.put("/api/eccn/9A999", json={"title": "", "notes": ""})
    assert "9A999" not in eccn_codes()


def test_manufacturer_pages_accept_any_spelling():
    # The key of the address is normalised like the components' manufacturers
    expected = client.get("/api/manufacturers/texas instruments").json()
    for spelling in ("TI", "Texas Instruments", "Texas Instruments Inc.", "TEXAS-INSTRUMENTS"):
        r = client.get(f"/api/manufacturers/{spelling}")
        assert r.status_code == 200, spelling
        assert r.json()["key"] == "texas instruments" and len(r.json()["components"]) == len(expected["components"])
    # A write with a spelling variant updates the same record instead of creating a duplicate
    r = client.put("/api/manufacturers/Texas Instruments", json={"name": "Texas Instruments", "notes": "any spelling"})
    assert r.status_code == 200 and r.json()["key"] == "texas instruments", r.text
    listed = [m for m in client.get("/api/manufacturers").json() if m["name"] == "Texas Instruments"]
    assert len(listed) == 1 and listed[0]["notes"] == "any spelling"
    assert client.get("/api/manufacturers/%25%25").status_code == 404
    assert client.get("/api/manufacturers/_").status_code in (200, 404)  # components without a manufacturer


def test_search_matches_the_typed_text_literally():
    def found(q):
        r = client.get("/api/components", params={"q": q, "limit": 500})
        assert r.status_code == 200, r.text
        return r.json()

    total = found("")["total"]
    for q in ("%", "_", "-", "/", "Ω", "!"):
        d = found(q)
        assert d["total"] < total, q
        for c in d["items"]:  # only components that contain the typed text
            text = " ".join(c[k] or "" for k in ("mpn", "manufacturer", "description")).lower()
            assert db.fold(q) in db.fold(text), (q, c["mpn"])
    assert found("_")["total"] == 0  # no component contains "_": it is not a wildcard
    micro = found("µF")["items"]
    assert micro and all("μf" in db.fold(c["description"]) for c in micro)  # not every part number with an F
    assert found("Würth")["total"] == found("Wurth")["total"] >= 1
    assert found("lm 358")["total"] == found("LM358")["total"] >= 1  # part numbers still found in any spelling


def test_country_of_origin_must_be_an_iso_code():
    r = client.post("/api/components", json={"mpn": "CTRY-UK-1", "manufacturer": "Acme", "country_of_origin": "UK"})
    assert r.status_code == 201, r.text
    assert client.get(f"/api/components/{r.json()['id']}").json()["country_of_origin"] == "GB"
    for value in ("XX", "Atlantis"):
        r = client.post("/api/components", json={"mpn": "CTRY-BAD-1", "manufacturer": "Acme", "country_of_origin": value})
        assert r.status_code == 422 and "Unrecognised country of origin" in r.json()["detail"], value
    assert db.normalize_country("hr") == "HR"  # assigned codes are accepted even without a name in the list


def test_datasheet_regulatory_references_are_not_part_numbers(monkeypatch):
    monkeypatch.setattr(datasheet_ai, "available", lambda: False)
    pdf = make_pdf([["LM358DR Dual Operational Amplifier", "Texas Instruments",
                     "RoHS compliant, Directive 2011/65/EU and (EU) 2015/863", "REACH: Regulation 1907/2006/EC",
                     "ECCN: EAR99", "Ordering information: LM358DR"]])
    mpns = [c["value"] for c in extract_pdf(pdf, "a.pdf").json()["candidates"]["mpn"]]
    assert "LM358DR" in mpns and not {"2011/65/EU", "2015/863", "1907/2006/EC", "EAR99"} & set(mpns)
    pdf = make_pdf([["XYZ1234 Wireless module", "Acme Corp", "ECCN: 3A991.a.2", "ECCN: 5A992.C",
                     "Country of origin: Japan", "XYZ1234 ordering code XYZ1234-TR"]])
    mpns = [c["value"] for c in extract_pdf(pdf, "b.pdf").json()["candidates"]["mpn"]]
    assert "XYZ1234" in mpns and not {"3A991", "5A992.C"} & set(mpns), mpns


def test_saved_bom_reopens_after_its_replacement_component_is_deleted():
    c, _ = new_client_with_account()
    new = client.post("/api/components", json={"mpn": "SWAP-GONE-1", "manufacturer": "Acme", "rohs3": "compliant"})
    gone, lm = new.json()["id"], comp_id("LM358DR")
    subs = json.dumps({"2": gone, "3": lm})
    r = c.post("/api/analyze", files={"file": ("swap.csv", BOM_SWAP.encode())}, data={"save": "1", "substitutions": subs})
    assert r.status_code == 200 and r.json()["dropped_substitutions"] == []
    hid = r.json()["history_id"]
    assert client.delete(f"/api/components/{gone}").status_code == 204
    # Reopened: the obsolete replacement is dropped with a note, the other one is kept
    r = c.post("/api/analyze", files={"file": ("swap.csv", BOM_SWAP.encode())},
               data={"history_id": str(hid), "substitutions": subs})
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["dropped_substitutions"] == [{"line": 2, "component_id": gone}]
    lines = {l["line"]: l for l in rep["lines"]}
    assert lines[2]["bom_mpn"] == "DEMO-LEADED-DIP8" and not lines[2]["original_mpn"]
    assert lines[3]["bom_mpn"] == "LM358DR" and rep["summary"]["substituted"] == 1
    # The history entry no longer holds it, so the next reopening is clean
    assert c.get("/api/history").json()[0]["substitutions"] == {"3": lm}
    # The exports and the modified BOM leave it out too
    r = client.post("/api/analyze?format=bom", files={"file": ("swap.csv", BOM_SWAP.encode())}, data={"substitutions": subs})
    assert r.status_code == 200 and "DEMO-LEADED-DIP8" in r.text


def test_unreadable_or_empty_files_are_not_column_errors():
    zip_buf = io.BytesIO()
    import zipfile
    with zipfile.ZipFile(zip_buf, "w") as z:
        z.writestr("readme.txt", "not a workbook")
    for name, data, message in (("not_excel.xlsx", zip_buf.getvalue(), "ZIP archive"),
                                ("blank.csv", b"\n\n\n", "empty"),
                                ("header_only.csv", b"Designator;Manufacturer;MPN\n", "No component line")):
        for url in ("/api/analyze", "/api/components/import")[: 1 if name == "header_only.csv" else 2]:
            r = client.post(url, files={"file": (name, data)})  # (importing a header alone creates nothing)
            assert r.status_code == 422 and message in r.json()["detail"], (url, name, r.text)
            assert "X-Error-Kind" not in r.headers, (url, name)  # no column mapping dialog: nothing to map


def test_hidden_elements_stay_hidden_and_delete_is_for_the_administrator():
    # .btn sets display: inline-flex, which beat the hidden attribute (Delete, Edit buttons left visible)
    css = client.get("/static/style.css").text
    assert "[hidden] { display: none !important; }" in css
    js = client.get("/static/app.js").text
    assert '$("#btnDelete").hidden = !comp || !(!authConfig || authConfig.open_editing || state.user?.is_admin);' in js


def test_page_has_an_icon():
    # No icon declared: browsers asked for /favicon.ico and logged a 404 on every page load
    assert '<link rel="icon" href="/static/favicon.svg"' in client.get("/").text
    for url in ("/static/favicon.svg", "/favicon.ico"):
        r = client.get(url)
        assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml") and "<svg" in r.text


def test_security_headers():
    for path in ("/", "/static/app.js", "/api/stats", "/api/components/999999"):
        h = client.get(path).headers
        csp = h["content-security-policy"]
        assert "script-src 'self' https://challenges.cloudflare.com" in csp            # Turnstile captcha
        assert "frame-src https://challenges.cloudflare.com" in csp and "frame-ancestors 'none'" in csp
        assert "default-src 'self'" in csp and "unsafe" not in csp
        assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY"
        assert h["referrer-policy"] == "strict-origin-when-cross-origin"
        assert "strict-transport-security" not in h                                     # plain HTTP
    # Nothing in the interface needs inline scripts or styles, which the policy blocks
    page, script = client.get("/").text, (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)", page) and "<style" not in page
    assert not re.search(r"\sstyle=|\son[a-z]+=\"", page + script)
    # The interactive API documentation keeps its CDN scripts; it cannot be framed either
    assert client.get("/docs").headers["content-security-policy"] == "frame-ancestors 'none'"
    assert TestClient(app, base_url="https://testserver").get("/").headers["strict-transport-security"] == "max-age=31536000"
    assert "--no-server-header" in (ROOT / "Dockerfile").read_text(encoding="utf-8")


def test_upload_size_checked_before_reading(monkeypatch):
    """An upload over the limit is refused before the form is read, or as it arrives when its size is not
    given: it is never loaded into memory."""
    import starlette.datastructures

    endpoint_reads, read_sizes = [], []
    real_read_upload, real_read = main_mod._read_upload, starlette.datastructures.UploadFile.read

    async def spy_read_upload(file):
        endpoint_reads.append(file.filename)
        return await real_read_upload(file)

    async def spy_read(self, size=-1):
        read_sizes.append(size)
        return await real_read(self, size)
    monkeypatch.setattr(main_mod, "_read_upload", spy_read_upload)
    monkeypatch.setattr(starlette.datastructures.UploadFile, "read", spy_read)

    too_big = b"x" * (main_mod.MAX_UPLOAD + main_mod._BODY_MARGIN)
    for path in ("/api/analyze", "/api/table/preview", "/api/components/import"):
        r = client.post(path, files={"file": ("big.csv", too_big)})
        assert r.status_code == 413 and r.json()["detail"] == "File too large (max 10 MB)"
        assert r.headers["x-content-type-options"] == "nosniff"
    pdf = b"x" * (main_mod.MAX_DATASHEET + main_mod._BODY_MARGIN)
    r = client.post("/api/datasheet/extract", files={"file": ("big.pdf", pdf)})
    assert r.status_code == 413 and r.json()["detail"] == "PDF too large (max 30 MB)"

    boundary = "rrc-test-boundary"

    def chunked_upload():  # no Content-Length: counted as the chunks arrive
        yield (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="big.csv"\r\n'
               "Content-Type: text/csv\r\n\r\n").encode()
        for _ in range(12):
            yield b"x" * 1024 * 1024
        yield f"\r\n--{boundary}--\r\n".encode()
    r = client.post("/api/analyze", content=chunked_upload(),
                    headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert r.status_code == 413 and r.json()["detail"] == "File too large (max 10 MB)"
    assert endpoint_reads == [] and read_sizes == []  # the endpoints never ran

    # Just over 10 MB, within the room left for the form fields: the endpoint reads no more than the limit
    r = client.post("/api/analyze", files={"file": ("big.csv", b"x" * (main_mod.MAX_UPLOAD + 1))})
    assert r.status_code == 413 and endpoint_reads == ["big.csv"] and read_sizes == [main_mod.MAX_UPLOAD + 1]
    assert analyze_text("MPN,Manufacturer\nNE555P,TI\n")["summary"]["found"] == 1  # normal uploads unchanged


# ------------------------------------------------------------------ remaining issues

def test_answers_are_compressed():
    for url in ("/", "/static/app.js", "/api/svhc", "/api/components?limit=200"):
        r = client.get(url, headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip", url
        assert "Accept-Encoding" in r.headers.get("vary", "")
    # The security headers are still on compressed answers; small or uncompressible ones are left as they are
    r = client.get("/", headers={"Accept-Encoding": "gzip"})
    assert "Content-Security-Policy" in r.headers and r.headers["Cache-Control"] == "no-cache"
    assert "content-encoding" not in client.get("/api/health", headers={"Accept-Encoding": "gzip"}).headers
    assert "content-encoding" not in client.get("/", headers={"Accept-Encoding": "identity"}).headers


def _contrast(fg: str, bg: str) -> float:
    def lum(h):
        c = [int(h.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    hi, lo = sorted((lum(fg), lum(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_text_contrast_of_both_themes():
    import re
    css = client.get("/static/style.css").text
    light = dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", css.split("@media (prefers-color-scheme: dark)")[0]))
    dark = light | dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", css.split("@media (prefers-color-scheme: dark)")[1].split("\n}")[0]))
    for name, theme in (("light", light), ("dark", dark)):
        for fg, bg in (("link", "surface"), ("link", "surface-2"), ("muted", "surface"), ("muted", "surface-2"),
                       ("muted", "bg"), ("skip", "skip-bg"), ("text", "surface")):
            assert _contrast(theme[fg], theme[bg]) >= 4.5, (name, fg, bg, round(_contrast(theme[fg], theme[bg]), 2))
    assert ":where(a) { color: var(--link); }" in css  # plain links (manufacturer websites) take the theme's colour
    assert "tr.dnp td { opacity" not in css  # not populated lines: muted colour, not a transparency


def test_detail_headings_wrap_long_names():
    css = client.get("/static/style.css").text
    assert ".mfrhead h2 { font-size: 22px; margin: 0 0 2px; overflow-wrap: anywhere; }" in css
    assert ".mfrhead > * { min-width: 0; }" in css


def test_page_semantics_for_assistive_technologies():
    import re
    page = client.get("/").text
    # Tabs: a navigation landmark holding the tab list; each tab controls a labelled tab panel
    assert '<nav class="tabbar" aria-label="Sections">' in page and '<div class="tabs" role="tablist"' in page
    tabs = re.findall(r'<button class="tab[^"]*" data-tab="(\w+)" role="tab" id="tabbtn-\1" aria-controls="tab-\1" aria-selected="(true|false)"', page)
    assert len(tabs) == 7 and [s for _, s in tabs].count("true") == 1
    for name, _ in tabs + [("component", "")]:
        assert re.search(rf'<section id="tab-{name}" role="tabpanel" aria-labelledby="tabbtn-\w+"', page), name
    # Search boxes have a name; definition terms sit in description lists; scrollable previews take the focus
    for box in ("q", "exemptSearch", "svhcSearch", "eccnSearch", "mfrSearch"):
        assert re.search(rf'<input type="search" id="{box}" aria-label="[^"]+"', page), box
    for info in ("exemptInfo", "eccnInfo", "mfrInfo", "svhcInfo"):
        assert f'<dl class="card mfrinfo" id="{info}">' in page
    assert 'id="mapResultWrap" tabindex="0" role="region"' in page
    for box in ("exampleError", "error", "reviewError", "classifyError", "exemptError", "eccnError",
                "mfrError", "dlgError", "authError", "mapAlert"):
        assert f'<div id="{box}" role="alert" class="alert' in page, box  # errors are announced
    for box in ("authInfo", "importMsg"):
        assert f'<div id="{box}" role="status" class="alert' in page, box
    js = client.get("/static/app.js").text
    assert '<li><button type="button" data-k="${s.key}" aria-pressed="false"' in js  # legends: buttons in plain items
    assert 'role="button"' not in js and "setTitle(" in js  # page titles follow the page shown


def test_results_and_database_tables_become_cards_on_a_phone():
    page, css, js = (client.get(u).text.replace("\r\n", "\n") for u in ("/", "/static/style.css", "/static/app.js"))
    assert '<table class="grid cards-sm" id="lines">' in page and '<table class="grid cards-sm" id="comps">' in page
    phone = css.split("@media (max-width: 640px) {\n  .cards-sm")[1]
    assert ".cards-sm thead { display: none; }" in phone and "td[data-label]::before { content: attr(data-label)" in phone
    assert "#lines td:nth-child(8), #lines td:nth-child(9), #lines td:nth-child(10) { order: 3; }" in phone  # statuses first
    assert js.count("labelCells($(") == 10  # cells labelled with their column after each rendering


def test_exemption_svhc_eccn_and_manufacturer_lists_become_cards_on_a_phone():
    page, css, js = (client.get(u).text.replace("\r\n", "\n") for u in ("/", "/static/style.css", "/static/app.js"))
    for table in ("exempts", "svhcs", "eccns", "mfrs"):
        assert f'<table class="grid cards-sm" id="{table}">' in page
        assert f'labelCells($("#{table}"))' in js  # cells labelled with their column after each rendering
    phone = css.split("@media (max-width: 640px) {\n  .cards-sm")[1]
    assert "#exempts.cards-sm, #svhcs.cards-sm, #eccns.cards-sm, #mfrs.cards-sm { min-width: 0; }" in phone  # beats the desktop widths
    assert "#exempts td:nth-child(4), #exempts td:nth-child(5)" in phone  # validity and counts next to each other


def test_detail_page_component_tables_become_cards_on_a_phone():
    page, css, js = (client.get(u).text.replace("\r\n", "\n") for u in ("/", "/static/style.css", "/static/app.js"))
    for table in ("mfrComps", "exemptComps", "eccnComps"):
        assert f'<table class="grid cards-sm" id="{table}">' in page, table
        assert f'labelCells($("#{table}"))' in js, table  # cells labelled with their column after each rendering
        assert f"#{table}.cards-sm" in css.split("@media (max-width: 640px) {\n  .cards-sm")[1], table  # no min-width


def test_bom_history_becomes_cards_on_a_phone():
    css, js = (client.get(u).text.replace("\r\n", "\n") for u in ("/static/style.css", "/static/app.js"))
    assert '<table class="grid cards-sm" id="historyTable">' in js
    assert 'labelCells($("#historyTable"))' in js
    phone = css.split("@media (max-width: 640px) {\n  .cards-sm")[1]
    assert "#historyTable.cards-sm { min-width: 0; }" in phone  # beats the 820 px of the desktop table
    assert "#historyTable td:nth-child(8) { order: 4; grid-column: 1 / -1;" in phone  # Reopen / Delete in view


def test_rohs_exemptions_expiring_within_a_year_are_flagged(monkeypatch):
    import datetime as dt

    from openpyxl import load_workbook

    def on(day):
        class Today(dt.date):
            @classmethod
            def today(cls):
                return cls.fromisoformat(day)
        monkeypatch.setattr(ex_mod, "date", Today)

    bom = "Designator;Manufacturer;MPN\nR1;Yageo;RC0603FR-0710KL\nD1;Littelfuse;SMBJ5.0A\nU1;Texas Instruments;LM358DR\n"
    on("2026-11-23")  # 7(a) and 7(c)-I expire on 30 June 2027
    rep = analyze_text(bom)
    lines = {l["bom_mpn"]: l for l in rep["lines"]}
    assert lines["RC0603FR-0710KL"]["expiring_exemptions"] == ["7(c)-I"]
    assert "RoHS exemption 7(c)-I: expires on 30 June 2027 (in 219 days)" in lines["RC0603FR-0710KL"]["notes"]
    assert lines["LM358DR"]["expiring_exemptions"] == []
    assert rep["summary"]["exemptions_expiring"] == {"lines": 2, "codes": ["7(a)", "7(c)-I"]}
    xlsx = client.post("/api/analyze?format=xlsx", files={"file": ("bom.csv", bom.encode())}).content
    summary = {r[0]: r[1] for r in load_workbook(io.BytesIO(xlsx))["Summary"].iter_rows(values_only=True) if r and r[0]}
    assert summary["Lines with a RoHS exemption expiring within a year"] == 2
    assert summary["Exemptions expiring within a year"] == "7(a), 7(c)-I"
    # More than a year before: only the reminder to check the date; after it: the date has passed
    on("2025-01-01")
    rep = analyze_text(bom)
    assert rep["summary"]["exemptions_expiring"]["lines"] == 0
    assert "RoHS exemption: 7(c)-I (check its expiry date)" in rep["lines"][0]["notes"]
    on("2027-08-01")
    assert any("expiry date passed" in n for n in analyze_text(bom)["lines"][0]["notes"])


def test_forgotten_password_reset_by_e_mailed_link(mailbox):
    email = new_email()
    with db.session() as conn:
        auth_mod.create_user(conn, email, "old-password")
    old = TestClient(app)
    assert old.post("/api/auth/login", json={"email": email, "password": "old-password"}).status_code == 200
    assert client.get("/api/auth/config").json()["password_reset"] is True
    # The same answer for an address with or without an account; only the account's owner gets a link
    unknown = client.post("/api/auth/password-reset/request", json={"email": new_email()})
    r = client.post("/api/auth/password-reset/request", json={"email": email.upper()})
    assert r.status_code == unknown.status_code == 202
    assert r.json()["minutes"] == unknown.json()["minutes"] == 60 and len(mailbox) == 1
    assert mailbox[0]["to"] == email and "#reset/" in mailbox[0]["html"]
    token = re.search(r"#reset/([\w-]+)", mailbox[0]["html"]).group(1)
    with db.session() as conn:  # only the hash of the token is stored
        assert conn.execute("SELECT COUNT(*) FROM password_resets WHERE token_hash = ?", (token,)).fetchone()[0] == 0
    # New password: too short refused, then accepted; the user is signed in and signed out everywhere else
    c = TestClient(app)
    assert c.post("/api/auth/password-reset", json={"token": token, "password": "short"}).status_code == 422
    r = c.post("/api/auth/password-reset", json={"token": token, "password": "new-password"})
    assert r.status_code == 200 and r.json()["email"] == email and c.get("/api/auth/me").json()["email"] == email
    assert old.get("/api/auth/me").status_code in (200, 401) and old.get("/api/auth/me").json() is None
    assert client.post("/api/auth/login", json={"email": email, "password": "old-password"}).status_code == 401
    assert TestClient(app).post("/api/auth/login", json={"email": email, "password": "new-password"}).status_code == 200
    # The link works once
    assert c.post("/api/auth/password-reset", json={"token": token, "password": "other-password"}).status_code == 400
    # Several links waiting for one account: no more e-mails (same answer)
    for _ in range(4):
        assert client.post("/api/auth/password-reset/request", json={"email": email}).status_code == 202
    assert len(mailbox) == 1 + auth_mod.RESET_MAX_PER_ACCOUNT


def test_password_reset_link_expires_and_needs_e_mail(mailbox, monkeypatch, clean_signup_env):
    email = new_email()
    with db.session() as conn:
        auth_mod.create_user(conn, email, "old-password")
        token = auth_mod.create_password_reset(conn, email)
        conn.execute("UPDATE password_resets SET expires_at = '2000-01-01T00:00:00+00:00'")
    r = client.post("/api/auth/password-reset", json={"token": token, "password": "new-password"})
    assert r.status_code == 400 and "expired" in r.json()["detail"]
    # Without e-mail sending, the form says to ask the administrator (command line: cli.py set-password)
    monkeypatch.delenv("RRC_MAIL_LOG", raising=False)
    assert client.get("/api/auth/config").json()["password_reset"] is False
    assert client.post("/api/auth/password-reset/request", json={"email": email}).status_code == 503
    with db.session() as conn:
        assert auth_mod.set_password(conn, email, "admin-set-password") is True
        assert auth_mod.set_password(conn, new_email(), "admin-set-password") is False
    assert client.post("/api/auth/login", json={"email": email, "password": "admin-set-password"}).status_code == 200


@pytest.mark.parametrize("name, columns, lines, designators", [
    # KiCad 8+ "Export BOM" (Refs, Qty, DNP and the Manufacturer / MPN fields of the symbols)
    ("bom_kicad.csv", {"designator": "Refs", "quantity": "Qty", "manufacturer": "Manufacturer", "mpn": "MPN", "dnp": "DNP"},
     11, "C1,C2,C5,C6"),
    # Altium Designer ActiveBOM (first manufacturer of each item; the supplier columns are not part numbers)
    ("bom_altium.csv", {"designator": "Designator", "quantity": "Quantity", "manufacturer": "Manufacturer 1",
                        "mpn": "Manufacturer Part 1", "description": "Description"}, 10, "C1, C2, C7, C8"),
    # EAGLE / Fusion bom.ulp, list of values ("Parts" holds the designators, MF / MPN are attributes)
    ("bom_eagle.csv", {"designator": "Parts", "quantity": "Qty", "manufacturer": "MF", "mpn": "MPN"}, 8, "C1, C2, C3"),
])
def test_eda_tool_exports(name, columns, lines, designators):
    rep = analyze_text((ROOT / "examples" / name).read_text(encoding="utf-8"), name)
    assert {k: v for k, v in rep["mapping"]["columns"].items() if k in columns} == columns
    assert rep["summary"]["lines"] == lines and rep["lines"][0]["designator"] == designators
    populated = [l for l in rep["lines"] if not l["dnp"]]
    assert all(l["match"] == "exact" for l in populated), [(l["bom_mpn"], l["match"]) for l in populated if l["match"] != "exact"]
    if name == "bom_kicad.csv":  # the DNP field of KiCad
        assert [l["designator"] for l in rep["lines"] if l["dnp"]] == ["R4"]


def test_parts_column_is_a_designator_only_when_it_holds_designators():
    rep = analyze_text("Parts;MPN;Manufacturer\nOp-amp board;LM358DR;Texas Instruments\nTimer;NE555P;Texas Instruments\n")
    assert "designator" not in rep["mapping"]["columns"] and rep["lines"][0]["bom_mpn"] == "LM358DR"


@pytest.mark.parametrize("sentence,field", [
    ("This device does not comply with RoHS.", "rohs2"),
    ("This device is no longer RoHS compliant.", "rohs2"),
    ("RoHS compliant: No", "rohs2"),
    ("This product does not comply with REACH.", "reach"),
    ("REACH compliant: No", "reach"),
])
def test_datasheet_negative_compliance_sentences(monkeypatch, sentence, field):
    monkeypatch.setattr(datasheet_ai, "available", lambda: False)
    pdf = make_pdf([["ABC1234 Widget regulator", sentence, "Some other text."]])
    assert extract_pdf(pdf, "abc1234.pdf").json()["fields"][field] == "non_compliant"


def test_datasheet_not_exempt_gives_no_exemption(monkeypatch):
    monkeypatch.setattr(datasheet_ai, "available", lambda: False)
    pdf = make_pdf([["ABC1234 Widget regulator", "RoHS compliant. Not exempt under 7(a).", "Some other text."]])
    f = extract_pdf(pdf, "abc1234.pdf").json()["fields"]
    assert f["rohs2"] == "compliant" and not f["rohs_exemptions"]


def test_excel_report_drops_control_characters():
    import openpyxl
    bom = b"Designator,Quantity,MPN,Manufacturer\nR1,1,RC0603\x01X\x0b,Yageo\n"
    r = client.post("/api/analyze?format=xlsx", files={"file": ("b.csv", bom)})
    assert r.status_code == 200
    ws = openpyxl.load_workbook(io.BytesIO(r.content))["Detail"]
    values = [c.value for row in ws.iter_rows() for c in row]
    assert "RC0603X" in values


def test_component_search_text_is_limited():
    assert client.get("/api/components", params={"q": "a" * 200}).status_code == 200
    r = client.get("/api/components", params={"q": "a" * 50000})
    assert r.status_code == 422


def test_not_found_pages_hide_their_empty_parts():
    js, page = client.get("/static/app.js").text, client.get("/").text
    # an unknown exemption code offers no "Edit the notes" button (the server would refuse the notes)
    assert '$("#btnEditExempt").hidden = !e.found && !(e.components || []).length;' in js
    # the not-found manufacturer and SVHC pages hide their cards and empty components table
    assert 'id="mfrBody"' in page and 'id="svhcBody"' in page
    assert '$("#mfrBody").hidden = true;' in js and '$("#svhcBody").hidden = true;' in js


@pytest.mark.parametrize("length", [32767, 40000])
def test_excel_report_marks_truncated_descriptions(length):
    import openpyxl

    description = "d" * length
    bom = f"Designator,Quantity,MPN,Manufacturer,Description\nR1,1,GRM188R71H104KA93D,Murata,{description}\n"
    files = {"file": ("big.csv", bom.encode())}
    response = client.post("/api/analyze?format=xlsx", files=files)
    assert response.status_code == 200
    workbook = openpyxl.load_workbook(io.BytesIO(response.content))
    details = list(workbook["Detail"].values)
    marker = "… [truncated]"
    expected = description if length <= 32767 else description[:32767 - len(marker)] + marker
    assert expected in details[1]
    summary = [row[0] for row in workbook["Summary"].values]
    assert ("Truncated cells" in summary) == (length > 32767)
    assert description in client.post("/api/analyze?format=csv", files=files).text


def test_empty_search_on_lists_is_not_reported_as_an_empty_database():
    js = client.get("/static/app.js").text
    assert "function noMatchRow(" in js
    for what in ("manufacturer", "ECCN code", "exemption"):
        assert f'q, "{what}"' in js, what
    assert 'matches "${esc(q)}"' in js  # the search text is escaped


def test_not_found_eccn_page_hides_its_empty_parts():
    js, page = client.get("/static/app.js").text, client.get("/").text
    assert 'id="eccnBody"' in page
    assert '$("#eccnBody").hidden = true;' in js and '$("#eccnBody").hidden = false;' in js


def test_text_fields_have_a_length_limit():
    """Names, codes and notes beyond a sensible length are refused with a 422 instead of stored."""
    long_name, long_text = "X" * 201, "X" * 5001
    assert client.put("/api/manufacturers/murata", json={"name": long_name}).status_code == 422
    assert client.put("/api/manufacturers/murata", json={"notes": long_text}).status_code == 422
    assert client.put("/api/exemptions/7(a)", json={"notes": long_text}).status_code == 422
    assert client.put("/api/eccn/EAR99", json={"notes": long_text}).status_code == 422
    assert client.put("/api/eccn/EAR99", json={"title": long_name}).status_code == 422
    assert client.post("/api/components", json={"mpn": long_name}).status_code == 422
    assert client.post("/api/components", json={"mpn": "LONG-1", "description": long_text}).status_code == 422
    # The limit is also enforced where records are prepared (imports)
    with pytest.raises(db.ValidationError):
        db.prepare({"mpn": "LONG-2", "source": long_name})
    # Text within the limits is still accepted
    assert client.put("/api/manufacturers/murata", json={"name": "Murata", "notes": "X" * 5000}).status_code == 200
    assert client.post("/api/components", json={"mpn": "LONG-OK", "description": "X" * 5000}).status_code == 201


def test_second_datasheet_replaces_the_proposal_of_the_first():
    """The form gets back its earlier values before a new datasheet is applied (no mix of two files)."""
    js = client.get("/static/app.js").text.replace("\r\n", "\n")
    assert "let beforeExtraction = {};" in js
    assert "beforeExtraction = {};\n  $(\"#mpnList\")" in js  # reset when the dialog opens
    restore = "if (el.name in beforeExtraction) el.value = beforeExtraction[el.name];"
    remember = "if (!(el.name in beforeExtraction)) beforeExtraction[el.name] = el.value;"
    assert js.index(restore) < js.index(remember) < js.index("el.value = v;")


def test_svhc_text_saying_a_substance_is_absent_is_not_linked(sample_candidate_list):
    from app import svhc
    svhc._patterns.cache_clear()
    ids = lambda t: [x["id"] for x in svhc.match_text(t)]  # noqa: E731
    for text in ("Lead free", "DEHP free", "No SVHC (no DEHP, no lead)", "without lead", "free of lead",
                 "no cadmium or lead", "Lead not present", "Does not contain lead", "Not containing lead",
                 "absence of lead", "Lead: none", "Lead not detected", "Lead - not present", "Doesn't contain lead"):
        assert ids(text) == [], text
    assert ids("No SVHC. Lead 0.2 %") == ["lead"]
    # A negated "free" claim says that the substance is there (#210), "lead-free" being the usual spelling
    for text in ("Not lead free", "not free of lead", "Lead free: no", "Not lead-free", "Lead-free: no",
                 "isn't lead-free", "no longer lead free", "Not a lead-free part", "not completely lead free"):
        assert ids(text) == ["lead"], text
    for text in ("Not DEHP free", "Not DEHP-free", "Lead free, not DEHP free"):
        assert ids(text) == ["bis-2-ethylhexyl-phthalate-dehp"], text
    # A "no" about something else leaves the claim as it is; "lead-acid" and "leaded" are other words
    for text in ("Lead free - no halogen", "Lead-free \u2013 no cadmium", "Lead free: no DEHP", "Lead-free",
                 "Not applicable. Lead free", "lead-acid battery", "unleaded"):
        assert ids(text) == [], text
    assert ids("Lead free finish, DEHP") == ["bis-2-ethylhexyl-phthalate-dehp"]
    assert ids("no lead (CAS 7439-92-1)") == ["lead"]


def test_analysis_filters_are_announced_to_screen_readers():
    """The line filter chips say which one is selected and the line count is a status region (#108)."""
    page = client.get("/").text
    chips = re.findall(r'<button class="chip[^"]*" data-filter="(\w+)"([^>]*)>', page)
    assert len(chips) == 7  # with "Not checked yet" (#92)
    for name, attrs in chips:
        assert f'aria-pressed="{"true" if name == "all" else "false"}"' in attrs
    assert re.search(r'id="lineCount" role="status"', page)
    js = client.get("/static/app.js").text
    assert 'setAttribute("aria-pressed"' in js and "markFilterChips(c.dataset.filter)" in js


def test_plural_helper_uses_the_plural_for_zero():
    """A count of zero is written in the plural ("0 components"), as English does."""
    js = client.get("/static/app.js").text
    assert 'n === 1 ? word : many' in js and "n > 1 ? many : word" not in js


def test_lines_table_scroll_area_is_keyboard_reachable_and_fits_a_laptop():
    """The lines table wrapper can be focused and is named, and the notes column is narrow enough for 1366 px (#147)."""
    page = client.get("/").text
    assert re.search(r'<div class="tablewrap" tabindex="0" role="region" aria-label="Lines of the BOM">\s*<table class="grid cards-sm" id="lines">', page)
    css = client.get("/static/style.css").text
    assert "#lines td.notes { min-width: 200px; }" in css


def test_deleting_a_component_from_its_page_goes_back_to_the_list():
    js = client.get("/static/app.js").text
    assert "afterDbChange(true)" in js  # the delete handler asks for the redirect
    assert 'location.hash = "#database"' in js  # instead of reloading the deleted component's page


def test_focus_returns_to_the_line_after_apply_or_use_in_the_bom():
    """The table is rebuilt by the new analysis: focus is put back on the line's button, not lost to <body> (#148)."""
    js = client.get("/static/app.js").text
    assert "restoreFocus();" in js and "focusAfter = { line: line.line" in js
    assert "focusAfter = { line: altCtx.line.line" in js
    page = client.get("/").text
    assert '<div id="classifyBar" class="swapbar" tabindex="-1" hidden>' in page
    assert '<div id="swapBar" class="swapbar" tabindex="-1" hidden>' in page


# ---------------------------------------------------------------- open issues (#90 to #164)

def test_database_csv_export_then_import_gives_back_the_same_text():
    """The apostrophe the export adds before = + - @ is removed by the import (#162)."""
    r = client.post("/api/components", json={"mpn": "-X1 TEST", "manufacturer": "Acme", "description": "=1+1"})
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    exported = client.get("/api/components/export").content
    assert b"'-X1 TEST;Acme;'=1+1" in exported
    assert client.delete(f"/api/components/{cid}").status_code == 204
    r = client.post("/api/components/import", files={"file": ("db.csv", exported)})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    c = client.get("/api/components", params={"q": "X1 TEST"}).json()["items"][0]
    assert (c["mpn"], c["description"]) == ("-X1 TEST", "=1+1")
    from app.reports import csv_unsafe
    assert csv_unsafe("'=1") == "=1" and csv_unsafe("'abc") == "'abc" and csv_unsafe("'") == "'"
    client.delete(f"/api/components/{c['id']}")


def test_analysis_parameters_are_checked_in_plain_words():
    """A bad line key or component id gets a 400 in plain words, not a Python message or a silent guess (#160)."""
    def post(**data):
        return client.post("/api/analyze", files={"file": ("b.csv", BOM_SWAP.encode())}, data=data)
    r = post(classifications='{"abc": {}}')
    assert r.status_code == 400 and r.json()["detail"] == 'classifications parameter: "abc" is not a line number'
    assert post(classifications="{oops").json()["detail"] == "classifications parameter: invalid JSON"
    for subs in ('{"2": true}', '{"2": 1.5}', '{"2": "1"}'):
        r = post(substitutions=subs)
        assert r.status_code == 400 and "must be a whole number" in r.json()["detail"], subs
    for subs in ('{"\uff11": 1}', '{"1_0": 1}', '{" 1": 1}', '{"abc": 1}'):
        r = post(substitutions=subs)
        assert r.status_code == 400 and "is not a line number" in r.json()["detail"], subs
    assert post(substitutions="[1]").json()["detail"] == "substitutions parameter: a JSON object is expected"
    assert post(substitutions="{oops").json()["detail"] == "substitutions parameter: invalid JSON"
    assert post(substitutions='{"2": %d}' % comp_id("NE555P")).status_code == 200


def test_analysis_parameters_with_huge_integers_get_a_400():
    """An integer of more than 4300 digits is a 400 in plain words, not a 500 or a Python message (#217)."""
    c = TestClient(app, raise_server_exceptions=False)
    huge = "9" * 5000
    def post(**data):
        return c.post("/api/analyze", files={"file": ("b.csv", BOM_SWAP.encode())}, data=data)
    for r, name in ((post(substitutions='{"1": %s}' % huge), "substitutions"),
                    (post(classifications='{"1": %s}' % huge), "classifications")):
        assert r.status_code == 400 and r.json()["detail"] == f"{name} parameter: invalid JSON"
    r = post(substitutions='{"%s": 1}' % huge)
    assert r.status_code == 400 and "is not a line number" in r.json()["detail"] and len(r.json()["detail"]) < 100
    r = post(classifications='{"%s": {}}' % huge)
    assert r.status_code == 400 and "is not a line number" in r.json()["detail"] and len(r.json()["detail"]) < 100


def test_sign_up_name_is_checked():
    """A lone surrogate or a control character in the name is a 422, not a 500; so is a NUL in the address (#150)."""
    c = TestClient(app, raise_server_exceptions=False)
    head = {"content-type": "application/json"}
    for name in ("x\\ud800", "a\\u0000b"):
        r = c.post("/api/auth/register", headers=head,
                   content='{"email":"n1@example.test","password":"Zq9!longpassword","name":"%s"}' % name)
        assert r.status_code == 422 and "name" in r.json()["detail"], name
    r = c.post("/api/auth/register", json={"email": "n2@example.test", "password": "Zq9!longpassword", "name": "N" * 81})
    assert r.status_code == 422 and "name" in r.json()["detail"]
    r = c.post("/api/auth/register", headers=head,
               content='{"email":"nul\\u0000@example.test","password":"Zq9!longpassword"}')
    assert r.status_code == 422 and "e-mail" in r.json()["detail"]


def test_modified_bom_never_has_two_replaces_columns():
    """A BOM that already has a "Replaces" column gets "Replaces (2)" for the tool's note (#140)."""
    bom = "Ref;MPN;Manufacturer;Qty;Replaces\nR1;LM358DR;TI;2;old note\n"
    r = client.post("/api/analyze?format=bom", files={"file": ("c.csv", bom.encode())},
                    data={"substitutions": json.dumps({"2": comp_id("AO3400A")})})
    lines = r.content.decode("utf-8-sig").splitlines()
    assert lines[0] == "Ref;MPN;Manufacturer;Qty;Replaces;Replaces (2)"
    assert lines[1] == "R1;AO3400A;AOS;2;old note;LM358DR (TI)"


def test_qualified_compliance_is_not_read_as_compliant():
    """"Partially compliant" and the like need a review; "dérogation" is an exemption (#158)."""
    for value in ("Partially compliant", "Conditionally compliant", "Compliant with restrictions",
                  "Conforme sous réserve", "Partial"):
        assert db.clean_status(value, db.ROHS_STATUSES, "rohs3") == "unknown", value
        assert db.clean_status(value, db.REACH_STATUSES, "reach") == "unknown", value
    for value in ("Conforme avec dérogation", "Compliant with derogation", "Compliant with exemption"):
        assert db.clean_status(value, db.ROHS_STATUSES, "rohs3") == "exemption", value
    assert db.clean_status("Compliant", db.ROHS_STATUSES, "rohs3") == "compliant"
    assert db.clean_status("Not RoHS compliant", db.ROHS_STATUSES, "rohs3") == "non_compliant"
    d = analyze_text("MPN,Manufacturer,RoHS,REACH\nZZ-PART-1,Acme,Partially compliant,Partially compliant\n")
    assert (d["lines"][0]["rohs3"], d["lines"][0]["reach"]) == ("needs_review", "needs_review")


def test_exemption_with_a_past_and_a_future_date_shows_both():
    """Dates per category: the one already passed is not hidden behind the next one (#145)."""
    from datetime import date, timedelta
    past, future = (date.today() - timedelta(days=9)).isoformat(), (date.today() + timedelta(days=200)).isoformat()
    s = ex_mod._status([past, future])
    assert s["kind"] == "expired" and s["next"] == future
    assert s["label"].startswith("Expired on ") and "for some categories" in s["label"] and "(in 200 days)" in s["label"]
    assert ex_mod._status([future])["kind"] == "expiring_soon"
    assert ex_mod._status([past])["kind"] == "expired"


def test_similar_suggestions_show_the_manufacturer_and_link_to_the_component():
    """Two suggestions with the same part number can be told apart (#132)."""
    js = client.get("/static/app.js").text
    assert "l.suggestions.map((s) => `<span class=\"mono\">${compLink(s)}</span>`" in js
    assert "(s.manufacturer ? ` (${esc(s.manufacturer)})` : \"\")" in js


def test_focus_returns_to_the_first_changed_line_after_undo():
    """The two Undo buttons disappear with their banner: the focus goes to the first line changed (#164)."""
    js = client.get("/static/app.js").text
    assert "focusAfter = { line: firstLine(state.classifications) }" in js
    assert "focusAfter = { line: firstLine(state.substitutions) }" in js
    assert "(fallback && $(fallback))" in js


def test_skip_link_to_the_main_content():
    """First Tab stop: a link that moves the focus to <main> without changing the route (#154)."""
    page = client.get("/").text
    body = page.split("<body>", 1)[1].lstrip()
    assert body.startswith('<a class="skip" href="#main">Skip to main content</a>')
    assert '<main id="main" tabindex="-1">' in page
    assert '<div class="tablewrap" tabindex="0" role="region" aria-label="Example result table">' in page
    js, css = client.get("/static/app.js").text, client.get("/static/style.css").text
    assert '$("a.skip").addEventListener("click"' in js and '$("#main").focus();' in js
    assert ".skip:focus { left: 8px;" in css


def test_component_list_status_filters():
    """The database list filters by non-compliant, unknown, SVHC / exemption and controlled ECCN (#112)."""
    def items(status):
        r = client.get("/api/components", params={"status": status, "limit": 1000})
        assert r.status_code == 200, r.text
        return r.json()["items"]
    norms = ("rohs2", "rohs3", "reach")
    assert items("ko") and all("non_compliant" in (c[n] for n in norms) for c in items("ko"))
    assert items("unknown") and all("unknown" in (c[n] for n in norms) for c in items("unknown"))
    assert items("svhc") and all(c["reach"] == "svhc" or "exemption" in (c["rohs2"], c["rohs3"]) for c in items("svhc"))
    assert items("eccn") and all(c["eccn"] not in ("", "EAR99") for c in items("eccn"))
    issues = items("issues")  # unchanged
    assert issues and all({c[n] for n in norms} & {"non_compliant", "unknown", "svhc"} for c in issues)
    assert len(items("")) > len(issues)
    assert client.get("/api/components", params={"status": "nonsense"}).status_code == 422
    page = client.get("/").text
    assert '<select id="compFilter">' in page and 'id="onlyIssues"' not in page


def test_svhc_list_filters_by_reason_and_date_newest_first():
    """Reason and inclusion date filters built from the list; newest inclusions first (#111, #95)."""
    page, js = client.get("/").text, client.get("/static/app.js").text
    assert '<select id="svhcReason"><option value="">Any reason</option></select>' in page
    assert '<select id="svhcSince"><option value="">At any time</option></select>' in page
    assert "function fillSvhcFilters()" in js and "svhcReasons(s).includes(reason)" in js
    assert '.sort((a, b) => (b.date || "").localeCompare(a.date || "") || collator.compare(a.name, b.name))' in js
    # ECHA joins several reasons with a quote mark: the list shows them one per line
    assert "const svhcReasons = (s) => (s.reason || \"\").split('\"')" in js


def test_exemption_list_filters_by_validity():
    """Chips All / Valid / Expiring soon / Expired / No expiry date / Not found, with counts (#94)."""
    page, js = client.get("/").text, client.get("/static/app.js").text
    for kind in ("all", "in_force", "expiring_soon", "expired", "no_date", "unknown"):
        assert f'data-exfilter="{kind}" aria-pressed="' in page, kind
    assert "exemptFilter = chip.dataset.exfilter;" in js and 'c.setAttribute("aria-pressed", on);' in js
    kinds = {e["status"]["kind"] for e in client.get("/api/exemptions").json()["exemptions"]}
    assert kinds <= {"in_force", "expiring_soon", "expired", "no_date", "unknown"}


def test_slash_shortcut_to_the_search_box():
    """"/" focuses the search box of the page shown, Esc clears it (#101)."""
    page, js = client.get("/").text, client.get("/static/app.js").text
    for box in ("lineSearch", "q", "exemptSearch", "svhcSearch", "eccnSearch", "mfrSearch"):
        assert re.search(rf'<input type="search" id="{box}" aria-label="[^"]+" aria-keyshortcuts="/"', page), box
    assert 'if (ev.key !== "/" || ev.ctrlKey || ev.metaKey || ev.altKey || ev.defaultPrevented) return;' in js
    assert 'if ($("dialog[open]")) return;' in js and 'if (ev.key !== "Escape") return;' in js


def test_keyboard_shortcuts_dialog_and_line_keys():
    """"?" opens a list of the shortcuts; j / k / x / Enter work on the lines of an analysis (#177)."""
    page, js, css = client.get("/").text, client.get("/static/app.js").text, client.get("/static/style.css").text
    assert '<dialog id="dlgKeys" class="narrow" aria-labelledby="keysTitle">' in page
    assert 'id="btnKeys"' in page and 'id="kbdStatus" role="status"' in page
    assert '<dt><kbd>j</kbd> / <kbd>k</kbd></dt>' in page
    assert 'if (ev.ctrlKey || ev.metaKey || ev.altKey || ev.defaultPrevented) return;' in js
    assert 'if (typing || $("dialog[open]")) return;' in js
    assert 'ev.key === "?"' in js and 'ev.key === "j" || ev.key === "k"' in js and 'ev.key === "x"' in js
    assert "of ${rows.length}" in js
    assert "#lines tbody tr.kbd-row" in css and "<script>" not in page and ' style="' not in page


def test_analysis_can_be_printed():
    """A print button and a print style sheet: light page, no controls, the lines shown (#102)."""
    page, js, css = client.get("/").text, client.get("/static/app.js").text, client.get("/static/style.css").text
    assert 'id="btnPrint"' in page and '<p class="printonly" id="printHead"></p>' in page
    assert '$("#btnPrint").addEventListener("click", () => window.print());' in js
    assert '"beforeprint"' in js
    assert "@media print {" in css and "@page { size: A4 landscape;" in css
    assert "#lines thead { display: table-header-group; }" in css


def test_analysis_lines_can_be_sorted_copied_and_ticked():
    """Sortable headers (#90), copy of the lines shown (#91), lines ticked as checked (#92)."""
    page, js = client.get("/").text, client.get("/static/app.js").text
    sorts = re.findall(r'<button type="button" class="sortbtn" data-sort="(\w+)">', page)
    assert sorts == ["line", "designator", "quantity", "mpn", "ref", "manufacturer", "match", "rohs2", "rohs3", "reach", "eccn"]
    assert all(f"  {k}: (l) =>" in js for k in ("line", "designator", "quantity", "mpn", "ref", "manufacturer", "match", "eccn"))
    assert "SORT_KEYS[k] = (l) =>" in js
    assert '<select id="lineSort">' in page and 'th.setAttribute("aria-sort"' in js
    assert 'const SEVERITY = ["non_compliant", "needs_review", "svhc", "exemption", "compliant", "dnp"];' in js
    assert 'id="btnCopyLines"' in page and "navigator.clipboard.writeText" in js and "function sheetText(v)" in js
    assert 'data-filter="unchecked"' in page and 'const CHECKED_MEMORY = "rrc-checked-lines";' in js
    assert 'aria-label="Line ${l.line} checked"' in js


def test_toolbar_drop_downs_fit_the_screen_on_a_phone():
    css = client.get("/static/style.css").text.replace("\r\n", "\n")
    phone = css.split("  .toolbar input[type=search] { min-width: 0; width: 100%; }\n")[1].split("\n}\n")[0]
    assert "  .toolbar .left { min-width: 0; }" in phone  # the row may shrink below its widest drop-down
    assert ".toolbar .check { flex: 1 1 100%; min-width: 0; }" in phone  # each filter takes its own row
    assert ".toolbar .check select { flex: 1; min-width: 0; max-width: 100%; text-overflow: ellipsis; }" in phone  # long options are cut


def test_manufacturer_page_returns_to_the_list_when_its_last_component_moves_away():
    js = client.get("/static/app.js").text.replace("\r\n", "\n")
    # afterDbChange reruns route() flagged as a refresh; openManufacturer then leaves for the list on a 404
    assert "refreshingRoute = true;\n    route();" in js
    body = js.split("async function openManufacturer(key) {")[1].split("renderManufacturer();")[0]
    assert 'if (refresh && e.message === "Manufacturer not found")' in body
    assert 'location.hash = "#manufacturers";' in body


def test_eccn_500_series_text_depends_on_category():
    firearms = client.get("/api/eccn/0A501").json()
    assert "firearms" in firearms["explanation"] and "spacecraft" not in firearms["explanation"]
    assert "spacecraft" not in firearms["control_scope"] and "USML" in firearms["control_scope"]
    space = client.get("/api/eccn/9A515").json()
    assert "spacecraft" in space["explanation"]
