"""Analysis engine: matches each BOM line against the database and computes compliance."""

from __future__ import annotations

import difflib
import sqlite3
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from .db import (
    REACH_STATUSES,
    ROHS_STATUSES,
    ValidationError,
    clean_status,
    eccn_is_controlled,
    loose_mpn,
    normalize_manufacturer,
    normalize_mpn,
    row_to_dict,
)
from .exemptions import describe as describe_exemption
from .exemptions import normalize_key as normalize_exemption_key
from .exemptions import split_codes
from .tables import BomLine, ColumnMapping

NORMS = ("rohs2", "rohs3", "reach")
NORM_LABELS = {"rohs2": "RoHS 2", "rohs3": "RoHS 3", "reach": "REACH"}
STATUS_LABELS = {"compliant": "compliant", "exemption": "compliant with exemption", "svhc": "SVHC > 0.1 %",
                 "non_compliant": "non-compliant", "unknown": "unknown"}

# Match quality
MATCH_EXACT = "exact"            # same MPN + manufacturer
MATCH_MPN = "mpn"                # same MPN, no manufacturer in the BOM
MATCH_MPN_OTHER_MFR = "mpn_other_manufacturer"  # same MPN, different manufacturer -> needs review
MATCH_LOOSE = "close"            # identical except for punctuation (e.g. "LM358-DR" vs "LM358DR")
MATCH_PREFIX = "partial"         # common prefix (different packaging suffix) -> needs review
MATCH_AMBIGUOUS = "ambiguous"    # several possible candidates
MATCH_NONE = "not_found"

RELIABLE_MATCHES = {MATCH_EXACT, MATCH_MPN, MATCH_LOOSE}

# Verdict of a line for one regulation
OK = "compliant"
OK_EXEMPTION = "exemption"   # RoHS: compliant with exemption
SVHC = "svhc"                # REACH: SVHC > 0.1 % (information duty)
KO = "non_compliant"
CHECK = "needs_review"       # missing information or uncertain match
SKIPPED = "dnp"


@dataclass
class LineResult:
    line: int
    designator: str
    quantity: str
    bom_mpn: str
    bom_manufacturer: str
    bom_description: str
    dnp: bool
    match: str
    component: dict | None
    rohs2: str
    rohs3: str
    reach: str
    rohs2_inferred: bool = False
    rohs3_inferred: bool = False
    exemptions: str = ""
    svhc_list: str = ""
    suggestions: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    original_mpn: str = ""
    original_manufacturer: str = ""
    from_bom: list[str] = field(default_factory=list)  # regulations whose status comes from the BOM
    internal_ref: str = ""
    # Why each "needs review" status was given: lines with the same reason can be classified together
    review: dict[str, str] = field(default_factory=dict)
    manual: list[str] = field(default_factory=list)  # regulations classified by hand (see apply_classifications)
    expiring_exemptions: list[str] = field(default_factory=list)  # RoHS exemptions expiring within a year


def declared_statuses(line: BomLine) -> tuple[dict[str, str], list[str]]:
    """RoHS / REACH statuses declared in the BOM, normalised. Returns (known statuses, error notes)."""
    declared, notes = {}, []
    for n in NORMS:
        raw = getattr(line, n, "")
        if not raw:
            continue
        try:
            status = clean_status(raw, REACH_STATUSES if n == "reach" else ROHS_STATUSES, n)
        except ValidationError:
            notes.append(f"Unrecognised {NORM_LABELS[n]} status in the BOM: “{raw}”")
            continue
        if status != "unknown":
            declared[n] = status
    return declared, notes


def _unrecognised(line: BomLine) -> dict[str, str]:
    """Statuses written in the BOM that cannot be understood: {regulation: raw value}."""
    out = {}
    for n in NORMS:
        raw = getattr(line, n, "")
        try:
            clean_status(raw, REACH_STATUSES if n == "reach" else ROHS_STATUSES, n)
        except ValidationError:
            out[n] = raw
    return out


def _set_review(res: LineResult, reason) -> None:
    """Record the reason of each "needs review" status of the line (reason: regulation -> text)."""
    for n in NORMS:
        if getattr(res, n) == CHECK:
            res.review[n] = reason(n)


def _candidates(conn: sqlite3.Connection, line: BomLine) -> tuple[str, list[dict]]:
    mpn_n = normalize_mpn(line.mpn)
    mpn_l = loose_mpn(line.mpn)
    mfr_n = normalize_manufacturer(line.manufacturer)
    if not mpn_n:
        return MATCH_NONE, []

    def fetch(sql: str, params) -> list[dict]:
        return [row_to_dict(r) | {"_mfr_norm": r["manufacturer_norm"]} for r in conn.execute(sql, params)]

    def by_mfr(rows: list[dict]) -> list[dict]:
        return [r for r in rows if mfr_n and _mfr_equal(r["_mfr_norm"], mfr_n)]

    exact = fetch("SELECT * FROM components WHERE mpn_norm = ?", (mpn_n,))
    if exact:
        same = by_mfr(exact)
        if same:
            return MATCH_EXACT, same[:1]
        if not mfr_n:
            return (MATCH_MPN, exact) if len(exact) == 1 else (MATCH_AMBIGUOUS, exact)
        return MATCH_MPN_OTHER_MFR, exact

    if mpn_l:
        loose = fetch("SELECT * FROM components WHERE mpn_loose = ?", (mpn_l,))
        if loose:
            same = by_mfr(loose) or (loose if not mfr_n else [])
            if len(same) == 1:
                return MATCH_LOOSE, same
            return MATCH_AMBIGUOUS, loose

    # Prefix: the BOM has a packaging suffix (e.g. "-TR", "/NOPB") missing from the database, or the reverse.
    if len(mpn_l) >= 6:
        rows = fetch(
            "SELECT * FROM components WHERE (? LIKE mpn_loose || '%' AND length(mpn_loose) >= 6) "
            "OR (mpn_loose LIKE ? || '%')",
            (mpn_l, mpn_l),
        )
        if rows:
            same = by_mfr(rows) or (rows if not mfr_n else [])
            if same:
                same.sort(key=lambda r: -difflib.SequenceMatcher(None, mpn_l, loose_mpn(r["mpn"])).ratio())
                return MATCH_PREFIX, same[:5]

    return MATCH_NONE, []


def _mfr_equal(a: str, b: str) -> bool:
    if a == b:
        return True
    # Accept "texas instruments" vs "texas instruments incorporated", etc.
    return bool(a and b) and (a.startswith(b + " ") or b.startswith(a + " "))


def _suggest(conn: sqlite3.Connection, mpn: str, all_mpns: list[tuple[int, str, str]], n: int = 3) -> list[dict]:
    target = loose_mpn(mpn)
    if not target:
        return []
    scored = []
    for cid, m, mfr in all_mpns:
        ratio = difflib.SequenceMatcher(None, target, loose_mpn(m)).ratio()
        if ratio >= 0.7:
            scored.append((ratio, cid, m, mfr))
    scored.sort(reverse=True)
    return [{"id": cid, "mpn": m, "manufacturer": mfr, "score": round(r, 2)} for r, cid, m, mfr in scored[:n]]


def _line_status(status: str, norm: str) -> str:
    if status == "compliant":
        return OK
    if status == "exemption":
        return OK_EXEMPTION
    if status == "svhc":
        return SVHC
    if status == "non_compliant":
        return KO
    return CHECK


def analyze_line(conn: sqlite3.Connection, line: BomLine, all_mpns) -> LineResult:
    res = LineResult(
        line=line.line,
        designator=line.designator,
        quantity=line.quantity,
        bom_mpn=line.mpn,
        internal_ref=line.internal_ref,
        bom_manufacturer=line.manufacturer,
        bom_description=line.description or line.value,
        dnp=line.dnp,
        match=MATCH_NONE,
        component=None,
        rohs2=CHECK,
        rohs3=CHECK,
        reach=CHECK,
        original_mpn=line.original_mpn,
        original_manufacturer=line.original_manufacturer,
    )
    if line.original_mpn:
        res.notes.append(f"Replaces {line.original_mpn}" + (f" ({line.original_manufacturer})" if line.original_manufacturer else ""))
    if line.dnp:
        res.rohs2 = res.rohs3 = res.reach = SKIPPED
        res.match = "-"
        res.notes.append("Component not populated (DNP): excluded from the analysis")
        return res
    if not line.mpn:
        res.notes.append("No manufacturer part number in the BOM")
        _set_review(res, lambda n: "No manufacturer part number in the BOM")
        return res

    match, cands = _candidates(conn, line)
    res.match = match
    for c in cands:
        c.pop("_mfr_norm", None)
    declared, declared_notes = declared_statuses(line)
    res.notes.extend(declared_notes)
    bad = _unrecognised(line)

    def unrecognised(n: str) -> str:
        return f"value in the BOM not recognised: “{bad[n]}”"

    def use_declared(reason: str) -> None:
        for n, status in declared.items():
            setattr(res, n, _line_status(status, n))
            res.from_bom.append(n)
        if declared:
            res.notes.append(f"Statuses taken from the BOM ({reason}): " + ", ".join(NORM_LABELS[n] for n in declared))
        # RoHS 3 includes RoHS 2: the same inferences as for the components of the database
        if "rohs2" not in declared and declared.get("rohs3") in ("compliant", "exemption"):
            res.rohs2 = _line_status(declared["rohs3"], "rohs2")
            res.rohs2_inferred = True
            res.notes.append("RoHS 2 inferred from the RoHS 3 compliance declared in the BOM")
        if "rohs3" not in declared and declared.get("rohs2") == "non_compliant":
            res.rohs3 = KO
            res.rohs3_inferred = True
            res.notes.append("RoHS 3 inferred from the RoHS 2 non-compliance declared in the BOM")

    if match == MATCH_NONE:
        res.notes.append("Part number not in the database")
        res.suggestions = _suggest(conn, line.mpn, all_mpns)
        use_declared("component not in the database")
        _set_review(res, lambda n: f"Not in the database, {unrecognised(n)}" if n in bad
                    else "Not in the database, no status in the BOM")
        return res
    if match == MATCH_AMBIGUOUS:
        res.notes.append("Several components match: specify the manufacturer in the BOM")
        res.suggestions = [{"id": c["id"], "mpn": c["mpn"], "manufacturer": c["manufacturer"]} for c in cands[:5]]
        use_declared("several possible components in the database")
        _set_review(res, lambda n: f"Several matching components, {unrecognised(n)}" if n in bad
                    else "Several components of the database match")
        return res

    comp = cands[0]
    res.component = comp
    statuses = {n: comp[n] for n in NORMS}
    conflicts = {}
    for n, status in declared.items():
        if statuses[n] == "unknown":
            statuses[n] = status
            res.from_bom.append(n)
            res.notes.append(f"{NORM_LABELS[n]} taken from the BOM (unknown in the database)")
        elif statuses[n] != status:
            conflicts[n] = (status, statuses[n])
            res.notes.append(f"{NORM_LABELS[n]}: the BOM declares “{STATUS_LABELS[status]}”, "
                             f"the database says “{STATUS_LABELS[statuses[n]]}”: needs review")

    # RoHS 3 (EU 2015/863) = RoHS 2 (2011/65/EU) + 4 phthalates: some statuses can be inferred.
    if statuses["rohs2"] == "unknown" and statuses["rohs3"] in ("compliant", "exemption"):
        statuses["rohs2"] = statuses["rohs3"]
        res.rohs2_inferred = True
        res.notes.append("RoHS 2 inferred from RoHS 3 compliance")
    if statuses["rohs3"] == "unknown" and statuses["rohs2"] == "non_compliant":
        statuses["rohs3"] = "non_compliant"
        res.rohs3_inferred = True
        res.notes.append("RoHS 3 inferred from RoHS 2 non-compliance")

    for n in NORMS:
        setattr(res, n, CHECK if n in conflicts else _line_status(statuses[n], n))
    unknown = [NORM_LABELS[n] for n in NORMS if statuses[n] == "unknown"]
    if unknown:
        res.notes.append(f"Status unknown in the database: {', '.join(unknown)}")
    res.exemptions = comp.get("rohs_exemptions", "")
    res.svhc_list = comp.get("svhc_list", "")

    if match not in RELIABLE_MATCHES:
        # Uncertain match: "compliant" statuses become "needs review".
        for n in NORMS:
            if getattr(res, n) in (OK, OK_EXEMPTION, SVHC):
                setattr(res, n, CHECK)
        if match == MATCH_MPN_OTHER_MFR:
            res.notes.append(
                f"Part number found but for another manufacturer ({comp['manufacturer']}): check the source"
            )
        elif match == MATCH_PREFIX:
            res.notes.append(f"Partial match with {comp['mpn']} (different suffix): check")
        res.suggestions = [{"id": c["id"], "mpn": c["mpn"], "manufacturer": c["manufacturer"]} for c in cands[:5]]
    if res.exemptions and OK_EXEMPTION in (res.rohs2, res.rohs3):
        _exemption_notes(res)
    if eccn_is_controlled(comp.get("eccn", "")):
        res.notes.append(f"ECCN {comp['eccn']}: component subject to export control, check licences")

    def reason(n: str) -> str:
        if n in conflicts:
            bom, base = conflicts[n]
            return f"The BOM declares “{STATUS_LABELS[bom]}”, the database says “{STATUS_LABELS[base]}”"
        if statuses[n] != "unknown":  # known status, but uncertain match
            return ("Part number found for another manufacturer" if match == MATCH_MPN_OTHER_MFR
                    else "Partial match (different suffix)")
        return f"Unknown in the database, {unrecognised(n)}" if n in bad else "Unknown in the database"

    _set_review(res, reason)
    if res.reach == SVHC:
        res.notes.append("Contains an SVHC > 0.1 %: information duty (REACH art. 33) and SCIP notification")
    return res


# Statuses that can be given by hand to a "needs review" line
MANUAL_STATUSES = {"rohs2": (OK, OK_EXEMPTION, KO), "rohs3": (OK, OK_EXEMPTION, KO), "reach": (OK, SVHC, KO)}


def parse_classifications(data: object) -> dict[int, dict[str, str]]:
    """Validate {"<line>": {"rohs3": "compliant", ..., "mpn": "<part number reviewed>"}}. Raises ValueError."""
    if not isinstance(data, dict):
        raise ValueError("a JSON object is expected")
    out: dict[int, dict[str, str]] = {}
    for line, statuses in data.items():
        if not (line.isascii() and line.isdigit() and len(line) <= 9):  # int() would also take "١", "1_0" or " 1"
            raise ValueError(f'"{line[:20]}" is not a line number')
        if not isinstance(statuses, dict):
            raise ValueError(f"line {line}: an object is expected")
        for n, status in statuses.items():
            if n == "mpn":
                if not isinstance(status, str):
                    raise ValueError(f"line {line}: the part number must be a string")
                continue
            if n not in MANUAL_STATUSES or status not in MANUAL_STATUSES[n]:
                raise ValueError(f"line {line}: invalid status {status!r} for {n!r}")
        out[int(line)] = dict(statuses)
    return out


def apply_classifications(results: list[LineResult], classifications: dict[int, dict[str, str]]) -> None:
    """Statuses given by hand to "needs review" lines (analysis only: the database is unchanged).

    A classification only applies while the line still needs review: if the database has changed since,
    its answer is kept. It also applies only to the part that was reviewed ("mpn"): when another part takes
    the line (replacement by an equivalent, other part number column), the new part is judged on its own.
    """
    for r in results:
        entry = classifications.get(r.line) or {}
        reviewed = entry.get("mpn")
        if reviewed is not None and normalize_mpn(reviewed) != normalize_mpn(r.bom_mpn):
            continue
        for n, status in entry.items():
            if n == "mpn" or getattr(r, n) != CHECK:
                continue
            setattr(r, n, status)
            r.manual.append(n)
            r.notes.append(f"{NORM_LABELS[n]} classified by hand: {STATUS_LABELS[status]} "
                           f"(needed review: {r.review.get(n, 'unknown reason')})")


def _exemption_notes(res: LineResult) -> None:
    """Notes on the RoHS exemptions of a line: expiry within a year (counted in the summary) or date passed,
    otherwise a reminder to check the expiry date."""
    others = []
    seen_codes = set()
    for code in split_codes(res.exemptions):
        key = normalize_exemption_key(code)
        if key in seen_codes:
            continue
        seen_codes.add(key)
        d = describe_exemption(code)
        name, status = (d["code"] if d["found"] else code), d["status"]
        if status["kind"] == "expiring_soon":
            res.expiring_exemptions.append(name)
            res.notes.append(f"RoHS exemption {name}: {status['label'][0].lower()}{status['label'][1:]}")
        elif status["kind"] == "expired":
            res.notes.append(f"RoHS exemption {name}: {status['label'][0].lower()}{status['label'][1:]}")
        else:
            others.append(code)
    if others:
        res.notes.append(f"RoHS exemption: {', '.join(others)} (check its expiry date)")


def _global_verdict(values: list[str], norm: str) -> str:
    counted = [v for v in values if v != SKIPPED]
    if not counted:
        return CHECK
    if KO in counted:
        return KO
    if CHECK in counted:
        return CHECK
    if norm == "reach" and SVHC in counted:
        return SVHC
    if OK_EXEMPTION in counted:
        return OK_EXEMPTION
    return OK


def analyze(conn: sqlite3.Connection, lines: list[BomLine], mapping: ColumnMapping | None = None, filename: str = "",
            classifications: dict[int, dict[str, str]] | None = None) -> dict:
    all_mpns = [(r["id"], r["mpn"], r["manufacturer"]) for r in conn.execute("SELECT id, mpn, manufacturer FROM components")]
    results = [analyze_line(conn, l, all_mpns) for l in lines]
    if classifications:
        apply_classifications(results, classifications)

    summary = {}
    for n in NORMS:
        vals = [getattr(r, n) for r in results]
        summary[n] = {"verdict": _global_verdict(vals, n), "counts": dict(Counter(vals))}
    matches = Counter(r.match for r in results)

    # Export / customs: on populated components identified in the database
    known = [r.component for r in results if r.component and not r.dnp]
    export = {
        "eccn_controlled": sum(1 for c in known if eccn_is_controlled(c.get("eccn", ""))),
        "eccn_ear99": sum(1 for c in known if c.get("eccn") == "EAR99"),
        "eccn_unknown": sum(1 for c in known if not c.get("eccn")),
        "countries": dict(Counter(c["country_of_origin"] for c in known if c.get("country_of_origin")).most_common()),
        "country_unknown": sum(1 for c in known if not c.get("country_of_origin")),
    }
    overall_values = [summary[n]["verdict"] for n in NORMS]
    overall = KO if KO in overall_values else CHECK if CHECK in overall_values else OK

    return {
        "filename": filename,
        "analyzed_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "database_size": len(all_mpns),
        "mapping": mapping.to_dict() if mapping else None,
        "summary": {
            "lines": len(results),
            "dnp": sum(r.dnp for r in results),
            "found": sum(1 for r in results if r.match in RELIABLE_MATCHES),
            "uncertain": sum(1 for r in results if r.match in (MATCH_MPN_OTHER_MFR, MATCH_PREFIX, MATCH_AMBIGUOUS)),
            "not_found": matches.get(MATCH_NONE, 0),
            "substituted": sum(1 for r in results if r.original_mpn),
            "classified": sum(1 for r in results if r.manual),
            # Populated lines relying on a RoHS exemption that expires within a year, and those exemptions
            "exemptions_expiring": {
                "lines": sum(1 for r in results if r.expiring_exemptions and not r.dnp),
                "codes": sorted({c for r in results if not r.dnp for c in r.expiring_exemptions}),
            },
            "overall": overall,
            "export": export,
            **summary,
        },
        "lines": [asdict(r) for r in results],
    }
