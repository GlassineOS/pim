# SPDX-License-Identifier: GPL-2.0-or-later
"""Just enough of iCalendar (RFC 5545) and vCard (RFC 6350) to find an item's identity, kind,
times and app-only (X-) properties, split a file into items and put X- lines back, without
ever re-writing a line it doesn't touch."""

import re

ITEM_KINDS = ("VEVENT", "VTODO", "VJOURNAL")
KIND_NAMES = {"VEVENT": "event", "VTODO": "todo", "VJOURNAL": "journal", "VCARD": "contact"}


def lines(text):
    """Physical lines without their line ends (CRLF or LF)."""
    return re.split(r"\r?\n", text.rstrip("\r\n"))


def logical(text):
    """Unfolded content lines, each as (first physical index, last physical index, line)."""
    out = []
    phys = lines(text)
    for i, ln in enumerate(phys):
        if ln[:1] in (" ", "\t") and out:
            a, _, cur = out[-1]
            out[-1] = (a, i, cur + ln[1:])
        else:
            out.append((i, i, ln))
    return out


def split_line(line):
    """(name, params, value); name upper-cased without a group, params raw."""
    inq = False
    for i, ch in enumerate(line):
        if ch == '"':
            inq = not inq
        elif ch == ":" and not inq:
            head, value = line[:i], line[i + 1:]
            break
    else:
        head, value = line, ""
    name, _, params = head.partition(";")
    if "." in name:
        name = name.split(".", 1)[1]
    return name.upper(), params, value


class Component:
    def __init__(self, name, start):
        self.name = name
        self.start = start          # index into logical lines of BEGIN
        self.end = None             # index of END
        self.props = []             # (logical index, name, params, value)
        self.children = []

    def get(self, name):
        for _, n, _, v in self.props:
            if n == name:
                return v
        return None


def parse(text):
    """Top-level components of a text (VCALENDAR or VCARDs) with their logical lines."""
    log = logical(text)
    roots, stack = [], []
    for idx, (_, _, ln) in enumerate(log):
        if not ln.strip():
            continue
        name, params, value = split_line(ln)
        if name == "BEGIN":
            c = Component(value.strip().upper(), idx)
            (stack[-1].children if stack else roots).append(c)
            stack.append(c)
        elif name == "END":
            if not stack:
                raise ValueError("END without BEGIN")
            stack.pop().end = idx
        elif stack:
            stack[-1].props.append((idx, name, params, value))
        else:
            raise ValueError("a line outside any component")
    if stack:
        raise ValueError("BEGIN:%s without END" % stack[-1].name)
    return log, roots


def item_components(text):
    """The item's own components: VEVENT/VTODO/VJOURNAL of a VCALENDAR, or the VCARD."""
    _, roots = parse(text)
    out = []
    for r in roots:
        if r.name == "VCALENDAR":
            out += [c for c in r.children if c.name in ITEM_KINDS]
        elif r.name == "VCARD":
            out.append(r)
    return out


def info(text):
    """{'uid', 'kind', 'modified', 'xprops'} of one item; raises ValueError for no item."""
    comps = item_components(text)
    if not comps:
        raise ValueError("no event, to-do, journal entry or contact in it")
    kinds = {c.name for c in comps}
    uids = {c.get("UID") for c in comps}
    modified = None
    for c in comps:
        for key in ("LAST-MODIFIED", "REV", "DTSTAMP"):
            v = c.get(key)
            if v:
                v = normalize_time(v)
                if v and (modified is None or v > modified):
                    modified = v
                break
    xprops = []
    for c in comps:
        xprops += [(c.name, c.get("RECURRENCE-ID"), n) for _, n, _, _ in c.props if n.startswith("X-")]
    return {"uid": next(iter(uids)) if len(uids) == 1 else None,
            "kind": next(iter(kinds)) if len(kinds) == 1 else None,
            "modified": modified, "xprops": xprops}


def normalize_time(v):
    """A sortable UTC-ish string from an iCalendar date-time or a vCard REV."""
    v = v.strip().replace("-", "").replace(":", "")
    m = re.match(r"(\d{8})(?:T(\d{6}))?", v)
    if not m:
        return None
    return m.group(1) + (m.group(2) or "000000")


def x_lines(text):
    """X- property lines of each item component, keyed by (component, RECURRENCE-ID)."""
    log, roots = parse(text)
    phys = lines(text)
    out = {}
    for c in _items(roots):
        key = (c.name, c.get("RECURRENCE-ID"))
        for idx, n, _, _ in c.props:
            if n.startswith("X-"):
                a, b, _ = log[idx]
                out.setdefault(key, []).append(phys[a:b + 1])
    return out


def _items(roots):
    for r in roots:
        if r.name == "VCALENDAR":
            yield from (c for c in r.children if c.name in ITEM_KINDS)
        elif r.name == "VCARD":
            yield r


def keep_x_props(current, incoming):
    """FR-045: when ``incoming`` has none of the X- properties that ``current`` has, return
    ``incoming`` with ``current``'s X- lines put back into the matching components; else None."""
    cur = x_lines(current)
    if not cur:
        return None
    new = x_lines(incoming)
    cur_names = {split_line(lns[0])[0] for v in cur.values() for lns in v}
    new_names = {split_line(lns[0])[0] for v in new.values() for lns in v}
    if cur_names & new_names:
        return None
    log, roots = parse(incoming)
    phys = lines(incoming)
    nl = "\r\n" if "\r\n" in incoming else "\n"
    inserts = {}
    for c in _items(roots):
        add = cur.get((c.name, c.get("RECURRENCE-ID")))
        if add:
            end_phys = log[c.end][0]
            inserts[end_phys] = [ln for group in add for ln in group]
    if not inserts:
        return None
    out = []
    for i, ln in enumerate(phys):
        if i in inserts:
            out += inserts[i]
        out.append(ln)
    return nl.join(out) + nl


def split_file(text):
    """Items of an iCalendar or vCard file: [(uid, kind, text)], each item self-contained
    (iCalendar: one VCALENDAR per UID with the file's calendar properties and the time zones
    it uses). Lines are copied as they are."""
    log, roots = parse(text)
    phys = lines(text)
    nl = "\r\n" if "\r\n" in text else "\n"

    def block(a_idx, b_idx):
        return phys[log[a_idx][0]:log[b_idx][1] + 1]

    out = []
    for r in roots:
        if r.name == "VCARD":
            uid = r.get("UID")
            out.append((uid, "VCARD", nl.join(block(r.start, r.end)) + nl))
        elif r.name == "VCALENDAR":
            head = [phys[log[i][0]:log[i][1] + 1] for i, n, _, _ in r.props]
            tzs = {}
            for c in r.children:
                if c.name == "VTIMEZONE":
                    tzs[c.get("TZID")] = block(c.start, c.end)
            groups = {}
            order = []
            for c in r.children:
                if c.name in ITEM_KINDS:
                    uid = c.get("UID")
                    if uid not in groups:
                        groups[uid] = []
                        order.append(uid)
                    groups[uid].append(c)
            for uid in order:
                comps = groups[uid]
                body = []
                used = set()
                for c in comps:
                    blk = block(c.start, c.end)
                    body += blk
                    for ln in blk:
                        for m in re.finditer(r'TZID=("?)([^;:"]+)\1', ln):
                            used.add(m.group(2))
                text_out = ["BEGIN:VCALENDAR"]
                for h in head:
                    text_out += h
                for tzid, blk in tzs.items():
                    if tzid in used:
                        text_out += blk
                text_out += body + ["END:VCALENDAR"]
                out.append((uid, comps[0].name, nl.join(text_out) + nl))
        else:
            raise ValueError("not an iCalendar or vCard file")
    return out
