"""Read the Bahria staff workbook as evidence for an existing term profile."""

from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import posixpath
import re
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from backend.scheduler.inputs import WEEKDAYS, build_inputs_from_profile
from backend.scheduler.schema import ROOM_OCCUPANCY_SCHEMA_VERSION, clock_minutes, legacy_staff_matrix, offering_members

from .bahria import elective_placeholder


_NS = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_SHEET_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_MATRIX_SHEET = "day by day"
_WEEKDAY_NAMES = dict(zip(("monday", "tuesday", "wednesday", "thursday", "friday"), WEEKDAYS))
_RANGE = r"(\d{1,2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2})"
_BOOKING = re.compile(_RANGE + r"\s*(?:\(([^()]+)\)|(online)\b)", re.IGNORECASE)
_FORMULA_ROOM = re.compile(r'\(([\w-]+)\)"')
_FORMULA_STRING = re.compile(r'"(?:[^"]|"")*"')
_FORMULA_RANGE = re.compile(
    r"(?P<sheet>'(?:[^']|'')+'|[\w.]+)!"
    r"(?P<range>\$?(?P<first>[A-Z]+)\$?\d+(?::\$?(?P<last>[A-Z]+)\$?\d+)?)", re.IGNORECASE,
)
_SECTION = re.compile(r"^semester\s*-?\s*(\d+)\s*([A-Z])\b", re.IGNORECASE)
_COURSE = re.compile(r"[A-Z]{2,8}\s*-?\s*\d{3,4}[A-Z]?", re.IGNORECASE)
_COMPONENTS = {"course": "LECTURE", "lab": "LAB", "project": "PROJECT"}
# Columns for code, title, status, credits, teacher, explicit type, and weekdays.
_PROGRAMMES = {
    "BSCS": (1, 2, 3, 4, 5, (11,), (6, 7, 8, 9, 10)),
    "BSIT": (2, 3, 4, 5, 6, (7, 13), (8, 9, 10, 11, 12)),
    "BSAI": (1, 2, 3, 4, 5, (6,), (7, 8, 9, 10, 11)),
    "PHD CS": (1, 2, 3, 4, 5, (), (6, 7, 8, 9, 10)),
    "MSAI": (1, 2, 3, 4, 5, (), (6, 7, 8, 9, 10)),
}


@dataclass(frozen=True)
class Cell:
    address: str
    value: str
    formula: str = ""
    raw_value: str | None = None


def _column(address):
    index = 0
    for letter in address.rstrip("0123456789"):
        index = index * 26 + ord(letter) - ord("A") + 1
    return index


def _sheets(workbook):
    """Read strings and cached values without evaluating formulas or changing the file."""
    with ZipFile(BytesIO(workbook)) as archive:
        book = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        relationships = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        targets = {node.attrib["Id"]: node.attrib["Target"] for node in relationships}
        strings = []
        if "xl/sharedStrings.xml" in archive.namelist():
            shared = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
            strings = ["".join(text.text or "" for text in item.findall(".//x:t", _NS)) for item in shared]
        sheets = {}
        for sheet in book.findall("x:sheets/x:sheet", _NS):
            name = sheet.attrib["name"].strip()
            if name not in (_MATRIX_SHEET, *_PROGRAMMES):
                continue
            target = targets[sheet.attrib[_SHEET_REL]]
            path = target.lstrip("/") if target.startswith("/") else posixpath.join("xl", target)
            rows = {}
            root = ElementTree.fromstring(archive.read(path))
            for row in root.findall("x:sheetData/x:row", _NS):
                cells = {}
                for node in row.findall("x:c", _NS):
                    value = node.findtext("x:v", namespaces=_NS)
                    kind = node.get("t")
                    if kind == "s" and value is not None:
                        value = strings[int(value)]
                    elif kind == "inlineStr":
                        value = "".join(text.text or "" for text in node.findall(".//x:t", _NS))
                    formula = node.findtext("x:f", default="", namespaces=_NS)
                    if value is not None or formula:
                        address = node.attrib["r"]
                        cells[_column(address)] = Cell(address, (value or "").strip(), formula, value)
                if cells:
                    rows[int(row.attrib["r"])] = cells
            sheets[name] = rows
    return sheets


def _value(row, column):
    return row[column].value if column in row else ""


def _times(start, end):
    def daytime(clock):
        minutes = clock_minutes(clock)
        return minutes + 720 if 60 <= minutes < 480 else minutes

    first, last = daytime(start), daytime(end)
    # In the afternoon/evening tables, an unmarked end such as 9:00 is PM
    # when a 6:00 PM start precedes it.
    if last <= first and first >= 720 and last < 720:
        last += 720
    if not 0 <= first < last <= 1440:
        raise ValueError("Unrecognizable same-day booking interval")
    return first, last


def _clock(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _room_key(name):
    return re.sub(r"[\s-]+", "", name.casefold())


def _room_name(label, rooms, cells=()):
    direct = [code for code in rooms if _room_key(code) == _room_key(label)]
    if len(direct) == 1:
        return direct[0], "Exact room code or spacing/hyphen/case variant"
    # A formula-backed alias is admitted only when every binary cell supplies
    # unambiguous evidence for the same existing canonical room.
    evidence = [(cell.address, {_room_key(code) for code in _FORMULA_ROOM.findall(cell.formula)})
                for cell in cells if cell is not None and cell.value in ("0", "1")]
    if evidence and len(evidence[0][1]) == 1 and all(targets == evidence[0][1] for _, targets in evidence):
        candidates = [code for code in rooms if _room_key(code) in evidence[0][1]]
        if len(candidates) == 1:
            locations = ", ".join(address for address, _ in evidence)
            return candidates[0], f"All binary-cell formulas target {candidates[0]} ({locations})"
    return None, "No unambiguous match or formula evidence"


def _matrix(rows, room_codes):
    observations = []
    stats = {"weekdays": {}, "room_names": [], "matched": 0, "no_match": 0, "unknown": 0}
    aliases = []
    names = set()
    matched_rooms = set()
    ranges = []
    for number, heading in sorted(rows.items()):
        for start_column, cell in sorted(heading.items()):
            weekday = _WEEKDAY_NAMES.get(cell.value.casefold())
            headers = rows.get(number + 1, {})
            if not weekday or _value(headers, start_column).casefold() != "time slots":
                continue
            if weekday in stats["weekdays"]:
                raise ValueError(f"Multiple room matrices for {weekday}")
            columns = []
            column = start_column + 1
            while _value(headers, column):
                columns.append(column)
                column += 1
            slots = []
            for row_number, row in sorted(rows.items()):
                if row_number <= number + 1:
                    continue
                label = _value(row, start_column)
                if label.casefold() == "total" or label.casefold() in _WEEKDAY_NAMES:
                    break
                match = re.fullmatch(_RANGE, label)
                if match:
                    slots.append((*_times(*match.groups()), row_number, row))
            ranges.extend((start, end) for start, end, _, _ in slots)
            stats["weekdays"][weekday] = {"time_slots": len(slots), "room_columns": len(columns)}
            for column in columns:
                header = headers[column]
                names.add(header.value)
                room, explanation = _room_name(header.value, room_codes, (row.get(column) for _, _, _, row in slots))
                if room != header.value:
                    aliases.append({"sheet": _MATRIX_SHEET, "cell": header.address, "label": header.value,
                                    "room": room, "evidence": explanation})
                if room is not None:
                    matched_rooms.add(room)
                for start, end, row_number, row in slots:
                    cell = row.get(column)
                    value = cell.value if cell else ""
                    status = {"1": "matched", "0": "no_match"}.get(value, "unknown")
                    stats[status] += 1
                    address = cell.address if cell else f"{header.address.rstrip('0123456789')}{row_number}"
                    observations.append(dict(room_code=room, room_label=header.value, weekday=weekday,
                                             start=_clock(start), end=_clock(end), status=status,
                                             source_cell=f"{_MATRIX_SHEET}!{address}",
                                             cached_value=cell.raw_value if cell and cell.raw_value is not None else value or None,
                                             formula=cell.formula if cell else ""))
    if not stats["weekdays"]:
        raise ValueError("No weekday room/time tables found on 'day by day'")
    stats["room_names"] = sorted(names)
    stats["room_names_found"] = len(names)
    stats["matched_rooms"] = len(matched_rooms)
    stats["rooms_not_listed"] = sorted(set(room_codes) - matched_rooms)
    if ranges:
        stats["first_start"] = _clock(min(start for start, _ in ranges))
        stats["last_finish"] = _clock(max(end for _, end in ranges))
    return observations, stats, aliases


def _audit_occupancy(observations, records, stats, programmes):
    bookings = defaultdict(list)
    for record in records:
        for booking in record["bookings"]:
            if booking["room_code"] is not None:
                source_cell = f"{record['sheet']}!{booking['cell']}"
                bookings[booking["room_code"], booking["weekday"]].append(
                    (clock_minutes(booking["start"]), clock_minutes(booking["end"]), record["programme"], source_cell),
                )
    known_programmes = {name.casefold(): name for name in programmes}
    references_by_day = defaultdict(lambda: defaultdict(set))
    findings = []
    for observation in observations:
        day = observation["weekday"]
        refs = []
        unexpected = []
        for match in _FORMULA_RANGE.finditer(_FORMULA_STRING.sub('""', observation["formula"])):
            sheet = match["sheet"].strip("'").replace("''", "'")
            programme = known_programmes.get(sheet.casefold())
            columns = tuple(dict.fromkeys((match["first"].upper(), (match["last"] or match["first"]).upper())))
            ref = dict(sheet=sheet, range=match["range"], columns=columns)
            refs.append(ref)
            if programme:
                references_by_day[day][programme].update(columns)
                expected = _PROGRAMMES[programme][-1][WEEKDAYS.index(day)]
                if any(_column(col) != expected for col in columns):
                    unexpected.append(dict(**ref, expected_column=chr(ord("A") + expected - 1)))
        observation["references"] = refs
        referenced = {known_programmes[ref["sheet"].casefold()] for ref in refs if ref["sheet"].casefold() in known_programmes}
        lo, hi = clock_minutes(observation["start"]), clock_minutes(observation["end"])
        relevant = [(programme, cell) for start, end, programme, cell in bookings[observation["room_code"], day]
                    if start < hi and lo < end]
        included_cells = sorted({cell for programme, cell in relevant if programme in referenced})
        omitted_cells = sorted({cell for programme, cell in relevant if programme not in referenced})
        observation["referenced_booking_cells"] = included_cells
        observation["omitted_booking_cells"] = omitted_cells
        reasons = []
        room_code = observation["room_code"]
        wrong_rooms = sorted({name for name in _FORMULA_ROOM.findall(observation["formula"])
                              if room_code is not None and _room_key(name) != _room_key(room_code)})
        if room_code is None:
            reasons.append("UNRESOLVED_ROOM_LABEL")
        if wrong_rooms:
            reasons.append("UNEXPECTED_FORMULA_ROOM")
        if observation["status"] == "unknown":
            reasons.append("UNRECOGNIZED_VALUE" if (observation["cached_value"] or "").strip() else "BLANK_OR_UNCALCULATED")
        elif not refs:
            reasons.append("NO_TRACEABLE_FORMULA_REFERENCES")
        if unexpected:
            reasons.append("UNEXPECTED_WEEKDAY_COLUMN")
        if refs and observation["room_code"] is not None:
            if observation["status"] == "no_match" and included_cells:
                reasons.append("ZERO_WITH_REFERENCED_PROGRAMME_BOOKING")
            if observation["status"] == "matched" and not included_cells:
                reasons.append("ONE_WITHOUT_EXTRACTED_REFERENCED_BOOKING")
        if omitted_cells:
            reasons.append("BOOKINGS_FROM_OMITTED_PROGRAMMES")
        if reasons:
            finding = dict(source_cell=observation["source_cell"], issues=reasons)
            if unexpected:
                finding["unexpected_references"] = unexpected
            if wrong_rooms:
                finding["unexpected_room_criteria"] = wrong_rooms
            if included_cells:
                finding["referenced_booking_cells"] = included_cells
            if omitted_cells:
                finding["omitted_booking_cells"] = omitted_cells
            findings.append(finding)
    programmes_referenced = {programme for entries in references_by_day.values() for programme in entries}
    stats.update(
        interpretation="PUBLISHED_BOOKING_MATCHES",
        value_meaning={"1": "Matching booking found", "0": "No matching booking found", "blank": "Unknown or uncalculated"},
        referenced_programmes=sorted(programmes_referenced),
        omitted_programmes=sorted(programmes.keys() - programmes_referenced),
        reference_columns={day: {name: sorted(columns) for name, columns in entries.items()}
                           for day, entries in references_by_day.items()},
        finding_counts=dict(Counter(reason for row in findings for reason in row["issues"])),
        findings=findings,
    )


def _bookings(cell, weekday):
    bookings = []
    position = 0
    incomplete = False
    for match in _BOOKING.finditer(cell.value):
        if cell.value[position:match.start()].strip(" ,;\n\r\t"):
            incomplete = True
        position = match.end()
        try:
            start, end = _times(*match.groups()[:2])
        except ValueError:
            incomplete = True
            continue
        bookings.append({"cell": cell.address, "weekday": weekday, "start": _clock(start), "end": _clock(end),
                         "duration_minutes": end - start, "room_label": (match[3] or match[4]).strip()})
    return bookings, incomplete or not bookings or bool(cell.value[position:].strip(" ,;\n\r\t"))


def _section_key(programme, label):
    match = _SECTION.match(label)
    return (programme, int(match[1]), match[2].upper()) if match else None


def _programme_rows(sheets):
    records = []
    summaries = {}
    for programme, (code_col, title_col, status_col, credit_col, teacher_col, type_cols, days) in _PROGRAMMES.items():
        rows = sheets.get(programme, {})
        header = rows.get(2, {})
        stats = dict(parsed=False, sections=0, extracted_offerings=0, extracted_bookings=0,
                     duplicates=0, added=0, timed_offerings=0, timed_sessions=0, incomplete=0)
        summaries[programme] = stats
        if _value(header, code_col).casefold() != "course code" or _value(header, title_col).casefold() != "course title":
            stats["reason"] = "Sheet missing or course headers not recognized"
            continue
        stats["parsed"] = True
        section = None
        sections = set()
        for number, row in sorted(rows.items()):
            if number < 3:
                continue
            title = " ".join(_value(row, title_col).split())
            if _section_key(programme, title):
                section = title
                sections.add(_section_key(programme, title))
                continue
            code = _value(row, code_col)
            if not code or not all(_COURSE.fullmatch(part.strip()) for part in code.split("/")):
                continue
            issues = []
            raw_types = sorted({_value(row, col).casefold() for col in type_cols if _value(row, col)})
            component = _COMPONENTS.get(raw_types[0]) if len(raw_types) == 1 else None
            if component is None and re.match(r"^(?:final\s+year\s+)?project\b", title, re.IGNORECASE):
                component = "PROJECT"
            if component is None:
                issues.append("No unambiguous explicit course/lab component")
            credits = _value(row, credit_col)
            credit_hours = int(credits) if re.fullmatch(r"[0-9]+", credits) else None
            teacher = _value(row, teacher_col) or None
            if not teacher or credit_hours is None or not title or section is None:
                issues.append("Missing teacher, title, credit hours or section")
            if "/" in code:
                issues.append("Alternative course codes; the selection is not confirmed")
            if re.search(r"\boption\s*\d+\b", title, re.IGNORECASE):
                issues.append("Elective option; the selected offering is not confirmed")
            bookings = []
            for weekday, col in zip(WEEKDAYS, days):
                if _value(row, col):
                    parsed, incomplete = _bookings(row[col], weekday)
                    bookings.extend(parsed)
                    if incomplete:
                        issues.append(f"Booking at {row[col].address} is not completely understood")
            if not bookings:
                issues.append("No explicit weekly booking duration")
            records.append(dict(programme=programme, sheet=programme, row=number, section=section,
                                semester=_section_key(programme, section)[1] if section else None,
                                course_code=code, title=title, status=_value(row, status_col) or None,
                                credit_hours=credit_hours, teacher=teacher, component_type=component,
                                source_component=raw_types, bookings=bookings, issues=issues))
            stats["extracted_offerings"] += 1
            stats["extracted_bookings"] += len(bookings)
        stats["sections"] = len(sections)
    return records, summaries


def _key(value):
    return "".join(value.split()).casefold()


def _calendar_spans(calendar):
    spans = {}
    for start in calendar.slots.values():
        current = start
        while current is not None and current.id in calendar.teaching_slot_ids:
            spans[start.time.weekday, start.time.start, current.time.end] = start.id
            current = calendar.next_period(current)
    return spans


def _merge_offerings(dataset, policies, records, report, aliases, known_rooms, include_programmes):
    calendar = build_inputs_from_profile(dataset, policies).calendar
    spans = _calendar_spans(calendar)
    durations = {end - start for _, start, end in spans}
    group_keys = {key: group["id"] for group in dataset["groups"]
                  if (key := _section_key(group.get("programme_id"), group["label"]))}
    offerings = {(group, _key(row["course_code"])): row for row in dataset["offerings"]
                 for group in row.get("group_ids", [row.get("group_id")])}
    electives = {(group, row["elective"]["placeholder_id"], row["component_type"])
                 for (group, _), row in offerings.items() if row.get("elective")}
    published = defaultdict(list)
    for booking in dataset["baseline"]:
        published[booking["offering_id"]].append((booking["weekday"], booking["start"], booking.get("end"), booking["room_code"]))
    courses = {_key(row["code"]): row for row in dataset["courses"]}
    teachers = {_key(row["label"]): row["id"] for row in dataset["teachers"]}
    for record in records:
        programme = record["programme"]
        summary = report["programmes"][programme]
        section = _section_key(programme, record["section"]) if record["section"] else None
        group_id = group_keys.get(section)
        existing = offerings.get((group_id, _key(record["course_code"])))
        elective = elective_placeholder(record["semester"], record["title"]) if programme == "BSCS" else None
        for booking in record["bookings"]:
            label = booking["room_label"]
            if label.casefold() == "online":
                booking["room_code"] = None
                report["online_bookings"] += 1
                continue
            room, explanation = _room_name(label, known_rooms)
            booking["room_code"] = room
            if room != label:
                aliases.append(dict(sheet=programme, cell=booking["cell"], label=label, room=room, evidence=explanation))
        if existing:
            record["existing_offering_id"] = existing["id"]
            summary["duplicates"] += 1
            observed = [(b["weekday"], b["start"], b["end"], b["room_code"]) for b in record["bookings"]]
            teacher_id = teachers.get(_key(record["teacher"])) if record["teacher"] else None
            teacher_ids = existing.get("teacher_ids", [existing.get("teacher_id")])
            if (Counter(observed) != Counter(published[existing["id"]]) or teacher_id not in teacher_ids
                    or record["component_type"] != existing["component_type"]):
                record["issues"].append("Staff booking, teacher label or component differs; existing offering retained")
        elif elective and (group_id, elective["placeholder_id"], record["component_type"]) in electives:
            record["issues"].append("Additional option for an existing elective slot; student split is not confirmed")
        elif include_programmes and _can_import_offering(record, section):
            group_id = _add_group(dataset, group_keys, record, section)
            offering = _new_offering(dataset, record, group_id, courses, teachers, durations, spans)
            offerings[group_id, _key(record["course_code"])] = offering
            summary["added"] += 1
            if offering["sessions"]:
                summary["timed_offerings"] += 1
                summary["timed_sessions"] += len(offering["sessions"])
        if record["issues"]:
            summary["incomplete"] += 1


def _can_import_offering(record, section):
    return (section and record["teacher"] and record["title"] and record["credit_hours"] is not None
            and record["component_type"] and "/" not in record["course_code"])


def _add_group(dataset, group_keys, record, section):
    if section not in group_keys:
        programme, semester, letter = section
        group_id = f"STAFF-{programme.replace(' ', '-')}-{semester}{letter}"
        group_keys[section] = group_id
        dataset["groups"].append(dict(id=group_id, label=record["section"], programme_id=programme,
                                      semester=semester, size=None, tags=[], provenance="REAL", verification="UNKNOWN"))
    return group_keys[section]


def _new_offering(dataset, record, group_id, courses, teachers, durations, spans):
    sheet, row = record["sheet"], record["row"]
    programme = record["programme"].replace(" ", "-")
    source_id = f"STAFF-{programme}-" + sha256(f'{group_id}/{_key(record["course_code"])}'.encode()).hexdigest()[:12]
    provenance = dict(provenance="REAL", verification="UNKNOWN")
    code, kind, credits = record["course_code"], record["component_type"], record["credit_hours"]
    course = courses.get(_key(code))
    if course is None:
        course = dict(id=source_id, code=code, title=record["title"], components=[], **provenance)
        dataset["courses"].append(course)
        courses[_key(code)] = course
    component = next((item for item in course["components"] if item["type"] == kind and item.get("credit_hours") == credits
                      and _key(item.get("title") or course.get("title") or record["title"]) == _key(record["title"])), None)
    if component is None:
        component = dict(id=f"{source_id}-COMP", type=kind, title=record["title"], credit_hours=credits, **provenance)
        course["components"].append(component)
    teacher_key = _key(record["teacher"])
    if teacher_key not in teachers:
        teacher_id = f"{source_id}-T"
        teachers[teacher_key] = teacher_id
        dataset["teachers"].append(dict(id=teacher_id, label=record["teacher"], identity={"status": "UNKNOWN"}, **provenance))

    bookings = record["bookings"]
    issues = record["issues"]
    if any(booking["room_label"].casefold() == "online" for booking in bookings):
        issues.append("Online booking; physical-room scheduling requirements are not confirmed")
    if any(booking["duration_minutes"] not in durations for booking in bookings):
        issues.append("Observed duration does not fit the profile teaching grid exactly")
    sessions = [{"duration_minutes": booking["duration_minutes"]} for booking in bookings] if bookings and not issues and kind != "PROJECT" else None
    reason = None if sessions else "; ".join(issues) or "Project contact requirements are unconfirmed"
    record["offering_id"] = source_id
    offering = dict(id=source_id, course_id=course["id"], course_code=code, title=record["title"],
                    component_id=component["id"], component_type=kind, credit_hours=credits,
                    group_id=group_id, teacher_id=teachers[teacher_key], sessions=sessions,
                    unresolved_reason=reason,
                    status_raw=record["status"], contact_verification="UNKNOWN", source={"sheet": sheet, "row": row}, **provenance)
    dataset["offerings"].append(offering)
    if sessions:
        for index, booking in enumerate(bookings, 1):
            key = (booking["weekday"], clock_minutes(booking["start"]), clock_minutes(booking["end"]))
            if booking["room_code"] is None or key not in spans:
                issues.append(f"{booking['cell']}: duration imported; observed placement is outside the room inventory or teaching grid")
                continue
            dataset["baseline"].append({
                "offering_id": source_id, "session_index": index, "weekday": booking["weekday"],
                "start": booking["start"], "end": booking["end"], "room_code": booking["room_code"],
                "source_cell": f"{sheet}!{booking['cell']}", **provenance,
            })
    return offering


def _confirmed_published(dataset, records):
    """Confirm exact source matches as occupancy without changing the published rows."""
    offerings = {row["id"]: row for row in dataset["offerings"]}
    teachers = {row["id"]: _key(row["label"]) for row in dataset["teachers"]}
    groups = {row["id"]: _section_key(row.get("programme_id"), row["label"]) for row in dataset["groups"]}
    observed = set()
    for record in records:
        offering = offerings.get(record.get("offering_id") or record.get("existing_offering_id"))
        if not offering or record["component_type"] != offering["component_type"] or not record["teacher"] or not record["section"]:
            continue
        if tuple(teachers[t] for t in offering_members(offering, "teacher")) != (_key(record["teacher"]),):
            continue
        section = _section_key(record["programme"], record["section"])
        if not section or tuple(groups[g] for g in offering_members(offering, "group")) != (section,):
            continue
        for booking in record["bookings"]:
            if booking["room_code"] is None or f"Booking at {booking['cell']} is not completely understood" in record["issues"]:
                continue
            observed.add((offering["id"], f"{record['sheet']}!{booking['cell']}",
                          booking["weekday"], booking["start"], booking["end"], booking["room_code"]))
    fields = ("offering_id", "source_cell", "weekday", "start", "end", "room_code")
    confirmed = []
    for row in dataset["baseline"]:
        if tuple(row.get(key) for key in fields) in observed:
            offering = offerings[row["offering_id"]]
            confirmed.append(dict(booking=dict(row), group_ids=list(offering_members(offering, "group")),
                                  teacher_ids=list(offering_members(offering, "teacher")),
                                  resource_ids=offering.get("resource_ids", [])))
    return confirmed


def _room_only_bookings(dataset, records, sheets, source):
    """Retain explicit commitments from term-identified sheets without a schedulable course model."""
    programmes = {row["id"]: row.get("programme_id") for row in dataset["groups"]}
    modelled = {programmes[group] for offering in dataset["offerings"]
                if offering.get("sessions") and not offering.get("unresolved_reason")
                for group in offering_members(offering, "group")}
    term = " ".join(dataset["term"]["label"].casefold().split())
    titles = {name: " ".join(" ".join(cell.value for cell in rows.get(1, {}).values()).casefold().split())
              for name, rows in sheets.items()}
    identified = {name for name, title in titles.items() if term in title}
    result = []
    for record in records:
        programme = record["programme"]
        if (programme in modelled or programme not in identified or record["issues"] != ["No unambiguous explicit course/lab component"]):
            continue
        for index, booking in enumerate(record["bookings"], 1):
            if booking["room_code"] is None:
                continue
            cell = f"{record['sheet']}!{booking['cell']}"
            result.append(dict(
                id=f"STAFF-ROOM:{cell}:{index}", programme_id=programme, section=record["section"],
                teacher_label=record["teacher"], course_code=record["course_code"], room_code=booking["room_code"],
                weekday=booking["weekday"], start=booking["start"], end=booking["end"],
                source_cell=cell, source_sha256=source["sha256"], provenance="REAL", verification="VERIFIED",
            ))
    return result


def read_staff_workbook(profile, path: Path, *, include_programmes=True):
    """Return a revised dataset and a traceable import report, without writing either."""
    if profile.institution["id"] != "bahria-university":
        raise ValueError("Select a Bahria profile for this workbook adapter")
    workbook = path.read_bytes()
    source = dict(file=path.name, sha256=sha256(workbook).hexdigest(), verification="UNKNOWN")
    previous_import = profile.dataset.get("staff_workbook_import", {})
    previous = previous_import.get("report", {})
    already_merged = (previous.get("source", {}).get("sha256") == source["sha256"]
                      and (previous["programme_requirements_included"] or not include_programmes))
    if already_merged and "room_occupancy_evidence" in profile.dataset:
        return deepcopy(profile.dataset), deepcopy(previous)
    try:
        sheets = _sheets(workbook)
    except (BadZipFile, ElementTree.ParseError, KeyError, IndexError) as error:
        raise ValueError(f"Cannot read the workbook structure in {path.name}: {error}") from error
    title = " ".join(_value(sheets.get("BSCS", {}).get(1, {}), 1).split()).casefold()
    if profile.term["label"].casefold() not in title:
        raise ValueError(f"The workbook title does not identify the target term {profile.term['label']!r}")
    dataset = deepcopy(profile.dataset)
    dataset["schema_version"] = ROOM_OCCUPANCY_SCHEMA_VERSION
    if legacy_staff_matrix(dataset):
        del dataset["room_availability_matrix"]
    known_rooms = tuple(room["code"] for room in dataset["rooms"])
    observations, matrix, aliases = _matrix(sheets.get(_MATRIX_SHEET, {}), known_rooms)
    dataset["room_occupancy_evidence"] = {"source": {**source, "sheet": _MATRIX_SHEET}, "cells": observations}
    if already_merged:
        # Reinterpret the same workbook without re-merging its programme requirements or baseline.
        records = deepcopy(previous_import["programme_records"])
        report = {**deepcopy(previous), "matrix": matrix}
        aliases.extend(row for row in report["room_aliases"] if row["sheet"] != _MATRIX_SHEET)
    else:
        records, programmes = _programme_rows(sheets)
        report = {"source": source, "matrix": matrix, "programmes": programmes, "online_bookings": 0,
                  "programme_requirements_included": include_programmes}
        _merge_offerings(dataset, profile.policies, records, report, aliases, known_rooms, include_programmes)
    _audit_occupancy(observations, records, matrix, report["programmes"])
    confirmed = _confirmed_published(dataset, records)
    report["source_confirmed_published_bookings"] = len(confirmed)
    room_only = _room_only_bookings(dataset, records, sheets, source) if report["programme_requirements_included"] else []
    previous_hash = previous.get("source", {}).get("sha256")
    preserved = [row for row in dataset.get("published_room_bookings", ()) if not (
        row["id"].startswith("STAFF-ROOM:") and previous_hash and row.get("source_sha256") == previous_hash
    )]
    published_ids = {row["id"] for row in preserved}
    if preserved or room_only or "published_room_bookings" in dataset:
        dataset["published_room_bookings"] = [*preserved, *(row for row in room_only if row["id"] not in published_ids)]
    report["source_confirmed_room_only_bookings"] = len(room_only)
    report["room_aliases"] = aliases
    report["unresolved_room_labels"] = sorted({row["label"] for row in aliases if row["room"] is None})
    report["incomplete_records"] = [dict(sheet=row["sheet"], row=row["row"], course_code=row["course_code"], issues=row["issues"])
                                    for row in records if row["issues"]]
    report["notes"] = [
        "The worksheet records booking matches in referenced sheets. Its values, formulas and blanks do not establish room availability.",
        "Formula columns and overlapping published bookings were audited without recalculating the worksheet.",
        "Source confirmation of a published booking means an exact match to a named room, day, time, section and assigned teacher in the programme sheet.",
        "Existing profile offerings and their original placements take precedence over matching staff rows.",
    ]
    dataset["staff_workbook_import"] = {"report": report, "programme_records": records, "confirmed_published_bookings": confirmed}
    return dataset, report
