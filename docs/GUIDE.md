# Technical guide — RoHS 2 / RoHS 3 / REACH Checker

A tool that analyses an electronic bill of materials (BOM) and determines, line by line and then for the whole
board, compliance with **RoHS 2** (2011/65/EU), **RoHS 3** (EU 2015/863) and **REACH** (EC 1907/2006),
based on a server-side component database.

## Getting started

```bash
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python cli.py seed          # loads 129 demo components
.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Then open http://localhost:8000 (API documentation: http://localhost:8000/docs). To change the database
locally, start the server with `RRC_OPEN_EDITING=1`, or set `RRC_ADMIN_EMAIL` to your address and sign up with it. The home page presents the
tool; its "Try with an example BOM" button analyses [`examples/bom_example.csv`](../examples/bom_example.csv),
served at `/examples/bom_example.csv`.

> ⚠ The demo data (`data/seed_components.csv`) is there to try the tool:
> - 26 example components (source "DEMO - to be checked", 3 of them fictitious `DEMO-…`);
> - 103 common components collected from the distributor LCSC on 6 November 2026 (source "LCSC Cxxxx"):
>   RoHS 2 / RoHS 3 from the certificate published by LCSC (RoHS 3 left "unknown" without a RoHS 3 certificate),
>   ECCN from the LCSC product page; REACH and RoHS exemptions are not published by this distributor and stay
>   "unknown" / empty.
>
> For a statement of compliance, rely on the manufacturers' declarations.

## How it works

1. **Reading the BOM**: CSV/TXT (`;` `,` tab separator detected, UTF-8 or Windows-1252) or Excel `.xlsx`, `.xlsm`, `.xlsb`, `.xls`
   (97-2003). The format is recognised from the content of the file, not from its extension: an `.xls` file
   that is really an HTML table or a text file, as many web and ERP exports are, is read too. Line endings of
   every system are accepted (Windows, Linux, CR alone as saved by Excel for Mac). In a workbook, hidden sheets
   are skipped and the visible sheet with the most recognised column names is read (then the active sheet), so a
   cover or revision sheet placed first does not get in the way.
   The header row and the columns are detected automatically (English and French names:
   *Manufacturer Part Number*, *MPN*, *Manufacturer*, *Designator*, *Qty*, *DNP*, *Référence fabricant*, *Repères*…).
   An **internal reference** (company part number: *Internal ref*, *CPN*, *Code article*…) is shown in its own
   column of the results and of the exports.
   KiCad's "Reference" column is recognised as a designator if it holds `R1, C2…`.
   The BOM exports of the main EDA tools are read as they come, with an example of each in `examples/`:
   KiCad 8+ "Export BOM" (`Refs`, `Qty`, `DNP` and the symbols' `Manufacturer` / `MPN` fields,
   [`bom_kicad.csv`](../examples/bom_kicad.csv)), Altium Designer ActiveBOM (`Manufacturer 1`,
   `Manufacturer Part 1`; the supplier columns are not taken for part numbers, [`bom_altium.csv`](../examples/bom_altium.csv))
   and EAGLE / Fusion `bom.ulp` (`Parts` for the designators, `MF` / `MPN` attributes,
   [`bom_eagle.csv`](../examples/bom_eagle.csv)).
   RoHS 2, RoHS 3 and REACH statuses declared in the BOM are also recognised ("RoHS" alone = RoHS 3), including
   the wording of distributors and PLM tools (`Compliant(YES)`, `ROHS3 Compliant`, `RoHS Compliant by Exemption`,
   `Not RoHS Compliant`, `REACH Unaffected`, `Contains SVHC`…).
   **Column mapping**: if the manufacturer part number is not detected, a dialog opens to choose the column
   for each field and the header row (`0` = file without a header); the "Columns and statuses…" button opens
   it too. A file that cannot be read, is empty or has nothing below its header gives a plain message instead,
   since there are no columns to choose. It shows the effect of each change on the first 3 lines and the result of the reading (part number
   found in the database or not). The choice is kept in the history.
   **Status values**: the same dialog lists the RoHS / REACH values written in the file (`Compliant(YES)`,
   `Conforme`, `TBD`…) with their number of lines and the meaning recognised automatically, which can be changed:
   compliant, with exemption, non-compliant, contains an SVHC, or *not accepted* (as if no status were given).
   The RoHS choices apply to the RoHS 2 and RoHS 3 columns; the case of the value does not matter. They are
   remembered in the browser and applied to the next BOMs and database imports, and kept with each analysis in
   the history. When the report has values that are not recognised, a banner offers to choose their meaning
   (lines given a status by hand since are no longer counted).
2. **Matching against the database**, from most to least reliable:
   | Match | Rule | Status used |
   |---|---|---|
   | Exact | same part number + same manufacturer (aliases handled: TI, ST, ON Semi…) | database status |
   | Part number only | same part number, no manufacturer in the BOM | database status |
   | Close | identical except for punctuation (`LM358-DR` = `LM358DR`) | database status |
   | Other manufacturer / Partial (packaging suffix) / Ambiguous | | **Needs review** |
   | Not found | + suggestions of similar part numbers | **Needs review** |

   Statuses declared in the BOM: the database is authoritative. A status that is unknown in the database is
   completed by the BOM, a disagreement gives **Needs review** (with both values in the notes), and a component
   that is missing or ambiguous takes the BOM statuses. These statuses are marked "from the BOM" on screen and
   in the exports.
3. **Verdict** per regulation: *Non-compliant* if one line is, otherwise *Needs review* if information is
   missing, otherwise *Compliant* (flagging RoHS exemptions and REACH SVHCs above 0.1 %).
   **Statuses given by hand**: clicking a *Needs review* status shows why the line needs review and lets you
   give it a status. The other lines that need review for the same reason (for example the same unrecognised
   value in the BOM, whatever its case) are offered in the same dialog. These statuses only apply to the analysis: they are marked
   "by hand" on screen and in the exports and kept in the history, while the component database is unchanged.
   Components that are not populated (DNP) are excluded.
   A pie chart per regulation shows the breakdown of the statuses: clicking a slice or a legend row shows only
   the lines with that status for that regulation (for example "RoHS 3: Non-compliant"); clicking it again, or
   the chip shown in the filter bar, shows all the lines.
   Since RoHS 3 includes RoHS 2 (+ 4 phthalates), a RoHS 3 compliant component is inferred RoHS 2 compliant
   when that status is missing.

## Statuses in the database

| Field | Values |
|---|---|
| `rohs2`, `rohs3` | `compliant`, `exemption`, `non_compliant`, `unknown` |
| `reach` | `compliant` (no SVHC above 0.1 %), `svhc` (SVHC above 0.1 %: information duty under art. 33 / SCIP), `non_compliant`, `unknown` |

On import, the values `Yes/Compliant/OK` and `No/Not compliant` are also accepted, as well as their French
equivalents (`Oui`, `Conforme`, `Non`, `Non conforme`, `Inconnu`).
Other fields: `mpn`, `manufacturer`, `description`, `rohs_exemptions`, `svhc_list`, `eccn`,
`country_of_origin`, `source`, `last_checked`.

Up to v1.1.0, statuses were stored in French (`conforme`, `non_conforme`, `inconnu`…). A database created with
those versions is converted automatically the first time it is opened, including the verdicts kept in the
BOM history.

### Export and customs

| Field | Content | Examples |
|---|---|---|
| `eccn` | Export Control Classification Number (US EAR / EU dual-use list). Empty = unknown | `EAR99`, `5A992.c`, `3A991.a.1` |
| `country_of_origin` | Country of origin, stored as an ISO 3166-1 alpha-2 code. Empty = unknown | `CN`, `MY`, `DE` |

- The ECCN is normalised (`5a992.C` becomes `5A992.c`) and rejected if its format is not valid.
- The country can be entered as an ISO code or spelled out, in English or French ("Germany", "Malaisie");
  it is stored as a code. A two-letter code must be an assigned ISO code: `UK` is stored as `GB`, and a code
  that does not exist (`XX`) is refused.
- In the BOM analysis: "ECCN / Origin" column, "Controlled ECCN" filter, a note on every line whose ECCN is
  not EAR99, and a summary (controlled and unknown ECCNs, breakdown of countries of origin), also in the
  Excel export.
- Databases created before these fields existed get the two new columns (empty) automatically at start-up.

## Manufacturers

"Manufacturers" tab: list of the manufacturers in the database, with the number of components, the
RoHS 3 / REACH status, the controlled ECCNs, the headquarters country and the website.

Every manufacturer name (Database tab, manufacturer page, BOM analysis) links to its page:
- website and headquarters country (offered by default for known manufacturers, can be edited) and free notes
  (compliance contact, link to the RoHS/REACH declarations…);
- statistics: components in the database, share of RoHS 3 compliant ones, SVHCs, controlled or unknown ECCNs,
  countries of origin of the components;
- list of its components in the database, with direct access to their record.

Spelling variants are grouped: "TI", "Texas Instruments" and "Texas Instruments Inc." lead to the same page.
Each page has its own address (`#manufacturer/texas instruments`), usable as a direct link; the address accepts
any of these spellings (`#manufacturer/TI`), and so does the API.

## Accounts and BOM history

"Sign in" button at the top right: sign in or create an account (e-mail, password of at least 8 characters,
optional name).

**Forgotten password**: "Forgot your password?" under the sign-in form (when the server sends e-mails) sends a
link to choose a new one. The link works once, within 60 minutes, and only the SHA-256 hash of its token is
stored. The form answers the same way for every address, so it does not reveal which ones have an account; at
most 3 links wait at the same time for one account, requests are limited to 10 per hour from the same client
address and go through the captcha when it is on. Choosing the new password signs the user in and signs the
account out of every other session. On a server that sends no e-mail, the administrator sets a new password
with `python cli.py set-password <email>`.

Once signed in, every analysed BOM is saved in **"My latest BOMs"** (Analysis tab): original file, chosen
columns, replacements by equivalents and verdicts. Changing the columns or replacing a line updates the same
entry. "Reopen" reruns the analysis against the current database: statuses may have changed since. A replacement
whose component has been deleted from the database since is dropped, with a note saying which line it was. The 20 most
recent analyses are kept per user; everyone only sees their own BOMs.

### Limiting sign-ups

Two optional protections, each turned on by environment variables (setup on Render:
[DEPLOY.md](DEPLOY.md#optional-protect-sign-ups)):

- **E-mail confirmation**: the account only exists once its owner opens the link received by e-mail (valid
  24 hours) and enters the password chosen at sign-up. Until then, signing in is refused with a message that
  explains why. E-mails go through the [Brevo](https://www.brevo.com) API (`RRC_BREVO_API_KEY`,
  `RRC_MAIL_FROM`), over HTTPS, so it works where outgoing SMTP is blocked (Render's free plan).
- **Captcha**: a [Cloudflare Turnstile](https://www.cloudflare.com/application-services/products/turnstile/)
  box on the sign-up form (`RRC_TURNSTILE_SITE_KEY`, `RRC_TURNSTILE_SECRET_KEY`). The server checks each token
  with Cloudflare before creating anything.

Safeguards:
- each sign-up attempt keeps its own password, and its link only works with that password: someone who signs
  up first with another person's address cannot take the account over;
- the e-mail does not contain the name typed in the form, so the form cannot be used to send text of one's
  own to someone else's mailbox;
- sign-up does not reveal which addresses have an account: the answer is the same for an address that
  already has one, and its owner receives an e-mail saying so instead of a link (without e-mail
  confirmation, the account is created at once, so an address already taken has to be refused);
- at most 3 pending confirmation e-mails per address, and 10 sign-ups per hour from the same client address
  (an address the visitor cannot choose: see `FORWARDED_ALLOW_IPS` and `RRC_CLIENT_IP_HEADER` below);
- the link's token is in the address fragment (`#confirm/…`): it never reaches the server logs, the interface
  removes it from the address bar at once, and only its SHA-256 hash is stored.

Without these variables, sign-up works as before: the account is created and signed in at once.

Security:
- passwords hashed with scrypt (random salt per account), never stored in clear text;
- 30-day session in an `HttpOnly`, `SameSite=Lax` cookie (and `Secure` over HTTPS); only the SHA-256 hash of
  the token is stored in the database;
- failed sign-ins block attempts for 15 minutes after 5 for the same address (guessing one account's
  password) or 10 from the same client address (one password tried against many accounts); signing in
  successfully does not reset the client's count;
- changing the database needs an account approved by the administrator (see below);
- every answer carries a `Content-Security-Policy` (scripts, styles and requests from the site itself only,
  plus the Turnstile captcha from `challenges.cloudflare.com`; no inline code; the pages cannot be framed by
  another site), `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin` and,
  over HTTPS, `Strict-Transport-Security`. The Docker image does not send the `server` header;
- an upload over the limit (10 MB, 30 MB for a PDF datasheet) is refused before it is read: from its declared
  size, or as it arrives when the size is not given. It is never loaded into memory.

### Changing the database

Browsing and BOM analysis are open to everyone. Adding, editing or importing components, editing manufacturer
pages, exemption and ECCN notes, confirming equivalences and extracting datasheets are reserved for:
- the **administrator**: the account whose address is `RRC_ADMIN_EMAIL`, with no daily limit; it is also the
  only one that can delete components;
- the accounts the administrator **approved**. A signed-in user clicks "Request edit access" in the Database
  tab; the administrator receives an e-mail with a link (valid 7 days) to approve or refuse, and the user is
  told the answer by e-mail. One request per day at most. The link only works together with the
  administrator's session: whoever opens it signed out, or signed in with another account, is asked to sign
  in with the administrator's account first, so a forwarded e-mail does not let anyone else decide.

An approved account can add `RRC_DAILY_ADDITIONS` new components per 24 hours (default 20), through the form,
a PDF datasheet or an import. An import that would go over the limit is refused as a whole. Edits of existing
components are not limited.

Text fields have a length limit, in the forms and in the API (422 beyond it): 200 characters for names, part
numbers and codes, 1,000 for lists of exemptions or SVHCs, 5,000 for descriptions and notes. A row of an import
that goes over it is reported as an error.

Without `RRC_ADMIN_EMAIL`, accounts can be approved from the command line (`python cli.py approve <e-mail>`).
`RRC_OPEN_EDITING=1` lets anyone change the database without an account, for development or a private server.

For a server that other people can reach, serve the application over **HTTPS** (for example behind a reverse
proxy) so that passwords and cookies are not sent in clear text. Saved BOMs are stored in the SQLite database
(`data/components.db`).

## RoHS exemptions

"RoHS exemptions" tab: exemptions used by the database components, with the substances concerned, the validity
("expires on …", "in N days") and the components / manufacturers.
Every exemption code shown in the application (Database tab, BOM analysis) links to its page:
- **official text** of the exemption and its **scope and dates**, taken from the consolidated text of
  Directive 2011/65/EU on EUR-Lex (English version, Annexes III and IV, 163 exemptions,
  `data/rohs_exemptions.json`);
- dates mentioned, highlighted once passed, and a reminder of Article 5(5) (an exemption remains valid while
  a renewal application submitted in time is being examined);
- upcoming consolidated version already published (changes planned for the exemption);
- links to EUR-Lex, components concerned (with access to equivalents to prepare for an expiry), editable notes.
  An exemption with notes is listed even if no component uses it; emptying the notes removes it from the list.

In the BOM analysis, a line relying on an exemption that expires within a year gets the note "RoHS exemption
7(c)-I: expires on 30 June 2027 (in N days)", and one whose date has passed says so. The summary counts the lines
relying on an exemption that expires within a year and lists those exemptions, also in the Summary sheet of the
Excel export.
  A code that is not in the annexes can only be annotated while a component uses it.

Codes are recognised in several spellings (`7(c)-I`, `7 c)-I`, `7c-I`); prefix with `IV-` for Annex IV.
Updating the official text when a new consolidated version is published:

```bash
.venv\Scripts\python tools\extract_rohs_exemptions.py 20260701 20270813
```
(available versions: https://eur-lex.europa.eu/legal-content/EN/ALL/?uri=CELEX:32011L0065)

## SVHC (REACH Candidate List)

"SVHC" tab: the substances of very high concern of the REACH Candidate List published by ECHA, with their EC
and CAS numbers, their date of inclusion, the reason for inclusion and the number of database components that
contain them (501 substances, latest inclusion on 4 February 2026, `data/svhc_candidate_list.json`). A
substance's page lists those components. A component is linked to a substance when its SVHC
list gives the substance's CAS number, its abbreviation (`DEHP`) or its English name. A name or abbreviation
that the text says is absent (`no lead`, `without DEHP`, `Cadmium free`) is not linked; a CAS number always is.

ECHA's site does not let scripts download the list. To update it after new inclusions (about twice a year),
export the table of https://echa.europa.eu/candidate-list-table from a browser (Excel or CSV), then:

```bash
.venv\Scripts\python tools\extract_svhc_candidate_list.py candidate-list.xlsx
```

Without this file, the tab says the list is not loaded; the rest of the application works as before.

## Component page

Clicking a part number (Database tab, manufacturer, exemption and SVHC pages, BOM analysis, equivalents)
opens the component's page (`#component/<id>`): identification, ECCN with its explanation, country of origin,
source, and for RoHS 2, RoHS 3 and REACH the status with its meaning, a reminder of what the regulation
requires, the exemptions used (official text and validity) and the SVHC declared, linked to the Candidate List.

## ECCN codes

"ECCN codes" tab: list of the codes in the database (controlled ones first), with the field, the number of
components and the manufacturers. Every ECCN code shown in the application links to its page:
- **breakdown of the code**: category (e.g. 3 = Electronics), product group (A = systems, equipment and
  components), reason for control derived from the number (0xx Wassenaar, 1xx MTCR, 2xx NSG, 3xx Australia
  Group, 5xx/6xx space/military items, 9xx US unilateral controls / anti-terrorism) and sub-paragraph;
- **official heading** of the entry, taken from the Commerce Control List (`data/ccl_headings.json`,
  622 entries extracted from the eCFR, public domain);
- **links to the official definition** on the eCFR (US government website): Commerce Control List
  (15 CFR part 774, Supplement No. 1) and Commerce Country Chart (15 CFR part 738); for EAR99, 15 CFR 734.3(c);
- database components with this code, editable title and notes. A code with a title or notes is listed even
  if no component uses it; emptying both removes it from the list.

The summary by category / group / reason is indicative: only the official definition is authoritative.
To update the headings, rerun the extraction from the eCFR API
(`/api/versioner/v1/full/<date>/title-15.xml?part=774&appendix=Supplement No. 1 to Part 774`).

## Equivalents from other manufacturers

The "Equivalents" button of a BOM line or of a component (Database tab, manufacturer, exemption and SVHC
pages, component page) opens the list of similar components **from other manufacturers** in the database,
with their RoHS 2 / RoHS 3 / REACH statuses and their ECCN. The button shows how many were found, like a
notification counter.

- **Similarity** computed from the descriptions: component type, value (Ω, F, H, Hz, V), package, rated
  voltage and current, dielectric, tolerance, channel (MOSFET). The common points and the differences
  ("lower voltage", "different package"…) are shown for each suggestion. A different value (10 kΩ versus
  100 Ω) excludes the candidate.
- For complex components (microcontrollers, DC-DC converters, generic transceivers), sharing the same type is
  not enough: only **confirmed equivalents** are offered.
- **Confirmed equivalences**: "Confirm the equivalence" button; they always come first, in both directions.
- **Replacement in the BOM**: "Use in the BOM" replaces the line and reruns the analysis. Replaced lines are
  highlighted; a banner lets you undo the replacements or **download the modified BOM** (CSV with all the
  original columns and a "Replaces" column, named "Replaces (2)" if your file already has one). The cells of your file come back as they were (`-5V` and `+3.3V`
  stay as written); only a cell starting with `=` or `@` gets a leading apostrophe so that a spreadsheet does not
  run it as a formula, and so do the cells the app writes. The Excel/CSV report exports also give the original part
  number.

Suggestions are leads: check the pinout, the footprint and the detailed characteristics on the datasheet
before confirming a replacement.

## Keyboard shortcuts

Press `?` (or use the "Keyboard shortcuts" link at the bottom of the page) for the list. `/` goes to the search
box of the page and `Esc` clears it. In the lines of a BOM analysis, `j` / `k` move to the next / previous line (the
line in focus is outlined and announced, for example "Line 12, 12 of 240"), `x` ticks or unticks "checked" on it and
`Enter` opens its component page. Shortcuts are ignored while you type in a field or with a dialog open.

## Feeding the database

- **Web interface**: "Component database" tab (add, edit, CSV/XLSX import, export). The search box looks
  for the typed text in the part number, manufacturer and description, ignoring case and accents ("Würth" finds
  "Wurth Elektronik"); a part number is also found whatever its punctuation (`lm 358` finds `LM358DR`).
  From a report, the "+ Add to database" button prefills a part number that was not found.
- **Manual entry**: "+ Add" button, then fill in the fields.
- **From a PDF datasheet**: "From a PDF datasheet" button, or drop the PDF into the record.
  The fields are prefilled (and highlighted), with the datasheet excerpts and the page number that justify
  each value. **Nothing is saved without review**: correct the fields, then click "Save".
  If the component already exists, the existing record is offered.
- **Bulk import**: a CSV/XLSX file with the columns above. In the interface, the column mapping dialog opens
  before the import: columns to use, header row, and a line-by-line simulation (new, changed with the old and
  new value, unchanged, error), without writing anything.
  Uniqueness key: part number + manufacturer. On an existing component, only the fields mapped to a column
  and filled in are changed (a missing column or an empty cell does not replace the value in the database).
  "Last checked" dates are stored as `YYYY-MM-DD`; they can be written `DD/MM/YYYY`, `DD-MM-YYYY`, `DD.MM.YYYY`
  (day first) or `YYYY-MM-DD`, and a value that is not a date, or that is in the future, is refused.
  ```bash
  .venv\Scripts\python cli.py import my_database.xlsx
  ```

### Datasheet extraction

Two methods, chosen automatically:

| Method | When | What it does |
|---|---|---|
| **Automatic rules** (default) | always available, offline | reads the PDF text: manufacturer (website, copyright), part number (frequency, page 1, ordering table, file name), description (title), mentions of RoHS / 2011/65 / 2015/863 / exemptions / REACH / SVHC, ECCN and country of origin ("ECCN: EAR99", "Country of Origin: Malaysia", "Made in Japan") |
| **AI (Claude)** | if `ANTHROPIC_API_KEY` is set on the server | sends the PDF to the model, which also reads tables and scanned PDFs; missing fields are completed by the rules; automatic fallback to the rules on error |

Caution rules applied in both cases:
- "Pb-free", "green" or "lead-free" alone are not enough to conclude RoHS compliance.
- RoHS 3 is only marked compliant if the datasheet cites (EU) 2015/863, RoHS 3 or the 10 substances;
  a plain "RoHS" mention only counts for RoHS 2.
- Many datasheets do not give compliance: the statuses then stay "unknown".
  The manufacturer's declaration of conformity remains the reference source.

Variables: `ANTHROPIC_API_KEY` (enables the AI), `RRC_AI=off` (disables the AI), `RRC_AI_MODEL`
(model, default `claude-opus-5-5`). With the AI, the PDF is sent to the Anthropic API.

## Command line

```bash
.venv\Scripts\python cli.py analyze examples\bom_example.csv -o report.xlsx
.venv\Scripts\python cli.py analyze bom.csv --server http://server:8000      # through the remote server
.venv\Scripts\python cli.py analyze bom.csv --mapping "{\"mpn\": \"Part Number\"}"
.venv\Scripts\python cli.py approve someone@example.com      # let an account change the local database
.venv\Scripts\python cli.py revoke someone@example.com       # remove this right
.venv\Scripts\python cli.py set-password someone@example.com # new password for an account (asked twice)
.venv\Scripts\python cli.py import components.csv --server http://server:8000 --email me@example.com
```
Exit code: `0` compliant, `1` needs review, `2` non-compliant (usable in continuous integration).

`mapping` format (API and command line): `{"mpn": "Item code", "manufacturer": "__none__", "_header_row": 3}`.
`__none__` ignores a wrongly detected field; `_header_row` is the number of the header row (`0` = no header).

## REST API

| Method | Route | Purpose |
|---|---|---|
| POST | `/api/analyze?format=json\|xlsx\|csv\|bom` | analyse a BOM (`file`, optional `mapping`, `substitutions` and `classifications` = statuses given by hand; `save=1` or `history_id` for the history when signed in); `bom` returns the modified BOM |
| GET | `/api/components?q=&status=issues&limit=&offset=` | search (`q` at most 200 characters) |
| GET/POST/PUT/DELETE | `/api/components[/{id}]` | manage a component |
| POST | `/api/components/import` | bulk import (`file`, optional `mapping`) |
| POST | `/api/table/preview?kind=bom\|components` | preview of a file: detected columns, offered fields, result of the reading (BOM) or simulation of the import (saves nothing) |
| POST | `/api/datasheet/extract?method=auto\|heuristic\|ai` | proposes a component's fields from its PDF datasheet (saves nothing) |
| GET | `/api/components/export` | CSV export of the database |
| GET | `/api/components/{id}/alternatives` | equivalents from other manufacturers for a component |
| GET | `/api/components/{id}/sheet` | component page: record, exemptions, ECCN, SVHC linked to the Candidate List |
| GET | `/api/alternatives?mpn=&manufacturer=&description=` | equivalents for a part number not in the database |
| POST / DELETE | `/api/components/{id}/equivalents[/{other_id}]` | confirm / remove an equivalence |
| POST | `/api/auth/register`, `/api/auth/login`, `/api/auth/logout` | create an account (202 when sign-ups are confirmed by e-mail, also for an address that already has an account), sign in (429 after too many failures), sign out |
| POST | `/api/auth/confirm` | confirm a sign-up (token of the e-mailed link + password) and sign in |
| POST | `/api/auth/password-reset/request` | e-mail a link to choose a new password (202, the same answer for every address; 503 when the server sends no e-mail) |
| POST | `/api/auth/password-reset` | choose a new password (token of the e-mailed link + password) and sign in |
| GET | `/api/auth/config` | sign-up settings: e-mail confirmation on or off, captcha site key |
| GET | `/api/auth/me` | signed-in user and their rights: `can_edit`, `is_admin`, `additions_left` (`null` otherwise) |
| POST | `/api/edit-access/request` | ask the administrator for the right to change the database (e-mail sent) |
| POST | `/api/edit-access/lookup`, `/api/edit-access/review` | signed-in administrator only (401 / 403 otherwise): request of a review link / approve or refuse it |
| GET | `/api/history` | latest BOMs analysed by the signed-in user |
| GET / DELETE | `/api/history/{id}/file`, `/api/history/{id}` | original file of a BOM / deletion |
| GET | `/api/exemptions` | RoHS exemptions used by the database components |
| GET/PUT | `/api/exemptions/{code}` | an exemption's page (official text, dates, components) / notes |
| GET | `/api/svhc` | REACH Candidate List, with the number of database components per substance |
| GET | `/api/svhc/{id}` | a substance of the Candidate List and the components that contain it |
| GET | `/api/health` | is the site working: `{"status": "ok"}`, or 503 when the database does not answer |
| GET | `/api/eccn` | ECCN codes in the database, with their explanation |
| GET/PUT | `/api/eccn/{code}` | a code's page (breakdown, official heading, eCFR links, components) / title and notes |
| GET | `/api/manufacturers` | list of manufacturers and their statistics |
| GET/PUT | `/api/manufacturers/{key}` | a manufacturer's page (information + components) / edit the information |
| GET | `/api/countries` | recognised country codes and their names |
| GET | `/api/stats` | statistics |

## Server deployment

Step-by-step guide for a free Render web service over HTTPS: [DEPLOY.md](DEPLOY.md) (configuration in [`render.yaml`](../render.yaml)).

**When the site is not working**: if the server does not answer (stopped, hosting down, no answer within 2
minutes), if its database is unavailable (HTTP 503) or if it hits an unexpected error (HTTP 500), a red banner
at the top of the page says that the site is not working and checks `/api/health` every 30 seconds; it
disappears as soon as the site answers again. Server errors are answered in JSON with an `X-Error-Kind` header
(`database` or `server`) and logged. When the page itself cannot be loaded, the host's own error page is shown.

- `RRC_DB_PATH`: path of the SQLite database (default `data/components.db`).
- `RRC_ADMIN_EMAIL`: administrator's address. This account can change the database and approves the edit
  access requests of the other accounts, received by e-mail (see "Changing the database").
- `RRC_DAILY_ADDITIONS`: new components an approved account can add per 24 hours (default 20).
- `RRC_OPEN_EDITING=1`: anyone can change the database, without an account (development, private server).
- `FORWARDED_ALLOW_IPS`: behind a reverse proxy, the proxy's addresses or networks, whose `X-Forwarded-*`
  headers are trusted (uvicorn setting): the visit is then seen over HTTPS, and the visitor's address is the
  rightmost `X-Forwarded-For` entry that is not one of them. Avoid `*`: uvicorn then takes the leftmost
  entry, which the visitor writes, and the per-address limits no longer hold (a warning is logged at
  start-up). `render.yaml` lists the private networks of Render's internal proxies.
- `RRC_CLIENT_IP_HEADER`: header that holds the visitor's address, set by an edge proxy that refuses or
  overwrites a value sent by the visitor (`CF-Connecting-IP` behind Cloudflare, set by `render.yaml`). Only
  set it when every request goes through that proxy: otherwise visitors could write it themselves.
- `RRC_BREVO_API_KEY`, `RRC_MAIL_FROM`: Brevo API key and sender address verified in Brevo; turn on the
  e-mail confirmation of sign-ups.
- `RRC_MAIL_LOG=1`: for development, confirmation e-mails are written to the server log instead of being
  sent (this also turns on the e-mail confirmation).
- `RRC_PUBLIC_URL`: address used in the e-mailed links (default: `RENDER_EXTERNAL_URL` on Render, otherwise
  the address of the request). When it starts with `https://`, the session cookie is always marked `Secure`.
- `RRC_TURNSTILE_SITE_KEY`, `RRC_TURNSTILE_SECRET_KEY`: Cloudflare Turnstile keys; turn on the captcha.
  Cloudflare's test keys (`1x00000000000000000000AA` and `1x0000000000000000000000000000000AA`) always pass,
  for local use.

## Tests

```bash
.venv\Scripts\python -m pytest -q tests
```

## Structure

```
app/db.py         SQLite database, normalisation of part numbers and manufacturers, migrations
app/tables.py     CSV/XLSX reading, header and column detection, manual mapping
app/analyzer.py   matching and verdict computation
app/reports.py    Excel / CSV exports
app/importer.py   bulk import of the database (simulation, partial update)
app/datasheet.py  rule-based PDF datasheet extraction
app/datasheet_ai.py  PDF datasheet extraction with Claude (optional)
app/manufacturers.py manufacturer pages (information, statistics, components)
app/alternates.py   search for equivalents and confirmed equivalences
app/eccn.py         ECCN code pages (explanation, official definition)
app/auth.py         user accounts, sessions, sign-ups confirmed by e-mail
app/mailer.py       sending e-mails (Brevo API, or the server log in development)
app/captcha.py      Cloudflare Turnstile check
app/history.py      history of analysed BOMs
app/exemptions.py   RoHS exemption pages (official EUR-Lex text)
app/svhc.py         REACH Candidate List (SVHC) and its link with the components
tools/extract_rohs_exemptions.py  update of the exemption text from EUR-Lex
tools/extract_svhc_candidate_list.py  conversion of ECHA's Candidate List export
tools/screenshots.py  README screenshots (Playwright)
app/main.py       FastAPI API + web interface (app/static)
cli.py            command line
```
