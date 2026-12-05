"""Provider-dispatch wrapper for Reef ICP.

The established Oceamo, legacy Fauna Marin, ATI and TRITON parsers remain
unchanged in ``parser_core.py``. This module adds Tropic Marin and the
multi-page Fauna Marin Reef ICP Total layout while preserving the public
parser API used by Home Assistant's config flow.
"""

from __future__ import annotations

from pathlib import Path
import re
import logging
from typing import Any

from pypdf import PdfReader, __version__ as _PYPDF_VERSION

from .parser_core import *  # noqa: F403
from .parser_core import (
    PROVIDER_NAMES as _CORE_PROVIDER_NAMES,
    PROVIDER_FAUNA_MARIN,
    IcpParseError,
    MissingAnalysisDateError,
    _FAUNA_ANALYTES,
    _FAUNA_TARGET_PREFIX_RE,
    _NUMBER,
    _decimal,
    _ensure_analysis_date,
    _extract_fauna_metadata,
    _is_fauna_layout,
    _normalized_number,
    _parse_fauna_target,
    _status_from_reference,
    detect_icp_provider as _detect_core_provider,
    parse_fauna_marin_pdf as _parse_legacy_fauna_pdf,
    parse_icp_pdf_for_provider as _parse_core_provider,
)
from .tropic_marin import (
    PROVIDER_TROPIC_MARIN,
    PROVIDER_TROPIC_MARIN_NAME,
    looks_like_tropic_marin_pdf,
    parse_tropic_marin_pdf,
)

PROVIDER_NAMES = {
    **_CORE_PROVIDER_NAMES,
    PROVIDER_TROPIC_MARIN: PROVIDER_TROPIC_MARIN_NAME,
}


_LOGGER = logging.getLogger(__name__)

# Five-page Fauna Marin Reef ICP Total layout (German).
# Keep legacy Fauna Marin, Oceamo, ATI and TRITON parsers unchanged.
_FAUNA_TOTAL_EXTRA = {
    'Cl': ('chlorid', 'Chlorid', 'major_elements', 'mg/l', 1.0),
    'F': ('fluorid', 'Fluorid', 'trace_elements', 'mg/l', 1.0),
    'NO3': ('nitrat', 'Nitrat', 'nutrients', 'mg/l', 1.0),
    'NO2': ('nitrit', 'Nitrit', 'nutrients', 'mg/l', 1.0),
    'ORTHO': ('phosphat_photometrisch', 'Phosphat (photometrisch)', 'nutrients', 'mg/l', 1.0),
    'Rb': ('rubidium', 'Rubidium', 'trace_elements', 'µg/l', 1.0),
    **{symbol: (key, name, 'pollutants', 'µg/l', 1.0) for symbol, key, name in (
        ('Cs', 'caesium', 'Cäsium'), ('Ga', 'gallium', 'Gallium'),
        ('Hf', 'hafnium', 'Hafnium'), ('Nd', 'neodym', 'Neodym'),
        ('Te', 'tellur', 'Tellur'), ('Th', 'thorium', 'Thorium'),
        ('Tl', 'thallium', 'Thallium'), ('U', 'uran', 'Uran'),
    )},
}
_FAUNA_TOTAL_BASIC = {
    'elektrische leitfähigkeit': ('leitfaehigkeit', 'Elektrische Leitfähigkeit', 'basic', 'mS/cm', 1.0),
    'dichte': ('dichte', 'Dichte', 'basic', 'kg/l', 1.0),
    'relative dichte': ('relative_dichte', 'Relative Dichte', 'basic', None, 1.0),
    'salinität': ('salinitaet', 'Salinität', 'basic', 'psu', 1.0),
    'ph-wert': ('ph_wert', 'pH-Wert', 'basic', None, 1.0),
    'karbonathärte': ('alkalinitaet', 'Alkalinität', 'basic', 'dKH', 1.0),
    'co2-gehalt': ('co2', 'CO₂-Gehalt', 'basic', 'mg/l', 1.0),
    'sbv ph 4,3': ('sbv', 'SBV pH 4,3', 'basic', 'mmol/l', 1.0),
}
_FAUNA_TOTAL_ORGANIC = {
    'sak254': ('sak254', 'SAK254', 'nutrients', 'm-1', 1.0),
    'npoc': ('npoc', 'NPOC', 'nutrients', 'mg/l', 1.0),
    'tnb': ('tnb', 'TNb', 'nutrients', 'mg/l', 1.0),
}
_FAUNA_TOTAL_LABELS = {
    'natrium':'Na', 'schwefel':'S', 'sulfat':'SO4', 'kalium':'K', 'bor':'B',
    'magnesium':'Mg', 'calcium':'Ca', 'strontium':'Sr', 'chlorid':'Cl',
    'brom':'Br', 'fluorid':'F', 'iod':'I', 'jod':'I', 'nitrat':'NO3',
    'nitrit':'NO2', 'phosphor':'P', 'gesamtphosphat':'PO4',
    'ortho-phosphat':'ORTHO', 'silicium':'Si', 'silikat':'SiO2',
    'zink':'Zn', 'vanadium':'V', 'kupfer':'Cu', 'nickel':'Ni', 'molybdän':'Mo',
    'barium':'Ba', 'cobalt':'Co', 'chrom':'Cr', 'eisen':'Fe', 'lithium':'Li',
    'mangan':'Mn', 'selen':'Se', 'rubidium':'Rb', 'aluminium':'Al',
    'antimon':'Sb', 'arsen':'As', 'beryllium':'Be', 'blei':'Pb', 'cadmium':'Cd',
    'lanthan':'La', 'quecksilber':'Hg', 'silber':'Ag', 'titan':'Ti',
    'wolfram':'W', 'zinn':'Sn', 'zirkonium':'Zr', 'cäsium':'Cs', 'gallium':'Ga',
    'hafnium':'Hf', 'neodym':'Nd', 'tellur':'Te', 'thorium':'Th', 'thallium':'Tl', 'uran':'U',
}
_FAUNA_TOTAL_VALUE = re.compile(rf'^\s*(nicht\s+gemessen|n\.n\.|n\.g\.|[<>]?\s*{_NUMBER})(?=\s|$)', re.I)


def _fauna_total_reference(raw: str, scale: float = 1.0) -> dict[str, Any]:
    """References are separate from charts and 35-psu normalized values."""
    raw = ' '.join(raw.split())
    # The PDF uses both min-max and min-ideal-max, with optional max. marker.
    raw = re.sub(r'(?<=\d)\s*[-–]\s*(?=\d)', ' - ', raw)
    if m := _FAUNA_TARGET_PREFIX_RE.match(raw):
        return _parse_fauna_target(m['target'], scale)
    return {'type': 'unknown', 'raw': raw} if raw else {'type': 'unknown'}


def _fauna_total_result(spec, raw, target_raw, section, source_unit=None):
    key, name, category, unit, scale = spec
    if source_unit is None:
        source_unit = 'mg/l' if scale == 1000 else unit
    raw = ' '.join(raw.split())
    marker = raw.casefold()
    state = 'n.g.' if marker in {'nicht gemessen', 'n.g.'} else raw.replace(' ', '')
    target = _fauna_total_reference(target_raw, scale)
    value = bound = qualifier = None
    if state == 'n.n.':
        detected, determined = False, True
    elif state == 'n.g.':
        detected, determined = None, False
    elif state.startswith(('<', '>')):
        detected, determined = True, False
        qualifier = 'less_than' if state.startswith('<') else 'greater_than'
        bound = _decimal(state[1:]) * scale
        state = state[0] + _normalized_number(bound)
    else:
        value = _decimal(state) * scale
        detected, determined = True, True
        state = _normalized_number(value)
    result = {'key': key, 'name': name,
        'category': 'osmosis' if section == 'osmosis' else category,
        'raw_value': state, 'source_raw_value': raw, 'unit': unit,
        'source_unit': source_unit, 'target': target, 'value': value,
        'detected': detected, 'determined': determined,
        'status': _status_from_reference(value, state, target),
        'provider': PROVIDER_FAUNA_MARIN, 'provider_name': PROVIDER_NAMES[PROVIDER_FAUNA_MARIN]}
    if qualifier:
        result.update(value_qualifier=qualifier, value_bound=bound)
    return result


def _fauna_total_sections(layout_texts):
    """Use actual measured/reference column headers, not fragmented ion symbols."""
    section = None
    for page_no, page in enumerate(layout_texts, 1):
        measured = reference = None
        unit = None
        for line in page.splitlines():
            heading = ' '.join(line.split()).casefold()
            if heading.startswith('physikalisch-chemische grundwerte'):
                section = 'basic'
            elif heading.startswith('makroelemente,'):
                section = 'major'
            elif heading.startswith('relationswerte der makroelemente'):
                section = 'relations'
            elif heading.startswith('makronährstoffe'):
                section = 'nutrients'
            elif heading.startswith('organikfaktoren'):
                section = 'organic'
            elif heading.startswith('dynamic elements') or heading.startswith('physiologisch relevante spurenelemente') or heading.startswith('sonstige spurenelemente'):
                section = 'trace'
            elif heading.startswith('osmosewasser'):
                section = 'osmosis'
            elif heading.startswith('schnellübersicht zur dosierung'):
                section = 'dosing'
            if 'in mg/liter' in heading:
                unit = 'mg/l'
            elif 'in µg/liter' in heading or 'in μg/liter' in heading:
                unit = 'µg/l'
            if 'gemessen' in line and 'Referenzbereich' in line:
                measured = line.index('gemessen')
                reference = line.index('Referenzbereich')
                continue
            if section == 'dosing' or measured is None or reference is None:
                continue
            # The measured values are left-aligned; reference minimum values
            # may be several columns left of the centered reference heading.
            label = re.split(r'\s{2,}', line[:max(0, measured-12)].strip(), maxsplit=1)[0].casefold()
            if not label:
                continue
            value_area = line[max(0, measured-3):reference-10]
            match = _FAUNA_TOTAL_VALUE.match(value_area)
            if not match:
                continue
            raw = match.group(1)
            target = line[reference-10:reference+43].strip()
            # Keep source normalized-to-35-psu column separately, never as dosage.
            relative = None
            if section == 'major':
                rel = _FAUNA_TOTAL_VALUE.match(line[reference+43:])
                if rel and re.fullmatch(_NUMBER, rel.group(1)):
                    relative = _decimal(rel.group(1))
            yield page_no, section, label, raw, target, unit, relative


def _fauna_coordinate_rows(page):
    """Rebuild visual rows from PDF coordinates, independent of layout spacing."""
    fragments = []

    def visitor(text, cm, tm, font, font_size):
        # Text and current transformation matrices are in PDF user space.
        text = ' '.join(text.split())
        if not text:
            return
        x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
        y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        fragments.append((x, y, text, font_size))

    page.extract_text(visitor_text=visitor)
    groups = []
    for x, y, text, size in sorted(fragments, key=lambda p: -p[1]):
        if groups and abs(y - groups[-1][0]) <= 1.2:
            groups[-1][1].append((x, text, size))
        else:
            groups.append((y, [(x, text, size)]))
    return [sorted(group) for _, group in groups]


def _fauna_coordinate_data(pages):
    """Extract Total columns using measured header anchors and row coordinates.

    Smaller formula superscripts are not used to identify measurements. Text
    reconstruction retains metadata and dosing rows for the shared parser.
    """
    texts, entries = [], []
    for page_no, page in enumerate(pages, 1):
        page_lines = []
        section = unit = None
        measured = reference = relative_x = None
        for row in _fauna_coordinate_rows(page):
            if not row:
                continue
            line = '          '.join(t for _, t, _ in row)
            page_lines.append(line)
            heading = ' '.join(line.split()).casefold()
            if heading.startswith('physikalisch-chemische grundwerte'):
                section = 'basic'
            elif heading.startswith('makroelemente,'):
                section = 'major'
            elif heading.startswith('relationswerte der makroelemente'):
                section = 'relations'
            elif heading.startswith('makronährstoffe'):
                section = 'nutrients'
            elif heading.startswith('organikfaktoren'):
                section = 'organic'
            elif heading.startswith(('dynamic elements', 'physiologisch relevante spurenelemente', 'sonstige spurenelemente')):
                section = 'trace'
            elif heading.startswith('osmosewasser'):
                section = 'osmosis'
            elif heading.startswith('schnellübersicht zur dosierung'):
                section = 'dosing'
            if 'in mg/liter' in heading:
                unit = 'mg/l'
            elif 'in µg/liter' in heading or 'in μg/liter' in heading:
                unit = 'µg/l'
            header = {t.casefold(): x for x, t, _ in row}
            if 'gemessen' in header and 'referenzbereich' in header:
                measured, reference = header['gemessen'], header['referenzbereich']
                relative_x = next((x for x,t,_ in row if t.casefold().startswith('rel. 35')), None)
                continue
            if section in (None, 'dosing') or measured is None or reference is None:
                continue
            # The measured text starts at the measured column; reference ranges
            # can start slightly left of the centered reference heading.
            label_parts = [t for x,t,_ in row if x < measured - 90]
            if not label_parts:
                continue
            label = label_parts[0].strip().casefold()
            # Some extractors combine the unit suffix with the label.
            label = re.sub(r'\s*\([^)]*\)\s*$', '', label).strip()
            split = (measured + reference) / 2
            value_text = ' '.join(t for x,t,_ in row if measured-8 <= x < split)
            value = _FAUNA_TOTAL_VALUE.fullmatch(value_text.strip())
            if not value:
                continue
            ref_end = relative_x - 8 if relative_x is not None else reference + 75
            target = ' '.join(t for x,t,_ in row if split <= x < ref_end)
            relative = None
            if section == 'major' and relative_x is not None:
                rel = ' '.join(t for x,t,_ in row if relative_x-8 <= x < relative_x+45)
                if re.fullmatch(_NUMBER, rel):
                    relative = _decimal(rel)
            entries.append((page_no, section, label, value.group(1), target, unit, relative))
        texts.append('\n'.join(page_lines))
    return texts, entries


def _parse_fauna_total_pdf(layout_texts, source_path, analysis_date_override=None, coordinate_entries=None):
    """Parse the multi-page Total report without crossing sample boundaries."""
    text = '\n'.join(layout_texts)
    metadata = _extract_fauna_metadata(text)
    metadata['report_layout'] = 'reef_icp_total'
    if m := re.search(r'Analysen\s*[- ]?ID:\s*([A-Za-z0-9-]+)', text, re.I):
        metadata['laboratory_analysis_id'] = m.group(1)
    # Keep analysis_number/provider_report_id based on sample ID for existing history.
    if m := re.search(r'gebuchte Upgrades:\s*(\S[^\n]*?)(?:\s{8,}|\n)', text, re.I):
        metadata['booked_upgrades'] = ' '.join(m.group(1).split())
    # The gauge also includes +/-5 and +/-8%; capture only the percentage on
    # the sample-location line when present (not the scale labels).
    if m := re.search(r'Entnahmestelle:[^\n]*?\s+([+-]?\d+(?:[.,]\d+)?)\s*%', text):
        metadata['ion_balance_percent'] = _decimal(m.group(1))
    if 'Plausibilitätsprüfung der Messwerte bestanden' in text:
        metadata['plausibility_check_passed'] = True
    for label, key in [('Geruch', 'odor'), ('Färbung', 'color')]:
        if m := re.search(rf'^\s*{label}\s{{2,}}(\S.*?)\s{{2,}}(\S.*?)\s*$', text, re.M):
            metadata[key] = {'value': m.group(1), 'reference': m.group(2)}
    analytes = {**_FAUNA_ANALYTES, **_FAUNA_TOTAL_EXTRA}
    measurements, relations, seen = [], [], set()
    for page, section, label, raw, target, unit, relative in (
        coordinate_entries if coordinate_entries is not None else _fauna_total_sections(layout_texts)
    ):
        if section == 'relations' or (section == 'organic' and ':' in label):
            # Dimensionless ratios are informational; do not make competing
            # concentration entities or attach dosing recommendations to them.
            if re.fullmatch(_NUMBER, raw):
                relations.append({'name': label, 'value': _decimal(raw),
                    'target': _fauna_total_reference(target), 'source_page': page})
            continue
        symbol = None
        if section == 'basic':
            spec = _FAUNA_TOTAL_BASIC.get(label)
        elif section == 'organic':
            spec = _FAUNA_TOTAL_ORGANIC.get(label)
        elif section in {'major', 'nutrients', 'trace', 'osmosis'}:
            symbol = _FAUNA_TOTAL_LABELS.get(label)
            spec = analytes.get(symbol)
        else:
            continue
        if not spec:
            continue
        # In osmosis, the report switches units mid-page (e.g. Sr is µg/l).
        source_unit = unit if section == 'osmosis' else None
        if source_unit and spec[3] in {'mg/l', 'µg/l'}:
            scale = 1.0 if source_unit == spec[3] else (1000.0 if source_unit == 'mg/l' else 0.001)
            spec = (*spec[:4], scale)
        result = _fauna_total_result(spec, raw, target, section, source_unit)
        result['source_page'] = page
        if relative is not None:
            result['normalized_to_35_psu'] = relative * spec[4]
        identity = (result['category'], result['key'])
        if identity in seen:
            raise IcpParseError(f'Duplicate Fauna Marin measurement: {identity}')
        seen.add(identity)
        measurements.append(result)
    # Restrict the dosing lookup to tank measurements. Preserve old schema and
    # use total phosphorus for ELEMENTALS P, as in the legacy implementation.
    by_key = {m['key']: m for m in measurements if m['category'] != 'osmosis'}
    symbols = {symbol.upper(): spec[0] for symbol, spec in analytes.items()}
    symbols['N'] = 'nitrat'
    dosage_summary = []
    summary_match = re.search(r'Schnellübersicht\s+zur\s+Dosierung', text, re.I)
    if not summary_match:
        raise IcpParseError('Fauna Marin Total dosing summary was not found.')
    summary = text[summary_match.end():]
    for line in summary.splitlines():
        if line.strip().startswith('Upgradeoptionen'):
            break
        match = re.match(r'^\s*((?:ELEMENTALS|TRACE)\s+([A-Z]+))\s+(.+)$', line)
        if not match:
            if 'kein Handlungsbedarf' in line:
                dosage_summary.append({'product': 'SALINITÄT', 'type': 'none'})
            continue
        product, symbol, tail = match.groups()
        tail = ' '.join(tail.split())
        recommendation = {'product': product}
        if dose := re.match(rf'({_NUMBER})\s*ml\s+(\d+)\s+Tag(?:e)?\s+({_NUMBER})\s*ml/Tag\s+(\d+)\b', tail):
            recommendation.update(type='dose', amount_ml=_decimal(dose[1]), days=int(dose[2]), daily_amount_ml=_decimal(dose[3]), priority=int(dose[4]))
        elif change := re.match(r'Wasserwechsel(?:\s+(\d+))?', tail):
            recommendation['type'] = 'water_change'
            if change[1]:
                recommendation['priority'] = int(change[1])
        elif tail.startswith('Keine Dosierung'):
            recommendation['type'] = 'none'
        elif 'Upgrade' in tail:
            recommendation['type'] = 'not_available'
        else:
            continue
        dosage_summary.append(recommendation)
        if recommendation['type'] in {'dose', 'water_change'}:
            if measurement := by_key.get(symbols.get(symbol)):
                measurement['recommendation'] = dict(recommendation)
    required = {'salinitaet', 'alkalinitaet', 'calcium', 'magnesium', 'nitrat',
                'nitrit', 'phosphat_photometrisch', 'gesamtphosphat_errechnet',
                'leitfaehigkeit', 'dichte', 'relative_dichte', 'ph_wert', 'co2', 'sbv',
                'natrium', 'schwefel', 'sulfat', 'kalium', 'bor', 'strontium',
                'chlorid', 'bromid', 'fluorid', 'iod', 'gesamtphosphor_icp',
                'silicium', 'silikat'}
    if missing := required - by_key.keys():
        raise IcpParseError('Missing Fauna Marin Total measurements: ' + ', '.join(sorted(missing)))
    if 'osmosewasser' in text.casefold():
        ro_keys = {m['key'] for m in measurements if m['category'] == 'osmosis'}
        required_ro = {'bor', 'calcium', 'kalium', 'magnesium', 'natrium', 'schwefel',
                       'bromid', 'iod', 'gesamtphosphor_icp', 'gesamtphosphat_errechnet',
                       'silicium', 'silikat'}
        if missing_ro := required_ro - ro_keys:
            raise IcpParseError('Missing Fauna Marin RO measurements: ' + ', '.join(sorted(missing_ro)))
    if not dosage_summary:
        raise IcpParseError('Fauna Marin Total dosing summary contains no recognized entries.')
    if not measurements or 'analysis_number' not in metadata:
        raise IcpParseError('Incomplete Fauna Marin Reef ICP Total report.')
    _ensure_analysis_date(metadata, source_path, analysis_date_override)
    return {'schema_version': 2, 'provider': PROVIDER_FAUNA_MARIN,
        'provider_name': PROVIDER_NAMES[PROVIDER_FAUNA_MARIN],
        # Preserve existing report_type contract; richer metadata identifies Total.
        'report_type': 'reef_icp', 'metadata': metadata, 'measurements': measurements,
        'interpretation': None, 'product_recommendations': None,
        'fauna_marin_relations': relations, 'fauna_marin_dosage_summary': dosage_summary}


def _normalize_osmosis_display_names(report: dict[str, Any]) -> dict[str, Any]:
    """Give every RO/osmosis result an unambiguous visible name.

    The category/key stay untouched so Home Assistant entity identities and
    long-term statistics remain stable across this presentation-only change.
    """
    for measurement in report.get("measurements", []):
        if not isinstance(measurement, dict):
            continue
        if measurement.get("category") != "osmosis":
            continue

        name = str(measurement.get("name") or "").strip()
        if name and not name.casefold().endswith("(osmose)"):
            measurement["name"] = f"{name} (Osmose)"

    return report


def parse_fauna_marin_pdf(
    path: str | Path,
    analysis_date_override: str | None = None,
) -> dict[str, Any]:
    """Select the Total layout explicitly; retain the established legacy parser."""
    source_path = Path(path)
    try:
        reader = PdfReader(str(source_path))
    except Exception as err:  # noqa: BLE001
        raise IcpParseError("The uploaded file is not a readable PDF.") from err
    if not reader.pages:
        raise IcpParseError("The PDF contains no pages.")
    # Identify the new layout using plain extraction (the same strategy as
    # the core provider detector), not variable-width layout columns.
    plain = " ".join(" ".join(page.extract_text() or "" for page in reader.pages).split()).casefold()
    total_markers = ('physikalisch-chemische grundwerte', 'makronährstoffe',
                     'relationswerte der makroelemente', 'schnellübersicht zur dosierung')
    if not all(marker in plain for marker in total_markers):
        return _parse_legacy_fauna_pdf(source_path, analysis_date_override)
    if not _is_fauna_layout(plain):
        raise IcpParseError("The PDF does not look like a supported Fauna Marin analysis report.")

    errors = []
    try:
        coordinate_texts, coordinate_entries = _fauna_coordinate_data(reader.pages)
        report = _parse_fauna_total_pdf(coordinate_texts, source_path, analysis_date_override, coordinate_entries)
        report["metadata"]["parser_extraction"] = "coordinates"
        return report
    except MissingAnalysisDateError:
        raise
    except (IcpParseError, ValueError, IndexError, TypeError) as err:
        errors.append(f"coordinates: {err}")
        _LOGGER.warning("Fauna Marin Total coordinate extraction failed (pypdf %s): %s", _PYPDF_VERSION, err)

    # Fall back to the original layout reader; never silently use the legacy
    # one-page parser for a recognized Total report.
    try:
        layout_texts = [page.extract_text(extraction_mode="layout") or "" for page in reader.pages]
        report = _parse_fauna_total_pdf(layout_texts, source_path, analysis_date_override)
        report["metadata"]["parser_extraction"] = "layout"
        return report
    except MissingAnalysisDateError:
        raise
    except (IcpParseError, ValueError, IndexError, TypeError) as err:
        errors.append(f"layout: {err}")
        _LOGGER.error("Fauna Marin Total import failed (pypdf %s): %s", _PYPDF_VERSION, "; ".join(errors))
        raise IcpParseError("Fauna Marin Total import failed: " + "; ".join(errors)) from err


def detect_icp_provider(path: str | Path) -> str:
    """Detect Tropic Marin first, then use the established provider detector."""
    if looks_like_tropic_marin_pdf(path):
        return PROVIDER_TROPIC_MARIN
    return _detect_core_provider(path)


def parse_icp_pdf_for_provider(
    path: str | Path,
    provider: str,
    analysis_date_override: str | None = None,
) -> dict[str, Any]:
    """Parse a PDF with the explicitly selected provider parser."""
    if provider == PROVIDER_TROPIC_MARIN:
        report = parse_tropic_marin_pdf(path, analysis_date_override)
    elif provider == PROVIDER_FAUNA_MARIN:
        try:
            report = parse_fauna_marin_pdf(path, analysis_date_override)
        except MissingAnalysisDateError:
            raise
        except IcpParseError as err:
            _LOGGER.error("Fauna Marin import rejected (pypdf %s): %s", _PYPDF_VERSION, err)
            raise
    else:
        report = _parse_core_provider(path, provider, analysis_date_override)
    return _normalize_osmosis_display_names(report)


def parse_icp_pdf(
    path: str | Path,
    analysis_date_override: str | None = None,
) -> dict[str, Any]:
    """Detect the provider and dispatch the uploaded PDF."""
    provider = detect_icp_provider(path)
    return parse_icp_pdf_for_provider(path, provider, analysis_date_override)
