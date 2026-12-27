# SPDX-License-Identifier: GPL-2.0-or-later
"""Days and times as a person says them, in German and English, worked out against a given
moment. Pure: ``parse(text, now)`` reads no clock, file or locale.

The text is read in passes. Each pass replaces what it understood with a marker, so no number
is read twice; what is left is filler. Markers are then put together: a range, a single day, a
clock time. What doesn't fit together raises ``Unclear`` with one plain sentence; text without
any day or time gives None."""

import calendar
import datetime as dt
import re

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
MAX_TEXT = 500
DAY = dt.timedelta(days=1)


class Unclear(Exception):
    """There is a day or a time in the text, but not one that can be told."""


class When:
    def __init__(self):
        self.first = None           # date; None: no day was said
        self.last = None            # date, inclusive
        self.scope = None           # "day", "days", "week", "weekend", "month"
        self.start = None           # dt.time
        self.end = None             # dt.time
        self.duration = None        # dt.timedelta
        self.part = None            # "am", "pm", "noon", "night": a part of the day was said
        self.next_only = False      # "the next appointment"
        self.repeating = False      # "every Monday"
        self.weekday_said = False   # the day came from a weekday name alone


def day_text(d, year=True):
    s = "%s %d %s" % (WEEKDAYS[d.weekday()], d.day, MONTHS[d.month - 1])
    return "%s %d" % (s, d.year) if year else s


# --- words -----------------------------------------------------------------------------------

_DE = ("null eins zwei drei vier fünf sechs sieben acht neun zehn elf zwölf dreizehn vierzehn "
       "fünfzehn sechzehn siebzehn achtzehn neunzehn zwanzig einundzwanzig zweiundzwanzig "
       "dreiundzwanzig vierundzwanzig").split()
_EN = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
       "fifteen sixteen seventeen eighteen nineteen twenty twenty-one twenty-two twenty-three "
       "twenty-four").split()
NUMBERS = {w: i for i, w in enumerate(_DE)}
NUMBERS.update({w: i for i, w in enumerate(_EN)})
NUMBERS.update({"ein": 1, "einen": 1, "eine": 1, "einer": 1, "a": 1, "an": 1, "fuenfundzwanzig": 25,
                "fünfundzwanzig": 25, "twenty-five": 25})
_ARTICLES = ("ein", "einen", "eine", "einer", "a", "an")


def _alt(words):
    return "(?:%s)" % "|".join(sorted((re.escape(w) for w in words), key=len, reverse=True))


# a number in digits or words; with NA also "a", "eine"
N = r"(?:\d{1,2}\b|%s\b)" % _alt([w for w in NUMBERS if w not in _ARTICLES])
NA = r"(?:\d{1,3}\b|%s\b)" % _alt(NUMBERS)
# an hour
_HOURS = [w for w, v in NUMBERS.items() if 0 < v <= 24 and w not in _ARTICLES[1:]]
H = r"(?:\d{1,2}(?!\d)|%s\b)" % _alt(_HOURS)
# after "um" or "at" alone, "ein" is an article ("um ein Treffen")
H_AFTER = r"(?:\d{1,2}(?!\d)|%s\b)" % _alt([w for w in _HOURS if w != "ein"])

_WEEKDAY_WORDS = {
    "montag": 0, "dienstag": 1, "mittwoch": 2, "donnerstag": 3, "freitag": 4, "samstag": 5,
    "sonnabend": 5, "sonntag": 6, "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}
WD = _alt(_WEEKDAY_WORDS)
_MONTH_WORDS = {}
for _i, _names in enumerate((
        "january januar jan jänner", "february februar feb", "march märz maerz mar mär", "april apr",
        "may mai", "june juni jun", "july juli jul", "august aug", "september sept sep",
        "october oktober oct okt", "november nov", "december dezember dec dez"), 1):
    for _w in _names.split():
        _MONTH_WORDS[_w] = _i
MO = _alt(_MONTH_WORDS)

_SPELLINGS = (("uebermorgen", "übermorgen"), ("naechst", "nächst"), ("uebernächst", "übernächst"),
              ("frueh", "früh"), ("fuenf", "fünf"), ("zwoelf", "zwölf"), ("’", "'"), ("—", "-"),
              ("–", "-"), ("‒", "-"))

NEXT = r"(?:nächst(?:e|en|er|es)?|kommend(?:e|en|er|es)?|next|coming|upcoming)"
THIS = r"(?:dies(?:e|en|er|es|em)|this|the current|aktuelle[nr]?)"
LAST = r"(?:letzt(?:e|en|er|es)?|vergangen(?:e|en|er|es)?|vorig(?:e|en|er|es)?|last|previous|past)"
AFTER_NEXT = r"übernächst(?:e|en|er|es)?"


# --- the passes ------------------------------------------------------------------------------

class _Reader:
    def __init__(self, text, now, looking):
        self.now, self.today, self.looking = now, now.date(), looking
        t = text[:MAX_TEXT].lower()
        for a, b in _SPELLINGS:
            t = t.replace(a, b)
        t = re.sub(r"[<>\x00-\x1f]", " ", t)
        self.t = " " + re.sub(r"\s+", " ", t).strip() + " "
        self.items = []             # what the markers stand for
        self.w = When()
        self.parts = set()
        self.span_days = None

    def sub(self, pattern, fn):
        """Replace each match by what fn says: a marker (kind, value), a string, or None to
        leave it."""
        def repl(m):
            r = fn(m)
            if r is None:
                return m.group(0)
            if isinstance(r, str):
                return r
            out = ""
            for kind, value in (r if isinstance(r, list) else [r]):
                self.items.append(value)
                out += " <%s%d> " % (kind, len(self.items) - 1)
            return out

        self.t = re.sub("  +", " ", re.sub(pattern, repl, self.t))

    def num(self, s):
        return int(s) if s.isdigit() else NUMBERS[s]

    # -- what isn't about time, repeats, "the next appointment", parts of the day --------------

    def words(self):
        self.sub(r"\b(?:guten morgen|good morning|guten abend|good evening|good night|gute nacht)\b",
                 lambda m: " ")

        def repeating(m):
            self.w.repeating = True
            return " " + (m.group(1) or "") + " "

        self.sub(r"\b(?:jede[nsr]?|every|each) (%s|tag|day|woche|week|monat|month|jahr|year)s?\b" % WD, repeating)
        self.sub(r"\b(?:täglich|wöchentlich|monatlich|daily|weekly|monthly)()\b", repeating)
        # "Dienstagmorgen", "Freitag Abend": the weekday and the part of the day
        self.sub(r"\b(%s)[ -]?(morgen|früh|vormittag|mittag|nachmittag|abend|nacht)\b" % WD,
                 lambda m: "%s %s " % (m.group(1), {"morgen": "morgens"}.get(m.group(2), m.group(2))))
        self.sub(r"\b(heute|gestern|am|jeden|tomorrow) morgen\b", lambda m: m.group(1) + " morgens")

        def upcoming(m):
            self.w.next_only = True
            return " "

        thing = r"(?:[\wäöüß-]*termin|ereignis|eintrag|appointment|event|meeting|entry)"
        self.sub(r"\b(?:nächste[rnms]?|next|upcoming) (?:(?!%s\b)[\wäöüß'-]+ ){0,1}?%s\b" % (
            r"(?:%s|woche|week|monat|month|wochenende|weekend)" % WD, thing), upcoming)
        self.sub(r"\b(?:what's next|what is next|was kommt als nächstes|als nächstes|next up)\b", upcoming)

    # -- "in 3 days", "in two hours", how long ------------------------------------------------

    def relative(self):
        def days(m):
            n, unit = self.num(m.group(1)), m.group(2)
            if unit.startswith(("tag", "day")):
                d = self.today + n * DAY
            elif unit.startswith(("woche", "week")):
                d = self.today + 7 * n * DAY
            else:
                d = _add_months(self.today, n)
            return "D", _Day(d, d, "day")

        self.sub(r"\b(?:(?:heute|today) )?in (%s) (tage?n?|days?|wochen?|weeks?|monate?n?|months?)\b" % NA, days)
        self.sub(r"\b(?:a week from today|heute über eine woche)\b",
                 lambda m: ("D", _Day(self.today + 7 * DAY, self.today + 7 * DAY, "day")))

        def later(delta):
            at = self.now.replace(second=0, microsecond=0, tzinfo=None) + delta
            d = at.date()
            return [("D", _Day(d, d, "day")), ("C", _Clock(at.hour, at.minute, literal=True))]

        self.sub(r"\bin (?:einer halben stunde|half an hour|a half hour)\b",
                 lambda m: later(dt.timedelta(minutes=30)))
        self.sub(r"\bin (%s) (stunden?|std\.?|hours?|hrs?|minuten?|minutes?|mins?)\b" % NA,
                 lambda m: later(dt.timedelta(minutes=self.num(m.group(1)) * (
                     1 if m.group(2).startswith("min") else 60))))

    def durations(self):
        def set_minutes(n):
            d = dt.timedelta(minutes=n)
            if self.w.duration not in (None, d):
                raise Unclear("I can't tell how long it takes.")
            self.w.duration = d
            return " "

        pre = r"(?:\b(?:für|for|dauert|lasting) )?"
        post = r"(?: lang| long)?"
        hours = r"(?:stunden?|std\b\.?|hours?|hrs?\b)"
        self.sub(pre + r"\b(?:anderthalb|eineinhalb|1[,.]5|one and a half) " + hours + post,
                 lambda m: set_minutes(90))
        self.sub(pre + r"\b(?:an|one|eine) (?:hour|stunde) (?:and a half|und eine halbe)\b" + post,
                 lambda m: set_minutes(90))
        self.sub(pre + r"\b(?:an hour and a half|zweieinhalb stunden)\b" + post,
                 lambda m: set_minutes(150 if "zwei" in m.group(0) else 90))
        self.sub(pre + r"\b(?:eine halbe stunde|half an hour|a half hour|halbstündig\w*)\b" + post,
                 lambda m: set_minutes(30))
        self.sub(pre + r"\b(?:eine dreiviertelstunde|dreiviertel stunde)\b" + post, lambda m: set_minutes(45))
        self.sub(pre + r"\b(?:eine viertelstunde|a quarter of an hour)\b" + post, lambda m: set_minutes(15))
        self.sub(pre + r"\b(%s)[ -](?:%s|minuten?\b|minutes?\b|mins?\b)%s" % (NA, hours, post),
                 lambda m: set_minutes(self.num(m.group(1)) * (60 if re.search(hours, m.group(0)) else 1)))

        def span(m):
            self.span_days = self.num(m.group(1) or m.group(2))
            return " "

        self.sub(r"\b(?:(?:für|for) (%s) (?:tage|days)(?: lang)?|(%s) (?:tage lang|days long))\b" % (NA, NA), span)

    # -- dates ----------------------------------------------------------------------------------

    def date(self, day, month, year=None):
        day, month = int(day), int(month)
        if year is not None:
            year = int(year)
            if year < 100:
                year += 2000
        try:
            if year is not None:
                return dt.date(year, month, day)
            y = self.today.year
            # looking back a little is meant for this year; adding never goes back
            floor = self.today - (31 * DAY if self.looking else 0 * DAY)
            for y in range(y - 1, y + 9):
                try:
                    d = dt.date(y, month, day)
                except ValueError:
                    continue
                if d >= floor:
                    return d
            raise ValueError
        except ValueError:
            raise Unclear("There is no such date.") from None

    def month_day(self, day):
        day = int(day)
        y, m = self.today.year, self.today.month
        for _ in range(12):
            if 1 <= day <= calendar.monthrange(y, m)[1] and dt.date(y, m, day) >= self.today:
                return dt.date(y, m, day)
            y, m = (y, m + 1) if m < 12 else (y + 1, 1)
        raise Unclear("There is no such date.")

    def dates(self):
        day = r"(\d{1,2})(?:st\b|nd\b|rd\b|th\b|\.)?"
        year = r"(?:,? (\d{4}))?"
        to = r" ?(?:bis(?: zum)?|to|until|till|through|-) ?(?:the )?"

        def two(a, b):
            if b < a:
                raise Unclear("Those dates are the wrong way round.")
            return "D", _Day(a, b, "days")

        def one(d):
            return "D", _Day(d, d, "date")

        # "vom 3. bis 5. januar", "3-5 january"
        def day_range(m):
            b = self.date(m.group(2), _MONTH_WORDS[m.group(3)], m.group(4))
            a = self.date(m.group(1), _MONTH_WORDS[m.group(3)], m.group(4) or b.year)
            return two(a, b)

        self.sub(r"\b%s%s%s (?:of )?(%s)\b\.?%s" % (day, to, day, MO, year), day_range)

        def month_range(m):
            b = self.date(m.group(3), _MONTH_WORDS[m.group(1)], m.group(4))
            a = self.date(m.group(2), _MONTH_WORDS[m.group(1)], m.group(4) or b.year)
            return two(a, b)

        self.sub(r"\b(%s)\.? %s%s%s\b(?! ?[:.]\d| ?(?:uhr|pm|am)\b)%s" % (MO, day, to, day, year), month_range)
        self.sub(r"\b(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)",
                 lambda m: one(self.date(m.group(3), m.group(2), m.group(1))))
        self.sub(r"(?<![\d.:])(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})?(?![\d:])(?! ?uhr)",
                 lambda m: None if re.search(r"\b(?:um|at|gegen) $", self.t[:m.start()]) and not m.group(3)
                 else one(self.date(m.group(1), m.group(2), m.group(3))))
        self.sub(r"\b(am|den|vom|on|bis) (\d{1,2})\.(\d{1,2})\b(?![\d.:])(?! ?uhr)",
                 lambda m: [("W", m.group(1)), one(self.date(m.group(2), m.group(3)))])
        self.sub(r"\b%s (?:of )?(%s)\b\.?%s" % (day, MO, year),
                 lambda m: one(self.date(m.group(1), _MONTH_WORDS[m.group(2)], m.group(3))))
        self.sub(r"\b(%s)\.? (?:the )?(\d{1,2})(?:st\b|nd\b|rd\b|th\b|\b)(?! ?[:.]\d| ?(?:uhr|pm|am|o'clock)\b)%s"
                 % (MO, year), lambda m: one(self.date(m.group(2), _MONTH_WORDS[m.group(1)], m.group(3))))
        self.sub(r"\b(?:am|den|zum) (\d{1,2})\.(?![\d])|\b(?:on )?the (\d{1,2})(?:st|nd|rd|th)\b",
                 lambda m: one(self.month_day(m.group(1) or m.group(2))))

        def whole_month(m):
            month = _MONTH_WORDS[m.group(1)]
            y = int(m.group(2)) if m.group(2) else self.today.year + (month < self.today.month)
            first = dt.date(y, month, 1)
            return "D", _Day(max(first, self.today) if first <= self.today else first,
                             dt.date(y, month, calendar.monthrange(y, month)[1]), "month")

        self.sub(r"\b(?:im|in) (%s)\b%s" % (MO, year), whole_month)

    # -- clock times ----------------------------------------------------------------------------

    def clocks(self):
        def clock(h, m=0, mer=None, literal=False, shift=0):
            """shift: minutes before (negative) or after the spoken hour."""
            h, m = self.num(h) if isinstance(h, str) else h, int(m)
            if h > 24 or m > 59 or (h == 24 and m):
                raise Unclear("That is not a time of day.")
            if shift < 0:
                total = h * 60 + m + shift
                if h == 1:          # "quarter to one" is 12:45
                    total += 12 * 60
                h, m = divmod(total % (24 * 60), 60)
            elif shift:
                h, m = divmod((h * 60 + m + shift) % (24 * 60), 60)
            return "C", _Clock(h % 24, m, mer, literal)

        mins = {"fünf": 5, "zehn": 10, "fünfzehn": 15, "zwanzig": 20, "fünfundzwanzig": 25, "five": 5,
                "ten": 10, "twenty": 20, "twenty-five": 25, "twenty five": 25, "viertel": 15,
                "quarter": 15, "a quarter": 15}
        word_min = _alt(mins)
        de_min = r"(?:\d{1,2}(?: minuten)?|%s)" % _alt(["fünf", "zehn", "zwanzig", "fünfundzwanzig", "viertel"])

        def minutes(s):
            s = s.replace(" minuten", "").replace(" minutes", "")
            return int(s) if s.isdigit() else mins[s]

        # "fünf vor halb zehn", "fünf nach halb neun"
        self.sub(r"\b(%s) (vor|nach) halb (%s)" % (de_min, H),
                 lambda m: clock(m.group(3), shift=-30 + minutes(m.group(1)) * (1 if m.group(2) == "nach" else -1)))
        self.sub(r"\bdrei ?viertel (%s)" % H, lambda m: clock(m.group(1), shift=-15))
        self.sub(r"\b(%s) (vor|nach) (%s)(?! ?(?:tage|wochen|stunden|minuten|monate|jahre)\b)" % (de_min, H),
                 lambda m: clock(m.group(3), shift=minutes(m.group(1)) * (1 if m.group(2) == "nach" else -1)))
        self.sub(r"\bhalb (%s)" % H, lambda m: clock(m.group(1), shift=-30))
        self.sub(r"\bviertel (%s)" % H, lambda m: clock(m.group(1), shift=-45))
        self.sub(r"\bhalf (?:past )?(%s)" % H, lambda m: clock(m.group(1), shift=30))
        self.sub(r"(?<!from )\b(%s|\d{1,2} minutes) (past|after|to) (%s)" % (word_min, H),
                 lambda m: clock(m.group(3), shift=minutes(m.group(1)) * (-1 if m.group(2) == "to" else 1)))

        def mer(s):
            return None if not s else "am" if s.startswith("a") else "pm"

        # "am" is English only when it isn't the German "am Montag"
        am = (r"(?:a\.m\.|a\.m\b|p\.m\.|p\.m\b|pm\b|am\b(?! (?:%s|<D|<W|morgen|abend|nachmittag|vormittag|"
              r"mittag|wochenende|\d)))" % WD)
        self.sub(r"(?<![\d.])(\d{1,2}):(\d{2})(?!\d)(?: ?uhr\b| ?h\b)?(?: ?(%s))?" % am,
                 lambda m: clock(m.group(1), m.group(2), mer(m.group(3)), m.group(1).startswith("0")))
        self.sub(r"(?<![\d.])(\d{1,2})\.(\d{2}) ?(?:uhr\b|h\b|(%s))" % am,
                 lambda m: clock(m.group(1), m.group(2), mer(m.group(3)), m.group(1).startswith("0")))
        self.sub(r"\b(um|at|gegen|ab|bis|von) (\d{1,2})\.(\d{2})(?![\d.])",
                 lambda m: [("W", m.group(1)), clock(m.group(2), m.group(3), literal=m.group(2).startswith("0"))])
        self.sub(r"\b(%s) ?(?:uhr|o'clock)(?: ?([0-5]\d)\b| (dreißig|fünfzehn|fünfundvierzig))?" % H,
                 lambda m: clock(m.group(1), m.group(2) or {"dreißig": 30, "fünfzehn": 15, "fünfundvierzig": 45}.get(
                     m.group(3), 0)))
        self.sub(r"(?<![\d.:])(\d{1,2}) ?h\b", lambda m: clock(m.group(1)))
        self.sub(r"(?<![\d.:])(\d{3,4}) ?(%s)" % am,
                 lambda m: clock(m.group(1)[:-2], m.group(1)[-2:], mer(m.group(2))))
        self.sub(r"\b(%s) ?(%s)" % (H, am), lambda m: clock(m.group(1), 0, mer(m.group(2))))
        self.sub(r"\b(?:high noon|noon|midday)\b", lambda m: clock(12, literal=True))
        self.sub(r"\b(?:midnight|mitternacht)\b", lambda m: clock(0, literal=True))
        en_min = {"thirty": 30, "fifteen": 15, "forty-five": 45, "forty five": 45}
        units = (r"(?! ?(?:\.\d|:\d|%|€|\$|tage?n?\b|days?\b|wochen?\b|weeks?\b|euro\b|prozent\b|percent\b|"
                 r"minuten?\b|minutes?\b|stunden?\b|hours?\b))")
        self.sub(r"(?:\b(um|at|gegen|ab)|(@)) (?:ca\. |etwa |about |around )?(%s)(?! of\b)(?: (%s))?%s" % (
            H_AFTER, _alt(en_min), units),
            lambda m: [("W", m.group(1) or m.group(2)),
                       clock(m.group(3), en_min.get(m.group(4), 0), literal=m.group(3).startswith("0"))])
        self.sub(r"\b(um|at) (0\d)([0-5]\d)(?![\d.:])",
                 lambda m: [("W", m.group(1)), clock(m.group(2), m.group(3), literal=True)])
        # ranges where a number has no unit of its own: "von 14 bis <16>", "<14> bis 16"
        def bare(s):
            return clock(s, literal=s.startswith("0"))

        sep = r" ?(bis|to|till|until|-) ?"
        self.sub(r"\b(von|from) (%s)%s(%s)%s" % (H, sep, H, units),
                 lambda m: [bare(m.group(2)), ("W", "bis"), bare(m.group(4))])
        self.sub(r"\b(zwischen|between) (%s) (?:und|and) (%s)%s" % (H, H, units),
                 lambda m: [bare(m.group(2)), ("W", "bis"), bare(m.group(3))])
        self.sub(r"\b(?:von|from|zwischen|between) (<C\d+>) (?:bis|to|till|until|und|and|-) (<C\d+>)",
                 lambda m: "%s bis %s" % (m.group(1), m.group(2)))
        self.sub(r"\b(?:von|from|zwischen|between) (%s) (?:und|and|bis|to|-) (<C\d+>)" % H,
                 lambda m: "%s bis %s" % (_mark(self, bare(m.group(1))), m.group(2)))
        self.sub(r"(?<![\w.:])(%s)%s(<C\d+>)" % (H, sep), lambda m: "%s bis %s" % (_mark(self, bare(m.group(1))), m.group(3)))
        self.sub(r"(<C\d+>)%s(%s)(?![\w.:])%s" % (sep, H, units),
                 lambda m: "%s bis %s" % (m.group(1), _mark(self, bare(m.group(3)))))

    # -- days -------------------------------------------------------------------------------------

    def periods(self):
        monday = self.today - self.today.weekday() * DAY

        def week(offset):
            a = monday + 7 * offset * DAY
            return "D", _Day(max(a, self.today) if offset == 0 else a, a + 6 * DAY, "week")

        def which(word):
            if re.fullmatch(AFTER_NEXT, word):
                return 2
            if re.fullmatch(NEXT, word):
                return 1
            if re.fullmatch(LAST, word):
                return -1
            return 0

        mod = r"(%s|%s|%s|%s)" % (AFTER_NEXT, NEXT, THIS, LAST)
        self.sub(r"\b(?:the )?week after next\b", lambda m: week(2))

        def weekend(m):
            offset = which(m.group(1) or "this")
            sat = monday + 5 * DAY
            if offset == 1 and self.today.weekday() < 5:
                offset = 0          # "next weekend" on a working day is the coming one
            sat += 7 * offset * DAY
            return "D", _Day(max(sat, self.today) if offset == 0 else sat, sat + DAY, "weekend")

        self.sub(r"\b(?:(?:am|at the|on the|over the) )?(?:%s )?(?:wochenende|weekend)\b" % mod, weekend)
        self.sub(r"\b%s (?:woche|week)\b" % mod, lambda m: week(which(m.group(1))))

        def month(m):
            offset = which(m.group(1))
            first = _add_months(self.today.replace(day=1), offset)
            last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
            return "D", _Day(self.today if offset == 0 else first, last, "month")

        self.sub(r"\b%s (?:monat|month)\b" % mod, month)

    def days(self):
        def day(offset):
            d = self.today + offset * DAY
            return "D", _Day(d, d, "day")

        self.sub(r"\b(?:the )?day after tomorrow\b|\bübermorgen\b", lambda m: day(2))
        self.sub(r"\bvorgestern\b|\bthe day before yesterday\b", lambda m: day(-2))
        self.sub(r"\b(?:heute|today)\b(?:'s)?", lambda m: day(0))

        def tonight(m):
            self.parts.add("pm")
            return day(0)

        self.sub(r"\btonight\b", tonight)
        self.sub(r"\b%s (morgens|morning|früh|vormittag|mittag|nachmittag|afternoon|abend|evening)\b" % THIS,
                 lambda m: [day(0), ("W", m.group(1))])
        self.sub(r"(?<!am )(?<!jeden )\b(?:morgen|tomorrow|tmrw)\b(?:'s)?", lambda m: day(1))
        self.sub(r"\b(?:gestern|yesterday)\b(?:'s)?", lambda m: day(-1))

        def weekday(m):
            word, n = m.group(1) or "", _WEEKDAY_WORDS[m.group(2)]
            ahead = (n - self.today.weekday()) % 7
            kind = "weekday"
            if re.fullmatch(AFTER_NEXT, word):
                ahead = (ahead or 7) + 7
                kind = "weekday-after"
            elif re.fullmatch(NEXT, word):
                ahead = ahead or 7
                kind = "weekday-next"
            elif re.fullmatch(LAST, word):
                ahead = ahead - 7
                kind = "weekday-last"
            d = self.today + ahead * DAY
            return "D", _Day(d, d, kind, n)

        self.sub(r"\b(?:(%s|%s|%s|%s) )?(%s)(?:'s|s)?\b" % (AFTER_NEXT, NEXT, THIS, LAST, WD), weekday)

    def dayparts(self):
        def part(name):
            def f(m):
                self.parts.add(name)
                return " "
            return f

        self.sub(r"\b(?:morgens|früh|vormittags?|am morgen|in the morning|morning)\b", part("am"))
        self.sub(r"\b(?:(?:um die |zur )?mittagszeit|mittags|(?:am|zu|gegen|um) mittag|mittag|at lunchtime|"
                 r"lunchtime)\b", part("noon"))
        self.sub(r"\b(?:nachmittags?|abends?|afternoon|evening|in the evening)\b", part("pm"))
        self.sub(r"\b(?:nachts?|at night)\b", part("night"))

    # -- putting it together ------------------------------------------------------------------

    def markers(self, kind):
        return [(m.start(), m.end(), self.items[int(m.group(1))])
                for m in re.finditer(r"<%s(\d+)>" % kind, self.t)]

    def between(self, a, b):
        """The words between two markers, the words the passes kept among them."""
        s = self.t[a[1]:b[0]]
        s = re.sub(r"<W(\d+)>", lambda m: " %s " % self.items[int(m.group(1))].split(" <")[0], s)
        return " ".join(s.split())

    def put_days(self):
        found = self.markers("D")
        periods = [x for x in found if x[2].kind in ("week", "weekend", "month")]
        weekdays = [x for x in found if x[2].kind.startswith("weekday")]
        dates = [x for x in found if x[2].kind == "date"]
        w = self.w
        if periods and len(found) > len(periods):
            # "Tuesday next week", "nächste Woche Dienstag"
            p = periods[0][2]
            if len(periods) != 1 or p.kind != "week" or len(weekdays) != len(found) - 1:
                raise Unclear("I can't tell which day you mean.")
            monday = p.last - 6 * DAY
            found = [(a, b, _Day(monday + d.weekday * DAY, monday + d.weekday * DAY, "day"))
                     for a, b, d in weekdays]
        elif weekdays and dates:
            # "Monday, 28 December": the date counts, the weekday must agree
            if len(weekdays) != 1 or weekdays[0][2].weekday != dates[0][2].first.weekday():
                if len(weekdays) == len(dates) == 1:
                    d = dates[0][2].first
                    raise Unclear("%s is a %s, not the weekday you named." % (
                        day_text(d)[4:], calendar.day_name[d.weekday()]))
            else:
                found = [x for x in found if not x[2].kind.startswith("weekday")]
        if not found:
            return
        days = [x[2] for x in found]
        if len(days) == 1:
            d = days[0]
            w.first, w.last, w.scope = d.first, d.last, d.kind if d.kind in ("week", "weekend", "month") else "day"
            w.weekday_said = d.kind in ("weekday", "weekday-next")
            if d.first != d.last and w.scope == "day":
                w.scope = "days"
        elif all(d.first == days[0].first and d.last == days[0].last for d in days):
            w.first, w.last, w.scope = days[0].first, days[0].last, "day"
        elif len(days) == 2:
            a, b = days
            between = self.between(found[0], found[1])
            last = b.last
            if re.fullmatch(r"(?:bis(?: zum)?|to|till|until|through|thru|-)", between):
                if last < a.first and b.kind.startswith("weekday"):
                    last += 7 * DAY
                if last < a.first:
                    raise Unclear("Those days are the wrong way round.")
            elif not (re.fullmatch(r"(?:und|and|&|,|sowie|und am|and on)", between) and b.first == a.last + DAY):
                raise Unclear("I can't tell which day you mean.")
            w.first, w.last, w.scope = a.first, last, "days"
        else:
            raise Unclear("I can't tell which day you mean.")

    def resolve(self, c, mer=None, part=None):
        """The hour of the day of a clock as said."""
        h, mer = c.hour, c.mer or mer
        if mer:
            if h > 12:
                if mer == "am":
                    raise Unclear("That is not a time of day.")
                return dt.time(h, c.minute)
            return dt.time(h % 12 + (12 if mer == "pm" else 0), c.minute)
        if c.literal or h == 0 or h > 12:
            return dt.time(h, c.minute)
        if part == "am":
            h = 0 if h == 12 else h
        elif part == "pm":
            h = h if h == 12 else h + 12
        elif part == "noon":
            h = h + 12 if h < 5 else h
        elif part == "night":
            h = 0 if h == 12 else h + 12 if h >= 6 else h
        elif h < 8:
            h += 12             # the reading between 08:00 and 20:00
        return dt.time(h, c.minute)

    def put_clocks(self):
        found = self.markers("C")
        w = self.w
        part = None
        if len(self.parts) == 1:
            part = next(iter(self.parts))
        elif "noon" in self.parts:
            part = "noon"
        w.part = part
        if not found:
            if part == "noon":
                w.start = dt.time(12)
            return
        clocks = [x[2] for x in found]
        if len(clocks) == 2 and clocks[0] != clocks[1]:
            between = self.between(found[0], found[1])
            if not re.fullmatch(r"(?:bis|to|till|until|-|und bis|and until)(?: (?:um|at))?", between):
                raise Unclear("I can't tell which time you mean.")
            a, b = clocks
            end = self.resolve(b, part=part)
            start = self.resolve(a, b.mer, part)
            if start.hour >= 18 and b.hour <= 6 and not b.mer:
                end = dt.time(b.hour, b.minute)         # "22 bis 1 Uhr" is past midnight
            if a.mer is None and b.mer and start >= end:
                start = self.resolve(a, "am" if b.mer == "pm" else "pm")     # "11 to 1 pm"
            if end <= start and b.mer is None and not b.literal and end.hour < 12:
                later = end.replace(hour=end.hour + 12)
                if later > start:
                    end = later
            if end == start or (end < start and not (start.hour >= 18 and end.hour <= 6)):
                raise Unclear("The end is not after the start.")
            w.start, w.end = start, end
        elif len(clocks) <= 2:
            c = clocks[0]
            before = self.t[:found[0][0]]
            words = re.findall(r"<W(\d+)>\s*$", before)
            if re.search(r"\b(?:bis|until|till) *$", before) or (words and self.items[int(words[0])] in (
                    "bis", "until", "till")):
                raise Unclear("I can't tell when it starts.")
            w.start = self.resolve(c, part=part)
            # "heute um 8" after eight in the morning is tonight
            if (c.hour == 8 and not c.literal and not c.mer and not part and w.first in (None, self.today)
                    and dt.datetime.combine(self.today, w.start) <= self.now.replace(tzinfo=None)):
                w.start = w.start.replace(hour=20)
        else:
            raise Unclear("I can't tell which time you mean.")

    def run(self):
        self.words()
        self.relative()
        self.durations()
        self.dates()
        self.periods_and_clocks()
        self.days()
        self.dayparts()
        self.put_days()
        self.put_clocks()
        w = self.w
        if self.span_days and w.first and w.first == w.last:
            if not 1 <= self.span_days <= 31:
                raise Unclear("I can't tell how many days it takes.")
            w.last = w.first + (self.span_days - 1) * DAY
            w.scope = "days" if self.span_days > 1 else w.scope
        if w.first is None and w.start is None and w.part is None and not w.next_only:
            return w if (w.duration or w.repeating) else None
        if w.next_only and w.first is not None:
            w.next_only = False
        # a weekday whose time has passed today is the one next week
        if (w.weekday_said and not self.looking and w.first == self.today and w.start is not None
                and dt.datetime.combine(w.first, w.start) < self.now.replace(tzinfo=None)):
            w.first = w.last = w.first + 7 * DAY
        return w

    def periods_and_clocks(self):
        # weeks first: "next week" must not be read as a time, "halb" never as a day
        self.periods()
        self.clocks()


def _mark(reader, item):
    kind, value = item
    reader.items.append(value)
    return "<%s%d>" % (kind, len(reader.items) - 1)


class _Day:
    def __init__(self, first, last, kind, weekday=None):
        self.first, self.last, self.kind, self.weekday = first, last, kind, weekday


class _Clock:
    def __init__(self, hour, minute, mer=None, literal=False):
        self.hour, self.minute, self.mer, self.literal = hour, minute, mer, literal

    def __eq__(self, other):
        return (self.hour, self.minute, self.mer) == (other.hour, other.minute, other.mer)


def _add_months(d, n):
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return dt.date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def parse(text, now, looking=False):
    """What ``text`` says about when, against ``now`` (a local datetime); None when it says
    nothing about it. ``looking``: the text asks what is there, so the past is allowed."""
    try:
        return _Reader(text or "", now, looking).run()
    except (OverflowError, ValueError) as e:
        raise Unclear("I can't tell which day or time you mean.") from e
