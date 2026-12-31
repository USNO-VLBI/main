#! /usr/bin/env python3

'''IVS master schedule file

usage:

- `s = get_session('r41061')` lookup a session (case-insensitive)
- `m = Master()` read and merge all master files
- `m = Master('master2021.txt')` read a single master file
- `s = m['r41061']` get session from a particular master (case-insensitive)
- `s.stations['Kk']` get whether station participated (case-insensitive)
'''

from typing import Callable
from collections.abc import Collection, Iterable, Iterator, Mapping, MutableMapping
from functools import cache
import argparse
import datetime as dt
import fnmatch
import glob
import json
import math
import os
import re
import shlex
import stat
import sys
import vlbi

FORMAT_DATES = {'1.0': dt.datetime(2001, 8, 21), '2.0': dt.datetime(2022, 11, 1)}
FORMAT_AUTHS = {'1.0': 'CCT&NRV', '2.0': 'CAD&CCT'}
MONS = tuple('JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC'.split())
MONTHS = (
    'January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December'
)
RE_MAGIC = re.compile(r'''
    \#\#\s*master\sfile\sformat\sversion\s(\S+)  # format
    (?:\s+(\d{4})[^\d](\d\d)[^\d](\d\d))?(.*)  # format date, author
''', re.I | re.X)
RE_MASTER = re.compile(r'(?:^|/)master(\d\d(\d\d)?)(?:-(.*)(?<!notes))?\.txt$', re.I | re.X)
RE_TITLE = re.compile(r'\bschedule\b', re.I)
RE_YEAR = re.compile(r'\b\d{4}\b')
RE_UPDATE = re.compile(rf'''
    \s*(?:last\s+)?updated
    (?:[\s-]*({'|'.join(MONTHS)})\s*(\d\d?)[\s,]+(\d\d\d\d))?
    [\s-]*([^\s-].*)?
''', re.I | re.X)
RE_PARTICIPATION = re.compile(r'\s*((?:\S\S)*)(?:\s*-\s*((?:\S\S)*))?\s*$')
SPLIT_STATIONS = re.compile(r'..').findall


def NOOP(*_, **__):
    '''Do nothing'''


def listdir(path: str, strict: bool = False):
    '''Same as `os.listdir` but only raise `OSError` if `strict` is truthy'''
    try:
        return os.listdir(path)
    except OSError:
        if strict:
            raise
    return []


def _path_year(path: str) -> int | None:
    '''Return 4-digit year from a master file path, or `None`'''
    if r := RE_MASTER.search(path):
        y = int(r[1])
        return y if r[2] else y + (1900 if y >= 70 else 2000)
    return None


def get_session(
    code: str, *path: str, near: int | None = None, year: int | Collection[int] | None = None,
    strict: bool = False, callback: Callable[[str], None] = NOOP
) -> 'Session':
    '''Return Session with code from disk

    - `code` is case insensitive
    - `near` is a year near the session to speed up searching
    - `path` defaults to `$CORRPATH/etc/*{master,control}`
    - `callback` is called with a file path when reading a file
    '''
    for a_path in Master.find(*path, near=near, year=year, strict=strict):
        (callback or NOOP)(a_path)
        try:
            return Master(a_path)[code]
        except OSError:
            if strict:
                raise
        except KeyError:
            continue
    raise KeyError(code)


@cache
def _type_map() -> dict[str, str]:
    '''Load `{session_code: type_name}` mapping from `master-type-map.json`'''
    with open(os.path.join(vlbi.ROOT, 'etc', 'master-type-map.json')) as f:
        data: dict[str, list[str]] = json.load(f)
    return {code.lower(): type_name for type_name, codes in data.items() for code in codes}


def type_of(code: str) -> str:
    '''Type code for a session'''
    return _type_map().get(code.lower(), code.upper())


class Participation(MutableMapping[str, bool]):
    '''Maps `str` 2-char station ID to `bool` participation status'''

    def __init__(self, source: str | Mapping[str, bool] | None = None):
        self._data = {}
        if isinstance(source, str):
            if not (r := RE_PARTICIPATION.match(source)):
                raise ValueError(f'invalid stations: {source}')
            self._data.update((i, True) for i in SPLIT_STATIONS(r[1] or ''))
            self._data.update((i, False) for i in SPLIT_STATIONS(r[2] or ''))
        elif source:
            self.update(source)

    @property
    def participating(self) -> frozenset[str]:
        '''2-char station IDs for stations that are participating'''
        return frozenset(i for i, p in self._data.items() if p)

    @property
    def not_participating(self) -> frozenset[str]:
        '''2-char station IDs for stations that are not participating'''
        return frozenset(i for i, p in self._data.items() if not p)

    def __getitem__(self, station: str) -> bool:
        return self._data[station.capitalize()]

    def __setitem__(self, station: str, participating: bool):
        self._data[station.capitalize()] = bool(participating)

    def __delitem__(self, station: str):
        del self._data[station.capitalize()]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return self.__class__.__name__ + '(' + repr(str(self)) + ')'

    def __str__(self) -> str:
        y = ''.join(i for i, p in self._data.items() if p)
        n = ''.join(i for i, p in self._data.items() if not p)
        return y + (' -' if y and n else '-' if n else '') + n


class Session(tuple):
    '''IVS master session schedule session'''

    _fields = (
        'code', 'type', 'date', 'time', 'duration', 'stations', 'scheduler', 'correlator', 'analyzer', 'status', 'dbc',
        'delay', 'name', 'pf', 'mk4'
    )

    __slots__ = ()

    def __new__(
        cls, code: str | None = None, type: str | None = None, date: dt.date | None = None,
        time: dt.time | None = None, duration: dt.timedelta | None = None, stations: Participation | None = None,
        scheduler: str | None = None, correlator: str | None = None, analyzer: str | None = None,
        status: dt.date | str | None = None, dbc: str | None = None, delay: float | None = None,
        name: str | None = None, pf: float | None = None, mk4: int | None = None
    ):
        return tuple.__new__(cls, (
            code, type, date, time, duration, stations, scheduler, correlator, analyzer, status,
            dbc, delay, name, pf, mk4
        ))

    @property
    def code(self) -> str:
        '''session code (e.g. R4444)'''
        return self[0]

    @property
    def type(self) -> str:
        '''session type, version 2.0 only, (e.g. IVS-R4)'''
        if self[1] is None:
            return type_of(self[0])
        return self[1]

    @property
    def date(self) -> dt.date:
        '''session start time'''
        return self[2]

    @property
    def time(self) -> dt.time:
        '''session start time'''
        return self[3]

    @property
    def datetime(self) -> dt.datetime | None:
        '''session start datetime, or `None` if `time is None`'''
        return dt.datetime.combine(self[2], self[3]) if self[3] else None

    @property
    def duration(self) -> dt.timedelta:
        '''approximate session length'''
        return self[4]

    @property
    def stations(self) -> Participation:
        '''station participation'''
        return self[5]

    @property
    def scheduler(self) -> str:
        '''IVS operation center'''
        return self[6]

    @property
    def correlator(self) -> str:
        '''IVS correlation center'''
        return self[7]

    @property
    def analyzer(self) -> str:
        '''IVS analysis center'''
        return self[8]

    @property
    def status(self) -> dt.date | str:
        '''release date or status code'''
        return self[9]

    @property
    def dbc(self) -> str:
        '''2-char legacy X-band database code'''
        return self[10]

    @property
    def delay(self) -> float:
        '''days from observation through analysis'''
        return self[11]

    @property
    def name(self) -> str:
        '''session name, version 1.0 only, (e.g. IVS-R4444)'''
        return self[0].upper() if self[12] is None else self[12]

    @property
    def pf(self) -> float:
        '''"processing factor", version 1.0 only'''
        return self[13]

    @property
    def mk4(self) -> int:
        '''4-digit Mk4 session number, version 1.0 only'''
        return self[14]

    @property
    def format_version(self) -> str:
        '''Highest native format version number for this record'''
        return '2.0' if self[1] is not None else '1.0'

    @property
    def db(self) -> str:
        '''database name'''
        return f'{self[2]:%Y%m%d}-{self[0].lower()}'

    @property
    def legacy_db(self) -> str:
        '''legacy database name (e.g. `21JAN01XX`)'''
        t = self[2]
        return f'{t:%y}{MONS[t.month - 1]}{t:%d}{self[10]:2}'

    def _asdict(self) -> dict:
        '''convert to new dict'''
        return dict(zip(self._fields, self))

    def __getnewargs__(self) -> tuple:
        '''used by copy and pickle'''
        return tuple(self)

    def __repr__(self) -> str:
        return 'Session(' + ', '.join(f'{f}={v!r}' for f, v in zip(self._fields, self) if v is not None) + ')'

    def __str__(self) -> str:
        '''string representation (valid line for master schedule file)'''
        return '|%s|' % '|'.join(self.strings())

    def strings(self, format_version: str | None = None) -> tuple[str, ...]:
        '''Fields for `master*.txt`'''
        if (format_version or self.format_version) == '1.0':
            # status
            status = self.status or None
            if isinstance(status, dt.date):
                status = f'{status:%y}{MONS[status.month - 1]}{status:%d}'
            # processing factor
            pf = ''
            if self.pf:
                pf = str(pf)
                if len(pf) < 3:
                    pf = f'{float(self.pf):0.1f}'
            # duration
            duration = ''
            if self.duration:
                duration = str(math.ceil(self.duration.total_seconds() / 3600))
            # everything else
            return (
                self.name or '',
                (self.code or '').upper(),
                f'{MONS[self.date.month - 1]}{self.date:%d}',
                f'{self.date:%j}'.lstrip('0'),
                '' if self.time is None else f'{self.time:%H:%M}',
                duration,
                str(self.stations),
                self.scheduler or '',
                self.correlator or '',
                status or '',
                pf,
                self.dbc or '',
                self.analyzer or '',
                str('' if self.delay is None else self.delay),
                str('' if self.mk4 is None else self.mk4)
            )
        duration = ''
        if self.duration:
            m = math.ceil(self.duration.total_seconds() / 60)
            duration = f'{m // 60:d}:{m % 60:02d}'
        # status
        if isinstance(self.status, dt.date):
            status_str = f'{self.status:%Y%m%d}'
        else:
            status_str = self.status or ''
        # everything else
        return (
            self.type or '',
            f'{self.date:%Y%m%d}',
            self.code or '',
            f'{self.date:%j}'.lstrip('0'),
            '' if self.time is None else f'{self.time:%H:%M}',
            duration,
            str(self.stations),
            self.scheduler or '',
            self.correlator or '',
            status_str,
            self.dbc or '',
            self.analyzer or '',
            str('' if self.delay is None else self.delay)
        )

    @classmethod
    def from_line(cls, line: str, year: int | None = None) -> 'Session':
        '''Get session from a master file line'''
        parts = line.split('|')
        h, _, m = parts[5].partition(':')
        t = dt.time(int(h.strip() or 0), int(m.strip() or 0))
        # version 2.0
        if len(parts) == 15:
            code = parts[3].strip().lower()
            s = parts[2].strip()
            d = dt.date(int(s[:4]), int(s[4:6]), int(s[6:8]))
            duration = None
            if parts[6].strip():
                dh, dm = parts[6].split(':')
                duration = dt.timedelta(0, 3600 * int(dh) + 60 * float(dm))
            if st := parts[10].strip() or None:
                if len(st) == 8:
                    try:
                        st = dt.date(int(st[:4]), int(st[4:6]), int(st[6:8]))
                    except ValueError:
                        pass
            delay_str = parts[13].strip()
            return cls(
                code,                                   # code
                parts[1].strip(),                       # type
                d, t,                                   # date, time
                duration,                               # duration
                Participation(parts[7]),                # stations
                parts[8].strip() or None,               # scheduler
                parts[9].strip() or None,               # correlator
                parts[12].strip() or None,              # analyzer
                st,                                     # status
                parts[11].strip() or None,              # dbc
                int(delay_str) if delay_str else None,  # delay
                None, None, None                        # name, pf, mk4
            )
        # version 1.0
        else:
            code = parts[2].strip().lower()
            d = dt.date(year or dt.datetime.now(dt.timezone.utc).year, 1, 1) + dt.timedelta(int(parts[4]) - 1)
            if (st := parts[10].strip() or None) and len(st) == 7:
                try:
                    y = int(st[:2])
                    y += 1900 if y >= 70 else 2000
                    mo = MONS.index(st[2:5].upper()) + 1
                    st = dt.date(y, mo, int(st[5:7]))
                except ValueError:
                    pass
            pf_str = parts[11].strip()
            delay_str = parts[14].strip()
            mk4_str = parts[15].strip()
            duration = None
            if duration_str := parts[6].strip():
                duration = dt.timedelta(hours=float(duration_str))
            return cls(
                code,                                   # code
                None,                                   # type
                d, t,                                   # date, time
                duration,                               # duration
                Participation(parts[7]),                # stations
                parts[8].strip() or None,               # scheduler
                parts[9].strip() or None,               # correlator
                parts[13].strip() or None,              # analyzer
                st,                                     # status
                parts[12].strip() or None,              # dbc
                int(delay_str) if delay_str else None,  # delay
                parts[1].strip() or None,               # name
                float(pf_str) if pf_str else None,      # pf
                int(mk4_str) if mk4_str else None       # mk4
            )


class Master(MutableMapping):
    '''IVS master schedule file

    - `source` defaults to `$CORRPATH/etc/*{master,control}`
    - `source` treats `str` as file path but `Iterable[str]` as text lines
    - `year`: search for master files from this year, or set the year for v1.0
    - `callback` is called with a file path when reading a file
    '''

    def __init__(
        self, *source: str | Iterable['Session | str'], year: int | Collection[int] | None = None,
        title: str | None = None, updated: dt.date | None = None, updater: str | None = None,
        format_version: str | None = None, format_date: dt.date | None = None, format_author: str | None = None,
        callback: Callable[[str], None] = NOOP
    ):
        self._sessions = {}
        self.format_date = self.format_author = None
        self.format_version = format_version or '2.0'
        self.format_date = format_date or self.format_date
        self.format_author = format_author or self.format_author
        self.title = title
        self.updated, self.updater = updated, updater
        self.read(*source, year=year, callback=callback)

    @staticmethod
    def find(
        *path: str, near: int | None = None, year: int | Collection[int] | None = None, strict: bool = False
    ) -> Iterator[str]:
        '''Find master files

        - `path` defaults to `$CORRPATH/etc/*{master,control}`
        - `near` sorts by proximity to the `near` year
        - `year` search only for master files from this year or years
        '''
        # find paths in $CORRPATH/etc or ./etc
        if not path:
            etc = os.path.join(vlbi.ROOT, 'etc')
            path = tuple(
                os.path.join(etc, f) for f in listdir(etc, strict)
                if f.lower().endswith(('master', 'control')) or RE_MASTER.match(f)
            )
        if year is not None and not isinstance(year, Collection):
            year = {year}
        # search paths for master files
        ll = {}
        y0 = dt.datetime.now(dt.timezone.utc).year if near is None else near
        for a_path in path:
            # directly-passed path
            if (y := _path_year(a_path)) is not None:
                st = os.stat(a_path)
                if stat.S_ISREG(st.st_mode):
                    if year is not None and y not in year:
                        continue
                    ll[(st.st_dev, st.st_ino)] = abs(y - y0), y > y0, y, a_path
            # directory
            for f in listdir(a_path, strict):
                if (y := _path_year(f)) is not None:
                    st = os.stat(p := os.path.join(a_path, f))
                    if stat.S_ISREG(st.st_mode):
                        if year is not None and y not in year:
                            continue
                        ll[(st.st_dev, st.st_ino)] = abs(y - y0), y > y0, y, p
            # sort by closeness to guessed year
            yield from (i[-1] for i in sorted(ll.values()))

    def read(
        self, *source: str | Iterable['Session | str'], year: int | Collection[int] | None = None,
        strict: bool = False, callback: Callable[[str], None] = NOOP
    ) -> 'Master':
        '''Merge master file(s) from a source into existing Master object

        - `source` defaults to `$CORRPATH/etc/*{master,control}`
        - `source` treats `str` as file path, but `Iterable[str]` as lines
        - `year` ignored for V2.0
        - `callback` is called with a file path when reading a file
        '''
        single_year = year if isinstance(year, int) else next(iter(year)) if year and len(year) == 1 else None
        for src in source or self.find(year=year, strict=strict):
            # Master or arbitrary mapping of {...: Session, ...}
            if isinstance(src, str):
                # file path
                try:
                    with open(src, errors='ignore') as file:
                        (callback or NOOP)(src)
                        y = single_year if isinstance(year, int) else (_path_year(src) or single_year)
                        self.read_lines(file, year=y, strict=strict)
                # directory path
                except IsADirectoryError:
                    for p in self.find(src, year=year, strict=strict):
                        try:
                            with open(p, errors='ignore') as file:
                                (callback or NOOP)(p)
                                y = single_year if isinstance(year, int) else (_path_year(p) or single_year)
                                self.read_lines(file, year=y, strict=strict)
                        # file error
                        except OSError:
                            if strict:
                                raise
                # directory error
                except OSError:
                    if strict:
                        raise
            # iterable
            else:
                self.read_lines(src, year=single_year, strict=strict)
        return self

    def read_lines(self, source: Iterable[str | Session], *, year: int | None = None, strict: bool = False) -> 'Master':
        '''Read lines from file or list of string lines'''
        for line in source:
            if isinstance(line, Session):
                self._sessions[line.code] = line
                continue
            if line.lstrip().startswith('#'):
                continue
            elif '|' in line:
                try:
                    s = Session.from_line(line, year)
                    self._sessions[s.code] = s
                except ValueError:
                    if strict:
                        raise
            elif r := RE_MAGIC.match(line):
                if r[1]:
                    self.format_version = r[1]
                self.format_author = r[5].strip() or self.format_author
                d = dt.datetime(int(r[2]), int(r[3]), int(r[4]))
                if self.format_date:
                    self.format_date = max(self.format_date, d)
                else:
                    self.format_date = d
            elif RE_TITLE.search(line):
                if (title := line.strip()) != self.title:
                    self.title = 'MERGED SCHEDULE' if self.title else title
                if r := RE_YEAR.search(line):
                    year = int(r[0])
            elif r := RE_UPDATE.match(line):
                mo = MONTHS.index(r[1].capitalize()) + 1
                d = dt.datetime(int(r[3]), mo, int(r[2]))
                updater = ' '.join(r[4].strip().split())
                if not self.updated or self.updated < d:
                    self.updated = d
                    self.updater = updater
                elif self.updater and self.updater != updater:
                    self.updater = 'various'
                else:
                    self.updater = updater
        return self

    @property
    def format_version(self) -> str:
        '''Format version, `'1.0'` or `'2.0'`, also sets `format_version`'''
        if self._format_version:
            return self._format_version
        if self._sessions:
            return max(i.format_version for i in self._sessions.values())
        return '2.0'
    @format_version.setter
    def format_version(self, value):
        if not value:
            self.format_date = self._format_version = None
            return
        if not isinstance(value, str):
            f, s = f'{float(value):0.1f}', str(float(value))
            value = f if len(f) > len(s) else s
        self.format_date = FORMAT_DATES.get(value, self.format_date)
        self.format_author = FORMAT_AUTHS.get(value, self.format_author)
        self._format_version = value

    def __getitem__(self, code: str) -> Session:
        return self._sessions[code.lower()]

    def __setitem__(self, _, session: Session):
        if not isinstance(session, Session):
            raise TypeError('session must be a Session')
        self._sessions[session.code] = session

    def __delitem__(self, code: str):
        del self._sessions[code.lower()]

    def __iter__(self) -> Iterator[str]:
        return iter(self._sessions)

    def __len__(self) -> int:
        return len(self._sessions)

    def __repr__(self) -> str:
        kwargs = []
        for kwarg in ['format_version', 'format_date', 'format_author', 'title', 'updated', 'updater']:
            if getattr(self, kwarg) is not None:
                kwargs.append(', ' + kwarg + '=' + repr(getattr(self, kwarg)))
        sessions = ','.join('\n  ' + repr(i) for i in self._sessions.values()) + ('\n]' if self._sessions else ']')
        return self.__class__.__name__ + '([' + sessions + ''.join(kwargs) + ')'

    def __str__(self) -> str:
        # magic number
        magic1 = f'## Master file format version {self.format_version}'
        magic2 = f'{self.format_date:%Y.%m.%d}' if self.format_date else ''
        magic2 += f' {self.format_author}' if self.format_author else ''
        magic2 = magic2.strip()
        space = ' ' * max(2, 62 - len(magic1) - len(magic2))
        magic = magic1 + space + magic2 + '\n'
        # title
        title = f'''{self.title or '':^80}'''.rstrip()
        title = f'\n{title}\n' if title else ''
        # last update
        update = ''
        if self.updated or self.updater:
            update = ['Last Updated', '-']
            if t := self.updated:
                update.append(f'{MONTHS[t.month - 1]} {t.day}, {t.year:04d}')
            if self.updater:
                update += ['-', self.updater]
            update = '\n' + f'''{' '.join(update):^80}'''.rstrip() + '\n'
        # format specifics
        format = self.format_version
        if not format:
            format = max(i.format_version for i in self._sessions)
        if format == '1.0':
            align, h1, h2, min_lens = zip(*[
                ('<', 'SESSION', 'NAME', 10),
                ('<', 'SESSION', 'CODE', 7),
                ('<', 'DATE', 'mondd', 5),
                ('>', 'DOY', 'ddd', 3),
                ('<', 'TIME', 'hh:mm', 5),
                ('>', 'DUR', 'hr', 3),
                ('<', 'STATIONS', '', 8),
                ('<', 'SKED', '', 4),
                ('<', 'CORR', '', 4),
                ('<', 'STATUS', 'yymondd', 7),
                ('>', 'PF', '', 3),
                ('^', 'DBC', 'CODE', 4),
                ('<', 'SUBM', '', 4),
                ('>', 'DEL', 'days', 4),
                ('>', 'MK4', 'NUM', 4),
            ])
        else:
            align, h1, h2, min_lens = zip(*[
                ('<', 'SESSION', 'TYPE', 12),
                ('<', 'DATE', 'yyyymmdd', 8),
                ('<', 'SESSION', 'CODE', 12),
                ('>', 'DOY', 'ddd', 3),
                ('>', 'TIME', 'hh:mm', 5),
                ('>', 'DUR', ' h:mm', 5),
                ('<', 'STATIONS', '', 8),
                ('<', 'SKED', '', 4),
                ('<', 'CORR', '', 4),
                ('<', 'STATUS', 'yyyymmdd', 8),
                ('^', 'DBC', 'CODE', 4),
                ('<', 'SUBM', '', 4),
                ('>', 'DEL', 'days', 4),
            ])
        # sessions
        key = lambda session: (session.date, session.time, session.type, session.code)
        data = []  # [(row_strings, month_tuple), ...]
        for i in sorted(self._sessions.values(), key=key):
            data.append((i.strings(format), (i.date.year, i.date.month)))
        # get max length for each column
        lens = [max((len(row[i]) for row, _ in data), default=0) for i in range(len(h1))]
        lens = [max(v) for v in zip(lens, min_lens)]
        sep = '-' * (sum(lens) + len(lens) + 1) + '\n'
        # build header
        head = '\n'
        for h in (h1, h2):
            h = ' '.join(f'{e:^{n}}' for e, n in zip(h, lens)).rstrip()
            head += ' ' + h + '\n'
        # build table rows
        rows = []
        last_month = None
        for row, month in data:
            # separator between months
            if month != last_month:
                last_month = month
                rows.append(sep)
            # normal row
            row = '|'.join(f'{i:{a}{n}}' for i, a, n in zip(row, align, lens))
            rows.append('|' + row + '|\n')
        # concatenate sections
        return magic + title + update + head + ''.join(rows) + sep + magic


def show_read_path(path: str):
    '''Show path for file being read'''
    start, stop = ('\033[2m', '\033[22m') if sys.stderr.isatty() else ('', '')
    sys.stderr.write(f'{start}reading {shlex.quote(path)}{stop}\n')


def main():
    '''Run script'''
    A = argparse.ArgumentParser()
    A.description = 'Read and output IVS master schedule file(s)'
    A.add_argument(
        'source', nargs='*',
        help='master file path (default '' for STDIN if STDIN is a pipe, otherwise $CORRPATH/etc/*{master,control})'
    )
    A.add_argument(
        '-1', '--v1.0', dest='version', action='store_const', const='1.0', default=None,
        help='output in format version 1.0'
    )
    A.add_argument(
        '-2', '--v2.0', dest='version', action='store_const', const='2.0', help='output in format version 2.0'
    )
    A.add_argument('-s', '--session', help='session code or glob pattern to summarize')
    A.add_argument(
        '-S', '--regex-session', dest='regex_session', metavar='SESSION',
        help='session code or regex pattern to summarize'
    )
    A.add_argument('-v', '--verbose', action='store_true', help='show which master files are read')
    a = A.parse_args()
    c = show_read_path if a.verbose else NOOP
    use_stdin = not a.source and not sys.stdin.isatty()
    verbatim: str | None = None
    patterns: list[re.Pattern[str]] = []
    if a.session is not None and a.regex_session is not None:
        patterns.append(re.compile(fnmatch.translate(a.session), re.I))
        patterns.append(re.compile(a.regex_session, re.I))
    elif a.session is not None:
        if glob.has_magic(a.session):
            patterns.append(re.compile(fnmatch.translate(a.session), re.I))
        else:
            verbatim = a.session
    elif a.regex_session is not None:
        if re.escape(a.regex_session) != a.regex_session:
            patterns.append(re.compile(a.regex_session, re.I))
        else:
            verbatim = a.regex_session
    if verbatim is not None and not use_stdin:
        try:
            sessions = [get_session(verbatim, *a.source, callback=c)]
        except KeyError:
            sessions = []
        v = a.version
        if not v and a.source and len(a.source) == 1 and sessions:
            v = sessions[0].format_version
        m = Master(sessions, format_version=v or '2.0', callback=c)
    else:
        if not use_stdin:
            m = Master(*a.source, callback=c)
            if not a.version and m.format_version != '2.0' and (not a.source or len(a.source) != 1):
                m.format_version = '2.0'
        else:
            m = Master(sys.stdin, callback=c)
        if verbatim is not None:
            s = m.get(verbatim)
            m = Master([s] if s is not None else [], format_version=a.version or m.format_version, callback=c)
        elif patterns:
            m = Master(
                [s for s in m.values() if all(p.search(s.code) for p in patterns)],
                format_version=a.version or m.format_version, callback=c
            )
    if a.version:
        m.format_version = a.version
    elif len({s.date.year for s in m.values()}) > 1:
        m.format_version = '2.0'
    sys.stdout.write(str(m))


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.stderr.write('\n')
    except BrokenPipeError:
        sys.stderr.flush()
        sys.stderr.close()
