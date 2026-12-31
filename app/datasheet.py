"""Extracting a component's information from its PDF datasheet (without AI).

Heuristic approach:
  - text extracted with pypdf (scanned PDFs, with no text, cannot be used here);
  - manufacturer: domain name (www.ti.com...), copyright notice, frequency of known names;
  - part number: part-number-like tokens (letters + digits) scored by frequency, presence on
    page 1, in the PDF title, in the file name or in an ordering table;
  - compliance: sentences mentioning RoHS / 2011/65 / 2015/863 / REACH / SVHC / exemptions.

The result is a proposal: the user reviews it before saving.
A datasheet often says nothing about compliance: the statuses then stay "unknown".
French-language patterns are kept so that French datasheets are also understood.
"""

from __future__ import annotations

import io
import re
from collections import Counter, defaultdict
from pathlib import Path

from .db import ValidationError, loose_mpn, normalize_country, normalize_eccn, normalize_manufacturer


class DatasheetError(ValueError):
    pass


# Display name -> (aliases searched in the text, web domains)
MANUFACTURERS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "Texas Instruments": (("texas instruments",), ("ti.com",)),
    "STMicroelectronics": (("stmicroelectronics", "st microelectronics"), ("st.com",)),
    "Analog Devices": (("analog devices", "linear technology", "maxim integrated"), ("analog.com", "maximintegrated.com", "linear.com")),
    "Microchip": (("microchip technology", "microchip", "atmel"), ("microchip.com", "atmel.com")),
    "NXP": (("nxp semiconductors", "nxp b.v", "nxp"), ("nxp.com",)),
    "onsemi": (("onsemi", "on semiconductor", "semiconductor components industries", "fairchild"), ("onsemi.com", "fairchildsemi.com")),
    "Infineon": (("infineon technologies", "infineon", "international rectifier", "cypress semiconductor"), ("infineon.com", "irf.com", "cypress.com")),
    "Renesas": (("renesas electronics", "renesas", "intersil"), ("renesas.com",)),
    "Nexperia": (("nexperia",), ("nexperia.com",)),
    "Diodes": (("diodes incorporated",), ("diodes.com",)),
    "Vishay": (("vishay intertechnology", "vishay siliconix", "vishay dale", "vishay"), ("vishay.com",)),
    "ROHM": (("rohm semiconductor", "rohm co"), ("rohm.com",)),
    "Toshiba": (("toshiba electronic", "toshiba"), ("toshiba.semicon-storage.com",)),
    "Murata": (("murata manufacturing", "murata electronics", "murata"), ("murata.com",)),
    "TDK": (("tdk corporation", "tdk electronics", "epcos"), ("tdk.com", "tdk-electronics.tdk.com")),
    "Samsung": (("samsung electro-mechanics", "samsung electro mechanics"), ("samsungsem.com",)),
    "Yageo": (("yageo corporation", "yageo"), ("yageo.com",)),
    "KEMET": (("kemet electronics", "kemet"), ("kemet.com",)),
    "Panasonic": (("panasonic industry", "panasonic"), ("panasonic.com", "industrial.panasonic.com")),
    "Wurth Elektronik": (("würth elektronik", "wurth elektronik", "wurth electronics"), ("we-online.com", "we-online.de")),
    "TE Connectivity": (("te connectivity", "tyco electronics"), ("te.com",)),
    "Molex": (("molex",), ("molex.com",)),
    "Amphenol": (("amphenol",), ("amphenol.com",)),
    "Bourns": (("bourns",), ("bourns.com",)),
    "Littelfuse": (("littelfuse",), ("littelfuse.com",)),
    "Abracon": (("abracon",), ("abracon.com",)),
    "Lite-On": (("lite-on technology", "lite-on", "liteon"), ("liteon.com",)),
    "Kingbright": (("kingbright",), ("kingbrightusa.com", "kingbright.com")),
    "Espressif": (("espressif systems", "espressif"), ("espressif.com",)),
    "Nordic Semiconductor": (("nordic semiconductor",), ("nordicsemi.com",)),
    "Silicon Labs": (("silicon laboratories", "silicon labs"), ("silabs.com",)),
    "Coilcraft": (("coilcraft",), ("coilcraft.com",)),
    "Bel Fuse": (("bel fuse",), ("belfuse.com",)),
    "Hirose": (("hirose electric", "hirose"), ("hirose.com",)),
    "JST": (("j.s.t. mfg", "jst mfg"), ("jst-mfg.com", "jst.com")),
    "Phoenix Contact": (("phoenix contact",), ("phoenixcontact.com",)),
    "Omron": (("omron",), ("omron.com",)),
}

# Tokens that look like part numbers but are not
_NOT_MPN = [
    re.compile(p)
    for p in (
        r"^\d+(\.\d+)?(V|MV|KV|A|MA|UA|NA|W|MW|KW|HZ|KHZ|MHZ|GHZ|F|NF|PF|UF|H|NH|UH|MH|K|M|R|Ω|NS|MS|US|PS|S|DB|DBM|PPM|MM|CM|UM|NM|MIL|C|°C|BIT|BITS|KB|MB|GB|KBPS|MBPS|V/US|%)$",
        r"^(ISO|IEC|EN|UL|CSA|JESD|JEDEC|IPC|AEC|MIL|VDE|DIN|TUV|ANSI|IEEE|CISPR|ETSI|RTCA|J-STD)[-\d]",
        r"^(SOT|SOIC|SOP|SSOP|TSSOP|MSOP|QFN|DFN|VQFN|WQFN|UQFN|TQFP|LQFP|QFP|BGA|DIP|PDIP|SO|SOD|SMA|SMB|SMC|TO|DPAK|D2PAK|SC|WLCSP|CSP|LGA|PLCC|HTSSOP|VSSOP|X2SON|SON|USON|WSON)-?\d",
        r"^\d{4}-\d{2}-\d{2}$",
        r"^(19|20)\d{2}$",
        r"^0X[0-9A-F]+$",
        r"^(REV|VER|V)\.?\d",
        r"^(RoHS|ROHS|REACH|SVHC|CAS)\d*$",
        r"^\d+(\.\d+)?[-/]\d+(\.\d+)?$",  # 3.3/5, 1-2
        r"^\d{1,3}(\.\d+)?[A-Z]$",  # 5V, 10K...
        r"^[A-Z]{1,2}\d{1,2}$",  # R1, C10, U2 (designators)
        r"^\d{2,7}-\d{2}-\d$",  # CAS numbers
        r"^PAGE\d",
        r"^\d{2,4}/\d+/(EU|EC|EEC|UE|CE|CEE)$",  # EU legal references: 2011/65/EU, 1907/2006/EC
        r"^EAR99$",  # export control classification numbers
        r"^\d[A-E]\d{3}(\.[A-Z0-9]+)*$",  # 3A991, 5A992.C
        r"^(I2C|I2S|SPI|USB\d?|UART|CAN|LIN|PCIE|DDR\d|LPDDR\d|MIPI|HDMI|SATA|GPIO\d*|ADC\d*|DAC\d*|PWM\d*|ESD|HBM|CDM|MSL\d?|ARM|RISC-V|CORTEX-M\d+|X\d+R|C0G|NP0|X5R|X7R|X7S|Y5V|Z5U|AC|DC)$",
    )
]
_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9\-/#.])[A-Z0-9][A-Z0-9\-/#.+]{2,34}[A-Z0-9#+](?![A-Za-z0-9])")
_ORDER_CONTEXT = re.compile(r"order|part\s*(number|no)|orderable|device\s+(name|marking)|r[ée]f[ée]rence|type\s+number|product\s+id|mpn|marking", re.I)
_COPYRIGHT_RE = re.compile(r"(?:©|\(c\)|copyright)\s*(?:\d{4}\s*[-–]?\s*\d{0,4})?\s*,?\s*([A-Za-zÀ-ÿ][\w&.,'\- ]{2,60})", re.I)

_EXEMPTION_CODE = re.compile(r"\b(\d{1,2}\s?\(\s?[a-e]\s?\)(?:\s?[-–]?\s?(?:I{1,3}|IV|V|VI{0,3}))?)", re.I)


def _text_pages(data: bytes) -> tuple[list[str], dict]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover
        raise DatasheetError("The pypdf module is required to read PDFs (pip install pypdf)") from exc
    if not data.startswith(b"%PDF"):
        raise DatasheetError("The file is not a PDF")
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception as exc:
                raise DatasheetError("Password-protected PDF") from exc
        pages = []
        for page in reader.pages[:60]:  # very long datasheets: only the first 60 pages are read
            try:
                pages.append(page.extract_text() or "")
            except Exception:
                pages.append("")
        meta = {}
        if reader.metadata:
            for key in ("title", "author", "subject", "creator"):
                val = getattr(reader.metadata, key, None)
                if val:
                    meta[key] = str(val).strip()
        meta["page_count"] = len(reader.pages)
    except DatasheetError:
        raise
    except Exception as exc:
        raise DatasheetError(f"Unreadable PDF: {exc}") from exc
    return pages, meta


def _lines(pages: list[str]) -> list[tuple[int, str]]:
    out = []
    for i, text in enumerate(pages, start=1):
        for line in text.splitlines():
            line = re.sub(r"\s+", " ", line).strip()
            if line:
                out.append((i, line))
    return out


def _snippet(page: int, line: str) -> dict:
    return {"page": page, "text": line[:240]}


# ------------------------------------------------------------------ manufacturer

def detect_manufacturer(pages: list[str], meta: dict, lines: list[tuple[int, str]]) -> tuple[list[dict], list[dict]]:
    full = "\n".join(pages)
    low = full.lower()
    scores: Counter = Counter()
    evidence: dict[str, dict] = {}

    for name, (aliases, domains) in MANUFACTURERS.items():
        for d in domains:
            m = re.search(r"(?:www\.|https?://|@)(?:[\w-]+\.)*" + re.escape(d) + r"\b", low)
            if m:
                scores[name] += 12
                evidence.setdefault(name, {"page": _page_of(pages, m.start()), "text": f"website: {full[m.start():m.end()]}"})
        for a in aliases:
            hits = list(re.finditer(r"(?<![a-z])" + re.escape(a) + r"(?![a-z])", low))
            if hits:
                # Capped so that a heavily repeated name does not dominate everything
                scores[name] += min(len(hits), 10) * (2 if len(a) > 6 else 1)
                h = hits[0]
                evidence.setdefault(name, {"page": _page_of(pages, h.start()), "text": _around(full, h.start(), h.end())})

    for m in _COPYRIGHT_RE.finditer(full):
        holder = m.group(1).lower()
        for name, (aliases, _) in MANUFACTURERS.items():
            if any(holder.startswith(a) or a in holder for a in aliases):
                scores[name] += 8
                evidence[name] = {"page": _page_of(pages, m.start()), "text": _around(full, m.start(), m.end())}

    author = (meta.get("author", "") + " " + meta.get("creator", "")).lower()
    for name, (aliases, _) in MANUFACTURERS.items():
        if any(a in author for a in aliases):
            scores[name] += 6

    ranked = [{"value": n, "score": s} for n, s in scores.most_common(5) if s > 0]
    ev = [evidence[ranked[0]["value"]]] if ranked and ranked[0]["value"] in evidence else []
    return ranked, ev


def _page_of(pages: list[str], offset: int) -> int:
    pos = 0
    for i, p in enumerate(pages, start=1):
        pos += len(p) + 1
        if offset < pos:
            return i
    return len(pages)


def _around(text: str, start: int, end: int, width: int = 80) -> str:
    s = text[max(0, start - width) : end + width]
    return re.sub(r"\s+", " ", s).strip()


# ------------------------------------------------------------------ part number

def _is_mpn_like(tok: str) -> bool:
    if not (4 <= len(tok) <= 36):
        return False
    if not re.search(r"[A-Z]", tok) or not re.search(r"\d", tok):
        return False
    return not any(p.match(tok) for p in _NOT_MPN)


def detect_mpn(pages: list[str], meta: dict, lines: list[tuple[int, str]], filename: str) -> tuple[list[dict], list[dict]]:
    scores: Counter = Counter()
    first_seen: dict[str, tuple[int, str]] = {}
    title = (meta.get("title", "") + " " + meta.get("subject", "")).upper()
    stem = loose_mpn(Path(filename or "").stem)

    for page, line in lines:
        order_ctx = bool(_ORDER_CONTEXT.search(line))
        for m in _TOKEN_RE.finditer(line):
            tok = m.group(0).rstrip(".")
            if not _is_mpn_like(tok):
                continue
            scores[tok] += 1
            if page == 1:
                scores[tok] += 2
            if order_ctx:
                scores[tok] += 3
            first_seen.setdefault(tok, (page, line))

    for tok in list(scores):
        lt = loose_mpn(tok)
        if tok in title:
            scores[tok] += 10
        if stem and len(stem) >= 4:
            if lt == stem:
                scores[tok] += 25
            elif lt.startswith(stem) or stem.startswith(lt):
                scores[tok] += 8
        # Families (LM358) and orderable variants (LM358DR) reinforce each other
        if len(lt) >= 5:
            family = sum(1 for o in scores if o != tok and loose_mpn(o).startswith(lt))
            scores[tok] += min(family, 5)

    ranked = [{"value": t, "score": s} for t, s in scores.most_common(8)]
    ev = []
    if ranked:
        p, l = first_seen[ranked[0]["value"]]
        ev.append(_snippet(p, l))
    return ranked, ev


# ------------------------------------------------------------------ description

_DESC_SKIP = re.compile(r"datasheet|data sheet|product specification|www\.|http|©|copyright|rev(ision)?\b|page \d|\d{4}-\d{2}|all rights|confidential|preliminary", re.I)


def detect_description(pages: list[str], meta: dict, lines: list[tuple[int, str]], mpn: str) -> tuple[str, list[dict]]:
    mpn_l = loose_mpn(mpn)

    def clean(text: str) -> str:
        t = text
        if mpn:
            t = re.sub(re.escape(mpn) + r"[A-Z0-9\-/#]*", "", t, flags=re.I)
        t = _TOKEN_RE.sub(lambda m: "" if _is_mpn_like(m.group(0)) else m.group(0), t)
        t = re.sub(r"\s{2,}", " ", t).strip(" -–—,:;|")
        return t

    for key in ("subject", "title"):
        v = meta.get(key, "")
        c = clean(v)
        if len(c.split()) >= 3 and not _DESC_SKIP.search(c) and loose_mpn(c) != mpn_l:
            return c[:160], [{"page": 0, "text": f"PDF metadata “{key}”: {v[:200]}"}]

    page1 = [(p, l) for p, l in lines if p == 1][:40]
    for p, l in page1:
        c = clean(l)
        words = c.split()
        letters = sum(ch.isalpha() for ch in c)
        if 3 <= len(words) <= 16 and 15 <= len(c) <= 140 and letters / max(len(c), 1) > 0.6 and not _DESC_SKIP.search(c):
            if c.endswith(".") and len(words) > 10:
                continue  # running text sentence, not a title
            return c, [_snippet(p, l)]
    return "", []


# ------------------------------------------------------------------ compliance

_ROHS_NEG = re.compile(r"\b(not|non)[\s-]*rohs|rohs[\s-]*non[\s-]*compliant|not\s+(be\s+)?(rohs[\s-]*)?compliant\s+(with|to)\s+rohs|non[\s-]*conforme?\s+(à\s+la\s+)?rohs|(does\s+not|doesn['’]t|do\s+not|don['’]t|did\s+not|fails?\s+to)\s+(comply|conform)\s+(with|to)\s+(the\s+)?(eu\s+)?rohs|no\s+longer\s+(rohs[\s-]*compliant|compl(y|iant)\s+(with|to)\s+(the\s+)?(eu\s+)?rohs)", re.I)
# "RoHS compliant: No" (a value at the end of its line)
_ROHS_NEG_LINE = re.compile(r"rohs[\s\w-]{0,20}?\s*[:=]\s*(no|n|non|(not|non)[\s-]*compliant)\s*[.;,)]*\s*$", re.I)
# A single RoHS directive negated inside a sentence that mentions several of them:
# "RoHS 2011/65/EU compliant; 2015/863 not compliant".
# Same clause only: a negation after "compliant" or about REACH is not about the directive.
_ROHS3_NEG = re.compile(r"2015\s*/\s*863(?:(?!compl|reach)[^.,;]){0,40}?(?:not\s+(?:be\s+)?(?:rohs\s+)?compliant|(?:compliant|compliance)\s*[:=]\s*no\b)", re.I)
_ROHS2_NEG = re.compile(r"2011\s*/\s*65(?:(?!compl|reach)[^.,;]){0,40}?(?:not\s+(?:be\s+)?(?:rohs\s+)?compliant|(?:compliant|compliance)\s*[:=]\s*no\b)", re.I)
_ROHS3 = re.compile(r"2015\s*/\s*863|rohs\s*[-]?\s*(3|iii)\b|\b10\s+(eu\s+)?(rohs\s+)?(restricted\s+)?substances|four\s+phthalates|4\s+phtalates", re.I)
_ROHS2 = re.compile(r"2011\s*/\s*65|rohs\s*[-]?\s*(2|ii)\b", re.I)
_ROHS_POS = re.compile(r"rohs[\s-]*(compliant|conforme?|conformity|compliance|certified|:?\s*(yes|y)\b)|rohs\s*(&|and)\s*green|compl(y|ies|iant)\s+(with\s+)?(the\s+)?(eu\s+)?rohs|meets?\s+(the\s+)?(eu\s+)?rohs|conforme?s?\s+(à|a)\s+(la\s+)?(directive\s+)?rohs|rohs\s+directive", re.I)
_ROHS_BARE = re.compile(r"^\W*rohs\W*$", re.I)  # "• RoHS" bullet alone in a feature list
_EXEMPT = re.compile(r"(?<!not\s)(?<!non\s)(?<!non-)exempt", re.I)
_LEAD_FREE = re.compile(r"pb[\s-]*free|lead[\s-]*free|sans\s+plomb|green\s+(product|package)|halogen[\s-]*free", re.I)
_REACH = re.compile(r"\bREACH\b|1907\s*/\s*2006|\bSVHC\b")
# ("SVHC ...: no / none" in the same clause; not "n": it starts "N,N-dimethylformamide", an SVHC)
_REACH_FREE = re.compile(r"svhc[\s-]*free|\bno\s+svhc|free\s+(of|from)\s+svhc|does\s+not\s+contain\s+(any\s+)?(substances?\s+of\s+very\s+high\s+concern|svhc)|(below|less\s+than|<|under|not\s+exceed(ing)?|n'exc[eè]de\s+pas)\s*0[.,]1\s*%|aucune\s+svhc|sans\s+svhc|svhc(?:[^.,;:=]|\d[.,]\d){0,30}[:=]\s*(none|no)\b", re.I)
_REACH_POS = re.compile(r"reach[\s-]*(compliant|conforme?|:?\s*yes\b)|compl(y|ies|iant)\s+with\s+(the\s+)?reach|conforme?s?\s+(au\s+r[èe]glement\s+)?reach", re.I)
_REACH_SVHC = re.compile(r"contains?\s+(the\s+following\s+)?(svhc|substances?\s+of\s+very\s+high\s+concern)|svhc.{0,60}(above|exceed(s|ing)?|greater\s+than|>)\s*0[.,]1|an\s+svhc|contient.{0,40}svhc", re.I)
_REACH_NEG = re.compile(r"not\s+reach[\s-]*compliant|reach[\s\w-]{0,20}?\s*[:=]\s*(not|non)[\s-]*compliant\s*[.;,)]*\s*$|non[\s-]*reach[\s-]*compliant|reach[\s-]*(compliant|compliance)?\s*:?\s*(no|non)\s*[.;,)]*\s*$|(does\s+not|doesn['’]t|do\s+not|don['’]t|did\s+not|fails?\s+to)\s+(comply|conform)\s+(with|to)\s+(the\s+)?(eu\s+)?reach|no\s+longer\s+(reach[\s-]*compliant|compl(y|iant)\s+(with|to)\s+(the\s+)?(eu\s+)?reach)|not\s+compliant\s+(with|to)\s+(the\s+)?(eu\s+)?reach", re.I)


def detect_compliance(lines: list[tuple[int, str]]) -> tuple[dict, dict, list[str]]:
    # Work on 2-line windows: sentences are often split across lines.
    windows = []
    for i, (p, l) in enumerate(lines):
        nxt = lines[i + 1][1] if i + 1 < len(lines) and lines[i + 1][0] == p else ""
        windows.append((p, l, f"{l} {nxt}"))

    ev: dict[str, list[dict]] = defaultdict(list)
    res = {"rohs2": "unknown", "rohs3": "unknown", "reach": "unknown", "rohs_exemptions": "", "svhc_list": ""}
    notes: list[str] = []
    flags = Counter()
    exemptions: list[str] = []
    svhc_names: list[str] = []

    def add(field: str, p: int, l: str):
        if len(ev[field]) < 3 and all(e["text"] != l[:240] for e in ev[field]):
            ev[field].append(_snippet(p, l))

    for p, l, w in windows:
        has_rohs = re.search(r"rohs|2011\s*/\s*65|2015\s*/\s*863", w, re.I)
        if has_rohs:
            if _ROHS3_NEG.search(w):
                flags["rohs3_neg"] += 1
                add("rohs3", p, l)
            if _ROHS2_NEG.search(w):
                flags["rohs2_neg"] += 1
                add("rohs2", p, l)
            if _ROHS_NEG.search(w) or _ROHS_NEG_LINE.search(l):
                flags["rohs_neg"] += 1
                add("rohs2", p, l)
            else:
                if _ROHS3.search(w):
                    flags["rohs3"] += 1
                    add("rohs3", p, l)
                if _ROHS2.search(w):
                    flags["rohs2"] += 1
                    add("rohs2", p, l)
                if _ROHS_POS.search(w) or _ROHS_BARE.match(l):
                    flags["rohs_pos"] += 1
                    add("rohs2", p, l)
            if _EXEMPT.search(w):
                codes = [re.sub(r"\s+", "", c) for c in _EXEMPTION_CODE.findall(w)]
                if codes:
                    flags["exempt"] += 1
                    exemptions += [c for c in codes if c not in exemptions]
                    add("rohs_exemptions", p, l)
        elif _EXEMPT.search(w) and re.search(r"annex\s+iii|annexe\s+iii|exemption\s+\d", w, re.I):
            codes = [re.sub(r"\s+", "", c) for c in _EXEMPTION_CODE.findall(w)]
            if codes:
                flags["exempt"] += 1
                exemptions += [c for c in codes if c not in exemptions]
                add("rohs_exemptions", p, l)
        if _LEAD_FREE.search(w):
            flags["lead_free"] += 1
        if _REACH.search(w):
            if _REACH_NEG.search(l) or _REACH_NEG.search(w):
                flags["reach_neg"] += 1
                add("reach", p, l)
            elif _REACH_FREE.search(w):
                flags["reach_pos"] += 1
                add("reach", p, l)
            elif _REACH_SVHC.search(w):
                flags["reach_svhc"] += 1
                add("reach", p, l)
                for name in re.findall(r"(lead|plomb|cadmium|DEHP|DBP|BBP|DIBP|boric acid|diboron trioxide|lead titanate|lead monoxide|silicon dioxide|CAS\s*(?:No\.?)?\s*\d{2,7}-\d{2}-\d)", w, re.I):
                    if name.lower() not in [s.lower() for s in svhc_names]:
                        svhc_names.append(name)
            elif _REACH_POS.search(w):
                flags["reach_pos"] += 1
                add("reach", p, l)
            else:
                flags["reach_mention"] += 1
                add("reach", p, l)

    # --- RoHS
    if flags["rohs_neg"]:
        res["rohs2"] = res["rohs3"] = "non_compliant"
        notes.append("The datasheet states RoHS non-compliance")
    elif flags["rohs3"] or flags["rohs2"] or flags["rohs_pos"]:
        res["rohs2"] = "compliant"
        if flags["rohs3"]:
            res["rohs3"] = "compliant"
        else:
            notes.append("RoHS mentioned without referring to Directive (EU) 2015/863: RoHS 3 left “unknown”, to be confirmed")
        if flags["exempt"]:
            res["rohs2"] = "exemption"
            if res["rohs3"] == "compliant":
                res["rohs3"] = "exemption"
    elif flags["lead_free"]:
        notes.append("Only “lead-free / Pb-free / green” mentions were found: not enough to conclude on RoHS")
    if flags["rohs3_neg"] and not flags["rohs_neg"]:
        res["rohs3"] = "non_compliant"
        notes.append("The datasheet states that Directive (EU) 2015/863 is not complied with")
    if flags["rohs2_neg"] and not flags["rohs_neg"]:
        res["rohs2"] = "non_compliant"
        notes.append("The datasheet states that Directive 2011/65/EU is not complied with")
    # An exemption is only meaningful when the part is otherwise declared compliant.
    if exemptions and res["rohs2"] != "non_compliant" and res["rohs3"] != "non_compliant":
        res["rohs_exemptions"] = ", ".join(exemptions)

    # --- REACH
    if flags["reach_neg"]:
        res["reach"] = "non_compliant"
    elif flags["reach_svhc"]:
        res["reach"] = "svhc"
        if svhc_names:
            res["svhc_list"] = ", ".join(svhc_names)
    elif flags["reach_pos"]:
        res["reach"] = "compliant"
    elif flags["reach_mention"]:
        notes.append("REACH is mentioned without a clear status: check the manufacturer's declaration")

    if all(res[k] == "unknown" for k in ("rohs2", "rohs3", "reach")):
        notes.append("No compliance information found: see the manufacturer's RoHS/REACH declaration")
    return res, dict(ev), notes


# ------------------------------------------------------------------ export / customs

_ECCN_LINE = re.compile(r"\b(?:US\s*|EU\s*)?ECCN\b\s*(?:code|number|no\.?|n°)?\s*[:=\-]?\s*(EAR\s?99|\d[A-E]\d{3}(?:\.[a-z0-9]+)*)", re.I)
_COO_LINE = re.compile(
    r"(?:country\s+of\s+origin|countries\s+of\s+origin|\bCOO\b|pays\s+d['’]origine|origin)\s*[:=\-]\s*([A-Za-zÀ-ÿ][A-Za-zÀ-ÿ .'\-]{1,40}?)(?=\s*(?:[,;|/()]|$|\s{2,}))"
    r"|\bmade\s+in\s+([A-Z][A-Za-z .\-]{1,30}?)(?=\s*(?:[,;|/().]|$))"
    r"|\bfabriqu[ée]\s+en\s+([A-Za-zÀ-ÿ][A-Za-zÀ-ÿ .\-]{1,30}?)(?=\s*(?:[,;|/().]|$))",
    re.I,
)


def detect_export(lines: list[tuple[int, str]]) -> tuple[dict, dict, list[str]]:
    res = {"eccn": "", "country_of_origin": ""}
    ev: dict[str, list[dict]] = {}
    notes: list[str] = []
    eccns: list[str] = []
    countries: list[str] = []
    for p, l in lines:
        for m in _ECCN_LINE.finditer(l):
            try:
                code = normalize_eccn(m.group(1))
            except ValidationError:
                continue
            if code and code not in eccns:
                eccns.append(code)
                ev.setdefault("eccn", []).append(_snippet(p, l))
        for m in _COO_LINE.finditer(l):
            raw = next(g for g in m.groups() if g)
            try:
                code = normalize_country(raw.strip(" .-"))
            except ValidationError:
                continue
            if code and code not in countries:
                countries.append(code)
                ev.setdefault("country_of_origin", []).append(_snippet(p, l))
    if eccns:
        res["eccn"] = eccns[0]
        if len(eccns) > 1:
            notes.append(f"Several ECCNs mentioned ({', '.join(eccns)}): check the one for the exact part number")
    if countries:
        res["country_of_origin"] = countries[0]
        if len(countries) > 1:
            notes.append(f"Several countries of origin mentioned ({', '.join(countries)}): depends on the manufacturing site")
    return res, ev, notes


# ------------------------------------------------------------------ entry point

def extract(data: bytes, filename: str = "") -> dict:
    pages, meta = _text_pages(data)
    lines = _lines(pages)
    text_chars = sum(len(p) for p in pages)
    warnings: list[str] = []
    if text_chars < 200:
        warnings.append("The PDF contains very little text (scanned document?): automatic extraction is limited")

    mpn_cands, mpn_ev = detect_mpn(pages, meta, lines, filename)
    mfr_cands, mfr_ev = detect_manufacturer(pages, meta, lines)
    mpn = mpn_cands[0]["value"] if mpn_cands else ""
    manufacturer = mfr_cands[0]["value"] if mfr_cands else ""
    description, desc_ev = detect_description(pages, meta, lines, mpn)
    compliance, comp_ev, notes = detect_compliance(lines)
    export, export_ev, export_notes = detect_export(lines)
    notes += export_notes

    if len(mpn_cands) > 1 and mpn_cands[1]["score"] >= mpn_cands[0]["score"] * 0.8:
        notes.insert(0, "Several possible part numbers: check the exact part number (orderable variant)")

    evidence = {"mpn": mpn_ev, "manufacturer": mfr_ev, "description": desc_ev, **comp_ev, **export_ev}
    return {
        "method": "heuristic",
        "fields": {
            "mpn": mpn,
            "manufacturer": manufacturer,
            "description": description,
            **compliance,
            **export,
            "source": f"Datasheet {filename}".strip(),
        },
        "candidates": {"mpn": mpn_cands, "manufacturer": mfr_cands},
        "evidence": evidence,
        "notes": notes,
        "warnings": warnings,
        "pages": meta.get("page_count", len(pages)),
        "text_chars": text_chars,
        "manufacturer_norm": normalize_manufacturer(manufacturer),
    }
