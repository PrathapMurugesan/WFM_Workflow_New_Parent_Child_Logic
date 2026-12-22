"""
report_storage.py - a WFM survey upload, seen as d1..d4 with clean file names (read only).

    ReportStorage.open("s3://nhai-dhms-uat/wfm_reports/staging/wfm/reports/<survey id>/")   the WFM upload (S3)
    ReportStorage.open("<local folder>")                                                    a local copy (tests)

    Upload layout:  <survey id>/D1/1793260589326-LRMS_DataTemplate.xlsx
                    <survey id>/D3/GIS Mapping -As Per CA/GIS Shape Files/Cracking/1793260591234-Cracking.shp
    seen as:        d1/LRMS_DataTemplate.xlsx
                    d3/GIS Mapping -As Per CA/GIS Shape Files/Cracking/Cracking.shp
    - deliverable folders 'D1'..'D4' or 'Deliverable 1 - RAMS Data' .. (directly or one level down) -> d1..d4
    - the upload timestamp in front of a file name ('1793260589326-') is removed; it is kept in uploaded_name()
    - the same file uploaded twice (two timestamps): the NEWEST is used, the older one is listed in .superseded
    - a .zip is read as the folder it stands for (folder name = zip name without the timestamp):
          D4/1794207928512-Crack_Images_DHMS.zip  [Crack Images_DHMS/L1/a.jpg]  ->  d4/Crack_Images_DHMS/L1/a.jpg
      (a single top folder inside the zip with the same name is not repeated; __MACOSX / ._ entries are skipped;
       on S3 the zip is downloaded once to a temporary folder). The zips are listed in .zips.
    - damaged zip entries (seen in WFM uploads) are recovered from their local headers, checked by CRC.

Only the current files (keep=): ReportStorage.open(location, keep=[file_storage_path, ...]) reads only the uploaded
files whose S3 key is in the list (wfm_report_version: is_latest, not archived, no discrepancy uploads), plus the
side files of a listed file (same folder and name, another extension: Cracking.shx / .dbf / .prj of Cracking.shp).
Everything else in the folder is left out (.excluded); a listed key not in the folder is in .missing.

Ported from the WLM-module bronze (nsv/storage.py), where it read every WFM upload.
Methods: list_files(folder), read_bytes(path), size(path), full_path(path), uploaded_name(path), describe()
"""
import atexit
import mmap
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

DELIVERABLE_FOLDER = re.compile(r"^(?:deliverable\s*[-_.]?\s*|d)(\d)(?![0-9])", re.IGNORECASE)   # D1, Deliverable 1 - ..
UPLOAD_PREFIX = re.compile(r"^(\d{10,13})[-_ ](?=.)")       # '1793260589326-LRMS_DataTemplate.xlsx' (epoch s / ms)


def _norm(text):
    """'Crack Images_DHMS' == 'Crack_Images_DHMS' == 'crackimagesdhms'"""
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


def split_upload_name(name):
    """'1793260589326-LRMS_DataTemplate.xlsx' -> ('LRMS_DataTemplate.xlsx', 1793260589326); no prefix -> (name, None)"""
    m = UPLOAD_PREFIX.match(name)
    return (name[m.end():], int(m.group(1))) if m else (name, None)


def upload_time(stamp):
    """1793260589326 -> '2026-10-29T10:16:29+00:00' (ms or s since 1970)."""
    if stamp is None:
        return None
    seconds = stamp / 1000 if stamp > 10 ** 11 else stamp
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(timespec="seconds")


def _key_rel(key, survey_id=None):
    """A file_storage_path (S3 key, or s3:// URL) -> the path below the survey folder ('D1/1793...-x.xlsx'), or the
    whole key when the survey id is not in it."""
    k = str(key or "").strip().replace("\\", "/")
    if k.startswith("s3://"):
        k = k[5:].partition("/")[2]
    k = k.lstrip("/")
    if survey_id and f"{survey_id}/" in k:
        k = k.split(f"{survey_id}/", 1)[1]
    return k


def select_current(raw_paths, keys, survey_id=None):
    """(kept raw paths, excluded raw paths, listed keys not found) - raw paths relative to the upload folder.
    A key matches the raw path below the survey folder, else (key without the survey id) by file name; the side
    files of a matched file (same folder + stem, another extension) are kept too."""
    raw_paths = list(raw_paths)
    by_name = {}
    for p in raw_paths:
        by_name.setdefault(PurePosixPath(p).name, []).append(p)
    raw_set, kept, missing = set(raw_paths), set(), []
    for key in keys:
        rel = _key_rel(key, survey_id)
        if rel in raw_set:
            kept.add(rel)
        elif len(by_name.get(PurePosixPath(rel).name, [])) == 1:
            kept.add(by_name[PurePosixPath(rel).name][0])
        else:
            missing.append(str(key))

    def stem(p):                                          # folder + file name without timestamp and extension
        pp = PurePosixPath(p)
        return (pp.parent.as_posix(), PurePosixPath(split_upload_name(pp.name)[0]).stem.lower())
    listed_ext = {}
    for p in kept:
        listed_ext.setdefault(stem(p), set()).add(PurePosixPath(p).suffix.lower())
    for p in raw_paths:
        s, ext = stem(p), PurePosixPath(p).suffix.lower()
        if p not in kept and s in listed_ext and ext not in listed_ext[s] and ext != ".zip":
            kept.add(p)
    return sorted(kept), sorted(set(raw_paths) - kept), missing


# =============================================================================
# Input: the uploaded report
# =============================================================================
class ReportStorage:
    """
    Built from the raw listing [(relative raw path, size)] under the report root. Subclasses read the bytes.
      .folders     {'d1': 'D1', ...}           raw deliverable folder per deliverable
      .duplicates  [('d2', 'Deliverable 2 x')] a second folder for the same deliverable (not read)
      .other       raw names directly under the root that are not deliverable folders
      .superseded  [(clean path, older raw path)] older uploads of the same file
    """

    @staticmethod
    def open(location, keep=None, survey_id=None):
        """keep: the S3 keys of the current files (None = every file of the folder)."""
        if str(location).startswith("s3://"):
            return S3ReportStorage(str(location), keep, survey_id)
        return LocalReportStorage(location, keep, survey_id)

    def _build(self, listing, keep=None, survey_id=None):
        self.excluded, self.missing = [], []
        if keep is not None:
            kept, self.excluded, self.missing = select_current([p for p, _ in listing], keep, survey_id)
            kept = set(kept)
            listing = [(p, s) for p, s in listing if p in kept]
        self.folders, self.duplicates, self.other, self.superseded = {}, [], set(), []
        self._files, self._stamps, self._sizes = {}, {}, {}
        tops = sorted({p.split("/")[0] for p, _ in listing if "/" in p})
        roots = {}                                        # raw folder prefix -> 'dN'
        for top in tops:
            m = DELIVERABLE_FOLDER.match(top)
            subs = [] if m else sorted({p.split("/")[1] for p, _ in listing if p.startswith(top + "/") and p.count("/") >= 2})
            for raw, name in ([(top, top)] if m else [(f"{top}/{s}", s) for s in subs if DELIVERABLE_FOLDER.match(s)]):
                key = f"d{DELIVERABLE_FOLDER.match(name).group(1)}"
                if key in self.folders:
                    self.duplicates.append((key, raw))
                else:
                    self.folders[key], roots[raw] = raw, key
        for path, size in listing:
            root = next((r for r in roots if path.startswith(r + "/")), None)
            if root is None:                              # outside the deliverable folders
                if any(path.startswith(raw + "/") for _, raw in self.duplicates):
                    continue
                top = path.split("/")[0]
                wrapper = any(r.startswith(top + "/") for r in roots)     # road-name folder around D1..D4
                self.other.add(path if wrapper else top)
                continue
            rest = PurePosixPath(path[len(root) + 1:])
            clean_name, stamp = split_upload_name(rest.name)
            clean = f"{roots[root]}/{(rest.parent / clean_name).as_posix()}".replace("/./", "/")
            if clean in self._files:                      # uploaded again: keep the newest
                old_stamp = self._stamps[clean] or -1
                if (stamp or -1) > old_stamp:
                    self.superseded.append((clean, self._files[clean]))
                else:
                    self.superseded.append((clean, path))
                    continue
            self._files[clean], self._stamps[clean], self._sizes[clean] = path, stamp, size
        self.other = sorted(self.other)
        self._expand_zips()

    # ---- zip archives: read as folders ----
    def _expand_zips(self):
        self.zips, self._open_zips = [], {}
        for clean in [p for p in self._files if p.lower().endswith(".zip")]:
            raw, stamp = self._files.pop(clean), self._stamps.pop(clean)
            self._sizes.pop(clean)
            base = clean[:-4]                                     # d4/Crack_Images_DHMS
            try:
                zf = zipfile.ZipFile(self._zip_file(raw))
            except Exception as e:
                self.zips.append({"zip": clean, "uploaded": raw, "error": f"{type(e).__name__}: {e}"})
                self._files[clean], self._stamps[clean], self._sizes[clean] = raw, stamp, 0   # listed, not readable
                continue
            members = [i for i in zf.infolist() if not i.is_dir()]
            names = [i.filename.replace("\\", "/") for i in members]
            keep = [(i, n) for i, n in zip(members, names)
                    if not n.startswith("__MACOSX/") and not PurePosixPath(n).name.startswith("._")]
            tops = {n.split("/")[0] for _, n in keep}
            strip = (len(tops) == 1 and all("/" in n for _, n in keep)
                     and _norm(next(iter(tops))) == _norm(PurePosixPath(base).name))
            for info, name in keep:
                rel = name.split("/", 1)[1] if strip else name
                rel = PurePosixPath(rel)
                path = f"{base}/{(rel.parent / split_upload_name(rel.name)[0]).as_posix()}".replace("/./", "/")
                self._files[path] = (raw, info)
                self._stamps[path], self._sizes[path] = stamp, info.file_size
            self._open_zips[raw] = zf
            self.zips.append({"zip": clean, "uploaded": raw, "files": len(keep), "folder": base,
                              "top_folder_dropped": strip})

    def _zip_file(self, raw):
        return self._raw_local(raw)

    def _read(self, path):
        entry = self._files[path]
        if isinstance(entry, tuple):                              # inside a zip
            raw, info = entry
            try:
                return self._open_zips[raw].read(info)
            except zipfile.BadZipFile as e:
                # Some zip tools write archives whose entries overlap; newer Pythons refuse them as a possible
                # 'zip bomb'. The size is checked when the zip is opened, so read the entry without that check.
                if "Overlapped" in str(e) and hasattr(info, "_end_offset"):
                    info._end_offset = None
                    try:
                        return self._open_zips[raw].read(info)
                    except Exception as e2:
                        return self._recover(raw, info, e2)
                return self._recover(raw, info, e)
            except Exception as e:                                # zlib.error, CRC error ...
                return self._recover(raw, info, e)
        return self._read_raw(entry)

    # ---- damaged zip index: recover an entry from its own local header (checked by CRC) ----
    def _recover(self, raw, info, error):
        """
        The zip's index (central directory) can point to the wrong place - seen in WFM uploads: 'overlapped
        entries', then 'invalid stored block lengths' / 'Bad CRC-32'. Each entry also has its own local header
        right in front of its data, so:
          1. scan the zip for the local headers of this entry's name, decompress, accept only if the CRC matches
          2. the system's 7z / unzip (more tolerant), extracted once to a temp folder
        Nothing matches the CRC -> the original error (the entry is listed as unreadable).
        """
        data = self._from_local_headers(raw, info)
        if data is not None:
            self.zip_recovered = getattr(self, "zip_recovered", 0) + 1
            return data
        data = self._from_system_unzip(raw, info)
        if data is not None:
            self.zip_recovered = getattr(self, "zip_recovered", 0) + 1
            return data
        self.zip_unreadable = getattr(self, "zip_unreadable", 0) + 1
        raise error

    def _local_index(self, raw):
        """{entry name: [(data offset, method, compressed size from the local header, flags)]} of a zip file."""
        cache = self.__dict__.setdefault("_local_cache", {})
        if raw in cache:
            return cache[raw]
        index = {}
        with open(self._zip_file(raw), "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
            pos = m.find(b"PK\x03\x04")
            while pos != -1 and pos + 30 <= len(m):
                (_, _, flags, method, _, _, _, csize, _, nlen, xlen) = struct.unpack("<4sHHHHHIIIHH", m[pos:pos + 30])
                name = bytes(m[pos + 30:pos + 30 + nlen])
                for enc in ("utf-8", "cp437"):
                    try:
                        text = name.decode(enc)
                        break
                    except UnicodeDecodeError:
                        continue
                index.setdefault(text, []).append((pos + 30 + nlen + xlen, method, csize, flags))
                pos = m.find(b"PK\x03\x04", pos + 4)
        cache[raw] = index
        return index

    def _from_local_headers(self, raw, info):
        try:
            candidates = self._local_index(raw).get(info.filename, [])
            with open(self._zip_file(raw), "rb") as f:
                for offset, method, csize, flags in candidates:
                    for size in {info.compress_size, csize} - {0, 0xFFFFFFFF}:
                        f.seek(offset)
                        blob = f.read(size)
                        try:
                            data = zlib.decompressobj(-15).decompress(blob) if method == 8 else blob if method == 0 else None
                        except zlib.error:
                            continue
                        if data is not None and len(data) == info.file_size and zlib.crc32(data) == info.CRC:
                            return data
        except Exception:
            return None
        return None

    def _from_system_unzip(self, raw, info):
        folders = self.__dict__.setdefault("_unzipped", {})
        if raw not in folders:
            folders[raw] = None
            tool = shutil.which("7z") or shutil.which("7za") or shutil.which("unzip")
            if tool:
                target = tempfile.mkdtemp(prefix="wfm_unzip_")
                atexit.register(shutil.rmtree, target, True)
                cmd = ([tool, "x", "-y", f"-o{target}", str(self._zip_file(raw))] if "7z" in Path(tool).name
                       else [tool, "-o", "-qq", str(self._zip_file(raw)), "-d", target])
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800)
                folders[raw] = target
        if not folders[raw]:
            return None
        path = Path(folders[raw]) / info.filename
        if path.is_file():
            data = path.read_bytes()
            if zlib.crc32(data) == info.CRC:
                return data
        return None

    # ---- common API ----
    def list_files(self, folder=""):
        folder = folder.strip("/")
        return sorted(p for p in self._files if not folder or p == folder or p.startswith(folder + "/"))

    def size(self, path):
        return self._sizes[path]

    def read_bytes(self, path):
        return self._read(path)

    def uploaded_name(self, path):
        """The file name as uploaded (with the timestamp prefix); inside a zip: '<zip as uploaded>!<entry>'."""
        entry = self._files[path]
        if isinstance(entry, tuple):
            return f"{PurePosixPath(entry[0]).name}!{entry[1].filename}"
        return PurePosixPath(entry).name

    def uploaded_at(self, path):
        return upload_time(self._stamps.get(path))


class LocalReportStorage(ReportStorage):
    def __init__(self, folder, keep=None, survey_id=None):
        root = Path(folder).resolve()
        if sys.platform == "win32" and not str(root).startswith("\\\\?\\"):
            root = Path("\\\\?\\" + str(root))            # vendor paths can exceed 260 characters
        self.root = root
        self._build([(p.relative_to(root).as_posix(), p.stat().st_size) for p in root.rglob("*") if p.is_file()],
                    keep, survey_id)

    def describe(self):
        return f"local:{str(self.root).removeprefix(chr(92) * 2 + '?' + chr(92))}"

    def _raw_local(self, raw):
        return self.root / raw

    def _read_raw(self, raw):
        return (self.root / raw).read_bytes()

    def full_path(self, path):
        entry = self._files[path]
        if isinstance(entry, tuple):
            return f"{str(self.root / entry[0]).removeprefix(chr(92) * 2 + '?' + chr(92))}!{entry[1].filename}"
        return str(self.root / entry).removeprefix("\\\\?\\")


class S3ReportStorage(ReportStorage):
    """s3://bucket/prefix/<report id>/ - listed once; files are read on demand. Credentials: the usual AWS
    chain (environment, ~/.aws, the instance's IAM role) - never in this code."""

    def __init__(self, url, keep=None, survey_id=None):
        import boto3                                      # only needed for S3
        self.bucket, _, prefix = url[len("s3://"):].partition("/")
        self.prefix = prefix if prefix.endswith("/") else prefix + "/"
        self.s3 = boto3.client("s3")
        listing = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=self.prefix):
            for obj in page.get("Contents", []):
                if not obj["Key"].endswith("/"):
                    listing.append((obj["Key"][len(self.prefix):], obj["Size"]))
        if not listing:
            raise FileNotFoundError(f"nothing under s3://{self.bucket}/{self.prefix} (check the report id / access)")
        self._build(listing, keep, survey_id)

    def describe(self):
        return f"s3://{self.bucket}/{self.prefix}"

    def _raw_local(self, raw):
        """A zip is read many times: downloaded once to a temporary folder (removed when the run ends)."""
        if not hasattr(self, "_tmp"):
            self._tmp = tempfile.mkdtemp(prefix="wfm_zip_")
            atexit.register(shutil.rmtree, self._tmp, True)
        target = Path(self._tmp) / raw.replace("/", "__")
        if not target.exists():
            self.s3.download_file(self.bucket, self.prefix + raw, str(target))
        return target

    def _read_raw(self, raw):
        return self.s3.get_object(Bucket=self.bucket, Key=self.prefix + raw)["Body"].read()

    def full_path(self, path):
        entry = self._files[path]
        if isinstance(entry, tuple):
            return f"s3://{self.bucket}/{self.prefix}{entry[0]}!{entry[1].filename}"
        return f"s3://{self.bucket}/{self.prefix}{entry}"


def optional_wfm_file(key, survey_id=None):
    """Recognize known optional report references; unknown paths remain mandatory-safe."""
    rel = _key_rel(key, survey_id)
    parts = PurePosixPath(rel).parts
    group = next((DELIVERABLE_FOLDER.match(p).group(1) for p in parts if DELIVERABLE_FOLDER.match(p)), None)
    norm = _norm(split_upload_name(PurePosixPath(rel).name)[0])
    if group in ("1", "3"):
        return True                     # D1 optional; D3 not part of the pipeline (never copied)
    if group == "4":
        return any(x in norm for x in ("crripci", "crack", "pothole", "nhai one".replace(" ", ""), "inspectionsathi"))
    return False
