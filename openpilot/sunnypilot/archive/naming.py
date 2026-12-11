"""Readable UTC destinations; local route/file names remain unchanged."""
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from io import BufferedReader
from pathlib import Path
from struct import unpack
from typing import BinaryIO

import capnp
import zstandard as zstd

from openpilot.cereal import log

LABELS = {
  'fcamera.hevc': 'road-main.hevc',
  'ecamera.hevc': 'road-wide.hevc',
  'dcamera.hevc': 'cabin.hevc',
  'qcamera.ts': 'road-preview.ts',
  'rlog.zst': 'full-log.zst',
  'qlog.zst': 'quick-log.zst',
  'qlog': 'quick-log',
}
SECOND = 1_000_000_000
MIN_TIME = 946684800 * SECOND  # 2000-01-01
MAX_TIME = 4102444800 * SECOND  # 2100-01-01
# GPS publication can lag the fix, and clocks have minor sampling jitter.
CLOCK_TOLERANCE = 2 * SECOND


@dataclass(frozen=True)
class TimeAnchor:
  mono: int
  wall: int

  def at(self, mono: int) -> int:
    return self.wall + mono - self.mono


@dataclass(frozen=True)
class SegmentTimes:
  start: TimeAnchor
  segment_mono: int
  gps: TimeAnchor | None
  clock: TimeAnchor | None


def timestamp(nanoseconds: int) -> str:
  return datetime.fromtimestamp(nanoseconds // SECOND, UTC).strftime('%Y-%m-%d_%H-%M-%S_UTC')


def frames(stream: BinaryIO) -> Iterator[bytes]:
  # Cap'n Proto stream framing: segment count, padded word sizes, then segment data.
  while count_bytes := stream.read(4):
    if len(count_bytes) != 4:
      return
    count = unpack('<I', count_bytes)[0] + 1
    if count > 512:
      return
    table_size = (count | 1) * 4
    sizes = stream.read(table_size)
    if len(sizes) != table_size:
      return
    size = sum(unpack(f'<{count}I', sizes[:count * 4])) * 8
    if size > 64 * 1024 * 1024:
      return
    data = stream.read(size)
    if len(data) != size:
      return
    yield count_bytes + sizes + data


def read_times(stream: BinaryIO) -> SegmentTimes | None:
  messages = frames(stream)
  with log.Event.from_bytes(next(messages)) as init, log.Event.from_bytes(next(messages)) as sentinel:
    if init.which() != 'initData' or sentinel.which() != 'sentinel':
      return None
    start = TimeAnchor(int(init.logMonoTime), int(init.initData.wallTimeNanos))
    segment_mono = int(sentinel.logMonoTime)
    if segment_mono < start.mono:
      return None

  clock = None
  try:
    for frame in messages:
      with log.Event.from_bytes(frame) as event:
        mono = int(event.logMonoTime)
        if not event.valid or mono < segment_mono:
          continue
        kind = event.which()
        if kind in ('gpsLocation', 'gpsLocationExternal'):
          gps = getattr(event, kind)
          wall = int(gps.unixTimestampMillis) * 1_000_000
          if gps.hasFix and MIN_TIME <= wall < MAX_TIME:
            return SegmentTimes(start, segment_mono, TimeAnchor(mono, wall), clock)
        elif kind == 'clocks':
          wall = int(event.clocks.wallTimeNanos)
          if MIN_TIME <= wall < MAX_TIME and (clock is None or mono > clock.mono):
            clock = TimeAnchor(mono, wall)
  except (capnp.KjException, zstd.ZstdError):
    # A truncated tail can still contain a usable header and clock sample.
    pass
  return SegmentTimes(start, segment_mono, None, clock)


@lru_cache(maxsize=4096)
def log_times(path: Path, size: int, modified: int) -> SegmentTimes | None:
  try:
    with path.open('rb') as source:
      if path.suffix == '.zst':
        with BufferedReader(zstd.ZstdDecompressor().stream_reader(source)) as stream:
          return read_times(stream)
      return read_times(source)
  except (OSError, ValueError, StopIteration, capnp.KjException, zstd.ZstdError):
    return None


def segment_times(directory: Path) -> SegmentTimes | None:
  for name in ('qlog.zst', 'rlog.zst', 'qlog'):
    path = directory / name
    try:
      if path.is_symlink() or not path.is_file():
        continue
      stat = path.stat()
    except FileNotFoundError:
      continue
    if result := log_times(path, stat.st_size, stat.st_mtime_ns):
      return result
  return None


def route_anchor(segments: Iterable[SegmentTimes | None]) -> TimeAnchor | None:
  clock = None
  for segment in segments:
    if segment is None:
      continue
    if segment.gps is not None:
      return segment.gps
    if segment.clock is not None and (clock is None or segment.clock.mono > clock.mono):
      clock = segment.clock
  return clock


def destination(path: Path, device: str, modified: int, times: SegmentTimes | None, anchor: TimeAnchor | None = None) -> str:
  route, number = path.parent.name.rsplit('--', 1)
  if times is not None:
    start_ns = times.start.wall
    if anchor is not None:
      corrected_ns = anchor.at(times.start.mono)
      if MIN_TIME <= corrected_ns < MAX_TIME and (
          not MIN_TIME <= start_ns < MAX_TIME or abs(corrected_ns - start_ns) > CLOCK_TOLERANCE):
        start_ns = corrected_ns

    if MIN_TIME <= start_ns < MAX_TIME:
      folder = f'{timestamp(start_ns)}--drive-{route}'
      prefix = timestamp(start_ns + times.segment_mono - times.start.mono)
      segment_folder = f'{prefix}--segment-{int(number):04d}'
      return f'/{device}/{folder}/{segment_folder}/{prefix}--{LABELS[path.name]}'

  # A filesystem timestamp describes when a file was saved, not a proven recording start.
  folder = f'undated-drive--{route}'
  segment_folder = f'segment-{int(number):04d}--time-unavailable'
  prefix = f'{timestamp(modified)}--saved-at'
  return f'/{device}/{folder}/{segment_folder}/{prefix}--{LABELS[path.name]}'
