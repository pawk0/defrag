"""Reads from a Windows volume which clusters are in use, through the defragmentation API.

An LCN is the number of a cluster within the volume, not within the physical disk, and a
gap is (first cluster, cluster count). Opening a volume needs an elevated (Administrator)
prompt. On a volume that is in use, the result may already be slightly out of date.
"""

import ctypes
import re
import struct
from contextlib import contextmanager
from ctypes import wintypes

GENERIC_READ = 0x80000000
FILE_SHARE_ALL = 0x1 | 0x2 | 0x4  # read, write, delete
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

FSCTL_GET_NTFS_VOLUME_DATA = 0x00090064
FSCTL_GET_VOLUME_BITMAP = 0x0009006F
ERROR_MORE_DATA = 234

# NTFS_VOLUME_DATA_BUFFER: LARGE_INTEGER VolumeSerialNumber, NumberSectors, TotalClusters,
# FreeClusters, TotalReserved, DWORD BytesPerSector, BytesPerCluster,
# BytesPerFileRecordSegment, ClustersPerFileRecordSegment, LARGE_INTEGER MftValidDataLength,
# followed by 32 bytes about where the MFT is
NTFS_VOLUME_DATA = struct.Struct("<32xq8xI4xq32x")

# VOLUME_BITMAP_BUFFER header: LARGE_INTEGER StartingLcn, BitmapSize
BITMAP_HEADER = struct.Struct("<qq")
BITMAP_CHUNK_BYTES = 1024 * 1024


def load_kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    k32.DeviceIoControl.restype = wintypes.BOOL
    k32.GetDiskFreeSpaceW.argtypes = (
        [wintypes.LPCWSTR] + [ctypes.POINTER(wintypes.DWORD)] * 4
    )
    k32.GetDiskFreeSpaceW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def get_cluster_size(k32, drive):
    """Return the cluster size in bytes of a drive such as "C:"."""
    sectors, sector_size, free, total = (wintypes.DWORD() for _ in range(4))
    if not k32.GetDiskFreeSpaceW(
        drive + "\\", ctypes.byref(sectors), ctypes.byref(sector_size),
        ctypes.byref(free), ctypes.byref(total),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return sectors.value * sector_size.value


@contextmanager
def open_handle(k32, path, access, flags=0):
    handle = k32.CreateFileW(
        path, access, FILE_SHARE_ALL, None, OPEN_EXISTING, flags, None,
    )
    if handle == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        k32.CloseHandle(handle)


def open_volume(k32, drive):
    return open_handle(k32, "\\\\.\\" + drive, GENERIC_READ)


def device_control(k32, handle, code, data, out=None):
    """Call DeviceIoControl; return (error code or 0, bytes returned)."""
    returned = wintypes.DWORD()
    ok = k32.DeviceIoControl(
        handle, code, ctypes.byref(data), ctypes.sizeof(data),
        out, len(out) if out is not None else 0, ctypes.byref(returned), None,
    )
    return (0 if ok else ctypes.get_last_error()), returned.value


def get_ntfs_data(k32, volume):
    """Return (reserved clusters, bytes per record in the MFT, how many records it has).

    NTFS keeps the reserved clusters for itself. They are free in the bitmap.
    """
    out = ctypes.create_string_buffer(NTFS_VOLUME_DATA.size)
    error, _ = device_control(
        k32, volume, FSCTL_GET_NTFS_VOLUME_DATA, (ctypes.c_char * 0)(), out,
    )
    if error:
        raise ctypes.WinError(error)
    reserved, record_size, mft_bytes = NTFS_VOLUME_DATA.unpack(out.raw)
    return reserved, record_size, mft_bytes // record_size


def read_clusters(drive, extents, cluster_size):
    """Return what is in the clusters of [(vcn, lcn, count), ...] on a drive such as "C:"."""
    # This is not the path of a file.
    with open("\\\\.\\" + drive, "rb", buffering=0) as volume:  # noqa: PTH123
        parts = []
        for _, lcn, count in extents:
            volume.seek(lcn * cluster_size)
            parts.append(volume.read(count * cluster_size))
    return b"".join(parts)


def read_bitmap(k32, volume):
    """Yield (first_lcn, cluster_count, bitmap) pieces covering the volume.

    Bits are least significant first; a set bit means the cluster is in use.
    """
    out = ctypes.create_string_buffer(BITMAP_HEADER.size + BITMAP_CHUNK_BYTES)
    lcn = 0
    while True:
        error, returned = device_control(
            k32, volume, FSCTL_GET_VOLUME_BITMAP, ctypes.c_longlong(lcn), out,
        )
        if error not in (0, ERROR_MORE_DATA):
            raise ctypes.WinError(error)

        # BitmapSize counts clusters from first_lcn to the end of the volume,
        # even if the buffer was too small to describe them all.
        first_lcn, remaining = BITMAP_HEADER.unpack_from(out)
        bitmap = out.raw[BITMAP_HEADER.size:returned]
        # The file system may round the requested start down, so drop whatever
        # was already covered by the previous piece.
        bitmap = bitmap[(lcn - first_lcn) // 8:]
        count = min(len(bitmap) * 8, first_lcn + remaining - lcn)
        if count > 0:
            yield lcn, count, bitmap
            lcn += count
        if not error:
            return
        if count <= 0:
            raise OSError("the volume bitmap could not be read completely")


def free_runs_in_byte(value):
    """Return [(bit_offset, length), ...] for the runs of zero bits in a byte."""
    bits = "".join("1" if value >> i & 1 else "0" for i in range(8))
    return [(m.start(), len(m.group())) for m in re.finditer("0+", bits)]


FREE_RUNS = [free_runs_in_byte(value) for value in range(256)]
# Handles fully free stretches in one step and skips fully used ones, which is
# what makes this fast enough for volumes with hundreds of millions of clusters.
NOT_FULL = re.compile(rb"\x00+|[^\x00\xff]")


def find_gaps(pieces):
    """Yield (first_lcn, cluster_count) for each gap, in on-disk order."""
    gap_start = gap_end = 0
    for first_lcn, count, bitmap in pieces:
        limit = first_lcn + count
        for match in NOT_FULL.finditer(bitmap):
            base = first_lcn + match.start() * 8
            value = bitmap[match.start()]
            if value == 0:
                runs = [(0, (match.end() - match.start()) * 8)]
            else:
                runs = FREE_RUNS[value]
            for offset, length in runs:
                start = base + offset
                # Padding bits after the last cluster are not free space.
                end = min(start + length, limit)
                if start >= end:
                    continue
                if start != gap_end:
                    if gap_end > gap_start:
                        yield gap_start, gap_end - gap_start
                    gap_start = start
                gap_end = end
    if gap_end > gap_start:
        yield gap_start, gap_end - gap_start


def scan_volume(k32, volume):
    """Return ([(first_lcn, cluster_count), ...], clusters on the volume)."""
    total = 0

    def pieces():
        nonlocal total
        for piece in read_bitmap(k32, volume):
            total = piece[0] + piece[1]
            yield piece

    gaps = list(find_gaps(pieces()))
    return gaps, total
