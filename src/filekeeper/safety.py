"""Deciding whether an email attachment is safe to put on disk.

Nothing here opens, runs or renders a file. Everything is decided from the
file's name, its first bytes and a look inside containers (zip, tar, Office
files, PDFs). Three outcomes:

* ``safe``        saved normally
* ``suspicious``  could be legitimate but is a common attack shape (macros,
                  password-protected archives, HTML attachments, forged sender…);
                  held in a quarantine folder by default
* ``dangerous``   a program in disguise or a file type that runs code; never
                  written to disk by default

This is a filter, not an antivirus: it catches the usual delivery tricks and
refuses what it cannot inspect. Optionally it also asks ClamAV (if installed)
to look for known malware signatures.
"""

from __future__ import annotations

import bz2
import fnmatch
import gzip
import io
import logging
import lzma
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import PurePosixPath

log = logging.getLogger(__name__)

SAFE, SUSPICIOUS, DANGEROUS = "safe", "suspicious", "dangerous"

MAX_DEPTH = 3                      # archives inside archives inside archives…
MAX_MEMBERS = 20000                # files inside one archive that will be checked
MEMBER_SCAN_LIMIT = 25 * 1024 * 1024
SCAN_BUDGET = 256 * 1024 * 1024    # total bytes unpacked while checking one attachment
HEAD = 4096

# --------------------------------------------------------------------------- type tables

# Opening, double-clicking or installing these can run code.
DANGEROUS_EXTENSIONS = {
    # Windows programs, installers, libraries
    ".exe", ".scr", ".com", ".pif", ".bat", ".cmd", ".msi", ".msp", ".mst", ".dll", ".sys", ".cpl", ".drv",
    ".ocx", ".inf", ".ins", ".isp", ".lib", ".gadget", ".appx", ".appxbundle", ".msix", ".msixbundle",
    ".xll", ".wll", ".sct", ".chm", ".hlp",
    # scripts that run through the system's built-in interpreters
    ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".wsc", ".ws", ".vb", ".ps1", ".psm1", ".psd1", ".ps1xml",
    ".psc1", ".ps2", ".hta", ".reg", ".scf", ".jnlp", ".msc", ".sh", ".bash", ".zsh", ".csh", ".ksh",
    ".command", ".tool", ".run", ".elf", ".out", ".so", ".dylib", ".bundle", ".kext",
    # shortcuts / settings files that launch things
    ".lnk", ".url", ".webloc", ".desktop", ".iqy", ".slk", ".settingcontent-ms", ".library-ms", ".search-ms",
    ".searchconnector-ms", ".diagcab", ".theme", ".themepack",
    # macOS programs, scripts and installers
    ".app", ".pkg", ".mpkg", ".dmg", ".scpt", ".scptd", ".applescript", ".workflow", ".action", ".terminal",
    ".osax", ".appex", ".prefpane", ".saver", ".service", ".plugin", ".xpc", ".qlgenerator",
    # disk images that bypass download protections
    ".iso", ".img", ".vhd", ".vhdx", ".udf", ".wim",
    # Java / mobile / browser
    ".jar", ".jar2", ".class", ".apk", ".ipa", ".crx", ".xpi", ".deb", ".rpm", ".vsix",
}

# Plausible in mail but a common attack shape, so held for a human look.
SUSPICIOUS_EXTENSIONS = {
    ".docm": ("macro-file", "a Word file that can run macros"),
    ".dotm": ("macro-file", "a Word template that can run macros"),
    ".xlsm": ("macro-file", "an Excel file that can run macros"),
    ".xltm": ("macro-file", "an Excel template that can run macros"),
    ".xlam": ("macro-file", "an Excel add-in that can run macros"),
    ".xlsb": ("macro-file", "an Excel binary workbook (can hide macros)"),
    ".pptm": ("macro-file", "a PowerPoint file that can run macros"),
    ".potm": ("macro-file", "a PowerPoint template that can run macros"),
    ".ppam": ("macro-file", "a PowerPoint add-in that can run macros"),
    ".ppsm": ("macro-file", "a PowerPoint show that can run macros"),
    ".sldm": ("macro-file", "a PowerPoint slide that can run macros"),
    ".html": ("html", "an HTML page (a common phishing format)"),
    ".htm": ("html", "an HTML page (a common phishing format)"),
    ".xhtml": ("html", "an HTML page (a common phishing format)"),
    ".shtml": ("html", "an HTML page (a common phishing format)"),
    ".mht": ("html", "a web page archive (a common phishing format)"),
    ".mhtml": ("html", "a web page archive (a common phishing format)"),
    ".py": ("script", "a Python script"),
    ".pl": ("script", "a Perl script"),
    ".rb": ("script", "a Ruby script"),
    ".php": ("script", "a PHP script"),
    ".one": ("onenote", "a OneNote file (often used to hide embedded scripts)"),
    ".onepkg": ("onenote", "a OneNote package"),
}

# Archives that can't be opened without extra tools, so their contents are unknown.
OPAQUE_ARCHIVE_EXTENSIONS = {".rar", ".7z", ".cab", ".ace", ".arj", ".lzh", ".lha", ".z", ".zipx", ".sit",
                             ".sitx", ".r00", ".001", ".xar"}

OOXML_EXTENSIONS = {
    ".docx", ".dotx", ".xlsx", ".xltx", ".pptx", ".potx", ".ppsx", ".sldx", ".vsdx", ".vsdm",
    ".docm", ".dotm", ".xlsm", ".xltm", ".xlam", ".pptm", ".potm", ".ppsm", ".ppam", ".sldm", ".xlsb",
}
LEGACY_OFFICE_EXTENSIONS = {".doc", ".dot", ".xls", ".xlt", ".ppt", ".pot", ".pps", ".xla", ".ppa", ".vsd", ".mpp"}
ODF_EXTENSIONS = {".odt", ".ods", ".odp", ".odg", ".ott", ".ots", ".otp"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".svg"}
DOC_LIKE_EXTENSIONS = (
    OOXML_EXTENSIONS | LEGACY_OFFICE_EXTENSIONS | ODF_EXTENSIONS | IMAGE_EXTENSIONS
    | {".pdf", ".txt", ".rtf", ".csv", ".md", ".mp3", ".m4a", ".wav", ".mp4", ".mov", ".avi", ".mkv", ".zip",
       ".pages", ".numbers", ".key", ".epub"}
)

BINARY_DOC_EXTENSIONS = DOC_LIKE_EXTENSIONS - {".txt", ".md", ".csv"}

# --------------------------------------------------------------------------- results


@dataclass(frozen=True)
class Finding:
    code: str
    level: str  # SUSPICIOUS or DANGEROUS
    detail: str


@dataclass
class Verdict:
    findings: list[Finding] = field(default_factory=list)

    @property
    def status(self) -> str:
        if any(f.level == DANGEROUS for f in self.findings):
            return DANGEROUS
        return SUSPICIOUS if self.findings else SAFE

    @property
    def safe(self) -> bool:
        return not self.findings

    @property
    def reasons(self) -> str:
        return "; ".join(dict.fromkeys(f.detail for f in self.findings))

    @property
    def codes(self) -> list[str]:
        return list(dict.fromkeys(f.code for f in self.findings))


@dataclass
class SafetySettings:
    enabled: bool = True
    on_dangerous: str = "block"            # block | quarantine
    on_suspicious: str = "quarantine"      # quarantine | block | allow
    quarantine_folder: str = "_Quarantine"
    trusted_senders: list[str] = field(default_factory=list)
    allow: list[str] = field(default_factory=list)              # finding codes to accept (suspicious only)
    allow_extensions: list[str] = field(default_factory=list)   # extensions exempt from the dangerous-type list
    extra_dangerous_extensions: list[str] = field(default_factory=list)
    check_sender_auth: bool = True
    clamav: str = "auto"                   # auto | off | clamdscan | clamscan
    max_unpacked_mb: float = 1024


# --------------------------------------------------------------------------- sniffing


def _is_pe(data: bytes) -> bool:
    """MZ alone matches plain text ("MZ-1042,…"), so look for the real PE structure."""
    if b"This program cannot be run in DOS mode" in data[:1024]:
        return True
    if len(data) >= 0x40:
        offset = int.from_bytes(data[0x3C:0x40], "little")
        return 0 < offset < len(data) - 4 and data[offset:offset + 4] == b"PE\x00\x00"
    return False


def sniff(data: bytes) -> str | None:
    """Identify a file by its first bytes. Returns a short kind name or None."""
    head = data[:HEAD]
    if head.startswith(b"MZ") and _is_pe(data):
        return "pe"
    if head.startswith(b"\x7fELF"):
        return "elf"
    if head[:4] in (b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe",
                    b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"):
        return "macho"
    if head.startswith(b"#!"):
        return "script"
    if b"%PDF-" in head[:1024]:
        return "pdf"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "zip"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "ole"
    if head.startswith(b"{\\rtf"):
        return "rtf"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head.startswith(b"BM") and len(data) > 26:
        return "bmp"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if head[4:8] == b"ftyp":
        return "iso-media"  # mp4/mov/heic container
    if head.startswith(b"Rar!"):
        return "rar"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    if head.startswith(b"\x1f\x8b"):
        return "gzip"
    if head.startswith(b"BZh"):
        return "bzip2"
    if head.startswith(b"\xfd7zXZ\x00"):
        return "xz"
    if head.startswith(b"MSCF"):
        return "cab"
    lowered = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if lowered.startswith((b"<!doctype html", b"<html", b"<head", b"<body", b"<script", b"<iframe")):
        return "html"
    if b"<svg" in lowered[:1024]:
        return "svg"
    return None


EXECUTABLE_KINDS = {"pe", "elf", "macho"}
IMAGE_KINDS = {"jpeg", "png", "gif", "webp", "bmp", "tiff", "iso-media", "svg"}


# --------------------------------------------------------------------------- names

_BIDI = re.compile("[‪-‮⁦-⁩‎‏]")
_LONG_SPACES = re.compile(r"[   - ]{8,}")


def _ext(name: str) -> str:
    return PurePosixPath(name.replace("\\", "/")).suffix.lower()


def name_findings(filename: str, settings: SafetySettings, where: str = "") -> list[Finding]:
    prefix = f"{where}: " if where else ""
    out: list[Finding] = []
    base = PurePosixPath(filename.replace("\\", "/")).name
    ext = _ext(base)
    dangerous = DANGEROUS_EXTENSIONS | {e.lower() for e in settings.extra_dangerous_extensions}
    dangerous -= {e.lower() for e in settings.allow_extensions}

    if _BIDI.search(base):
        out.append(Finding("filename-trick", DANGEROUS,
                           f"{prefix}the file name contains hidden text-direction characters that disguise its real type"))
    if ext in dangerous:
        out.append(Finding("dangerous-type", DANGEROUS,
                           f"{prefix}{base} is a {ext} file, a type that can run programs or scripts"))
    elif ext in SUSPICIOUS_EXTENSIONS:
        code, why = SUSPICIOUS_EXTENSIONS[ext]
        out.append(Finding(code, SUSPICIOUS, f"{prefix}{base} is {why}"))
    elif ext in OPAQUE_ARCHIVE_EXTENSIONS:
        out.append(Finding("archive-uninspectable", SUSPICIOUS,
                           f"{prefix}{base} is an archive format whose contents can't be checked here"))

    stem_parts = [p for p in base.lower().split(".")[1:-1] if p]
    if ext in dangerous | set(SUSPICIOUS_EXTENSIONS) and any("." + p in DOC_LIKE_EXTENSIONS for p in stem_parts):
        out.append(Finding("double-extension", DANGEROUS,
                           f"{prefix}{base} pretends to be a document but really ends in {ext}"))
    if _LONG_SPACES.search(base):
        out.append(Finding("filename-trick", SUSPICIOUS,
                           f"{prefix}the file name has a long run of spaces that hides its real ending"))
    return out


# --------------------------------------------------------------------------- content checks

_MACRO_OLE = "_VBA_PROJECT".encode("utf-16-le")
_PDF_ACTIONS = re.compile(rb"/(JavaScript|JS|Launch|EmbeddedFile|RichMedia)(?![A-Za-z0-9])")
_PDF_HEX_NAME = re.compile(rb"#([0-9a-fA-F]{2})")
_PDF_STREAM = re.compile(rb"(?<!end)stream\r?\n.*?endstream", re.DOTALL)
_REL_TAG = re.compile(rb"<Relationship\b[^>]*>", re.IGNORECASE)
_REL_TARGET = re.compile(rb'Target\s*=\s*["\']([^"\']*)["\']', re.IGNORECASE)
_SVG_SCRIPT = re.compile(rb"<script|<foreignobject|<iframe|<embed|javascript:|\son[a-z]+\s*=", re.IGNORECASE)

_PDF_DETAIL = {
    b"javascript": ("pdf-javascript", "the PDF contains JavaScript"),
    b"js": ("pdf-javascript", "the PDF contains JavaScript"),
    b"launch": ("pdf-launch", "the PDF can launch another program"),
    b"embeddedfile": ("pdf-embedded-file", "the PDF has another file hidden inside it"),
    b"richmedia": ("pdf-rich-media", "the PDF embeds active media (Flash/3D)"),
}


def _pdf_findings(data: bytes) -> list[Finding]:
    if len(data) > 200 * 1024 * 1024:
        return [Finding("pdf-too-big", SUSPICIOUS, "the PDF is too large to inspect")]
    texts = [_PDF_STREAM.sub(b" ", data)]
    budget, seen = 32 * 1024 * 1024, 0
    for m in re.finditer(rb"(?<!end)stream\r?\n", data):  # object streams hide dictionaries inside compressed data
        if data[max(0, m.start() - 400):m.start()].find(b"/ObjStm") < 0:
            continue
        end = data.find(b"endstream", m.end())
        if end < 0:
            break
        seen += 1
        if seen > 2000:
            break
        try:
            chunk = zlib.decompressobj().decompress(data[m.end():end], 4 * 1024 * 1024)
        except zlib.error:
            continue
        texts.append(chunk)
        budget -= len(chunk)
        if budget <= 0:
            break
    found: dict[str, Finding] = {}
    for text in texts:
        text = _PDF_HEX_NAME.sub(lambda m: bytes([int(m.group(1), 16)]), text)  # /J#61vaScript → /JavaScript
        for m in _PDF_ACTIONS.finditer(text):
            code, why = _PDF_DETAIL[m.group(1).lower()]
            found.setdefault(code, Finding(code, SUSPICIOUS, why))
    return list(found.values())


def _ole_findings(data: bytes) -> list[Finding]:
    out = []
    if _MACRO_OLE in data:
        out.append(Finding("macro", SUSPICIOUS, "the Office file contains macros (VBA code)"))
    if b"Equation.3" in data or b"E\x00q\x00u\x00a\x00t\x00i\x00o\x00n\x00.\x003" in data:
        out.append(Finding("equation-editor", SUSPICIOUS, "the file embeds the old Equation Editor (a known exploit path)"))
    return out


def _rtf_findings(data: bytes) -> list[Finding]:
    out = []
    low = data.lower()
    if b"\\objdata" in low or b"\\objemb" in low or b"\\objautlink" in low:
        out.append(Finding("rtf-object", SUSPICIOUS, "the RTF document embeds an object (a known exploit path)"))
    if b"Equation.3" in data:
        out.append(Finding("equation-editor", SUSPICIOUS, "the file embeds the old Equation Editor (a known exploit path)"))
    return out


def _svg_findings(data: bytes) -> list[Finding]:
    if _SVG_SCRIPT.search(data[:2 * 1024 * 1024]):
        return [Finding("script-in-svg", SUSPICIOUS, "the SVG image contains script or embedded web content")]
    return []


def _rels_findings(zf: zipfile.ZipFile, name: str) -> list[Finding]:
    try:
        with zf.open(name) as fh:
            xml = fh.read(1024 * 1024)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError, EOFError, zlib.error):
        return []
    out = []
    for tag in _REL_TAG.findall(xml):
        if b"external" not in tag.lower():
            continue
        target_m = _REL_TARGET.search(tag)
        target = target_m.group(1).lower() if target_m else b""
        kind = tag.lower()
        remote_kind = any(k in kind for k in (b"attachedtemplate", b"oleobject", b"/frame", b"subdocument"))
        if remote_kind or target.startswith((b"file:", b"\\\\", b"//")):
            what = "a template or object from another location" if remote_kind else "a file on a network share"
            out.append(Finding("remote-content", SUSPICIOUS,
                               f"the document loads {what} when opened"))
            break
    return out


def _collapse_unreadable(findings: list[Finding], prefix: str = "") -> list[Finding]:
    """One line instead of one per file when many members are unreadable or password-protected."""
    unreadable = [f for f in findings if f.code == "archive-uninspectable" and f.detail.endswith("could not be read")]
    locked = [f for f in findings if f.code == "archive-encrypted"]
    rest = [f for f in findings if f not in unreadable and f not in locked]
    if len(unreadable) == 1:
        rest += unreadable
    elif unreadable:
        rest.append(Finding("archive-uninspectable", SUSPICIOUS,
                            f"{prefix}{len(unreadable)} files inside could not be read (damaged or unusually built archive)"))
    if len(locked) == 1:
        rest += locked
    elif locked:
        rest.append(Finding("archive-encrypted", SUSPICIOUS,
                            f"{prefix}{len(locked)} files inside are password-protected, so their contents can't be checked"))
    return list(dict.fromkeys(rest))


@dataclass
class _Budget:
    left: int


def _zip_reader(zf: zipfile.ZipFile, info: zipfile.ZipInfo):
    def read(n: int | None = None) -> bytes:
        with zf.open(info) as fh:
            return fh.read() if n is None else fh.read(n)

    return read


def _tar_reader(tf: tarfile.TarFile, member: tarfile.TarInfo):
    def read(n: int | None = None) -> bytes:
        fh = tf.extractfile(member)
        if fh is None:
            return b""
        with fh:
            return fh.read() if n is None else fh.read(n)

    return read


class Scanner:
    def __init__(self, settings: SafetySettings | None = None):
        self.settings = settings or SafetySettings()
        self._clam_cmd: list[str] | None = None
        self._clam_checked = False
        self.clam_broken = False

    # ---- public

    def scan(self, filename: str, content: bytes, *, sender_email: str = "", sender_name: str = "",
             auth_results: list[str] | None = None, use_clamav: bool = True) -> Verdict:
        return self.scan_many([(filename, content)], sender_email=sender_email, sender_name=sender_name,
                              auth_results=auth_results, use_clamav=use_clamav)[0]

    def scan_many(self, files: list[tuple[str, bytes]], *, sender_email: str = "", sender_name: str = "",
                  auth_results: list[str] | None = None, use_clamav: bool = True) -> list[Verdict]:
        s = self.settings
        spoof = sender_findings(auth_results or []) if s.check_sender_auth else []
        trusted = bool(sender_email) and any(_sender_matches(p, sender_email, sender_name) for p in s.trusted_senders)
        verdicts: list[Verdict] = []
        for filename, content in files:
            found = self._check(filename, content, _Budget(int(s.max_unpacked_mb * 1024 * 1024)), 0)
            if not any(f.level == DANGEROUS for f in found):
                found = [f for f in found if f.code not in s.allow]
                if trusted and not spoof:
                    found = [f for f in found if f.level == DANGEROUS]
            found = found + [f for f in spoof if f not in found and f.code not in s.allow]
            verdicts.append(Verdict(found))

        if use_clamav:
            pending = [i for i, v in enumerate(verdicts) if v.status != DANGEROUS]
            hits = self._clamav([files[i] for i in pending])
            for pos, signature in hits.items():
                verdicts[pending[pos]].findings.append(
                    Finding("malware", DANGEROUS, f"ClamAV recognised it as malware ({signature})"))
        return verdicts

    # ---- one file

    def _check(self, filename: str, data: bytes, budget: _Budget, depth: int, where: str = "") -> list[Finding]:
        findings = name_findings(filename, self.settings, where)
        if any(f.level == DANGEROUS for f in findings):
            return findings
        prefix = f"{where}: " if where else ""
        ext = _ext(filename)
        kind = sniff(data)

        if kind in EXECUTABLE_KINDS:
            return findings + [Finding("disguised-executable", DANGEROUS,
                                       f"{prefix}{PurePosixPath(filename).name} is really a program"
                                       + (f", not a {ext} file" if ext else " (it has no file extension)"))]
        if kind == "script" and ext in BINARY_DOC_EXTENSIONS:
            return findings + [Finding("disguised-executable", DANGEROUS,
                                       f"{prefix}{PurePosixPath(filename).name} is really a script, not a {ext} file")]

        findings += self._mismatch(filename, ext, kind, prefix)

        if kind == "pdf":
            findings += [Finding(f.code, f.level, prefix + f.detail) for f in _pdf_findings(data)]
        elif kind == "ole":
            findings += [Finding(f.code, f.level, prefix + f.detail) for f in _ole_findings(data)]
        elif kind == "rtf":
            findings += [Finding(f.code, f.level, prefix + f.detail) for f in _rtf_findings(data)]
        elif kind == "svg" or ext == ".svg":
            findings += [Finding(f.code, f.level, prefix + f.detail) for f in _svg_findings(data)]
        elif kind == "html" and not any(f.code == "html" for f in findings):
            findings.append(Finding("html", SUSPICIOUS, f"{prefix}it is an HTML page (a common phishing format)"))
        elif kind == "zip":
            findings += self._zip(filename, data, budget, depth, where)
        elif kind in ("gzip", "bzip2", "xz") or ext in (".tar", ".tgz", ".gz", ".bz2", ".xz", ".tbz", ".txz"):
            findings += self._tar_or_compressed(filename, data, kind, budget, depth, where)
        elif kind in ("rar", "7z", "cab") and not any(f.code == "archive-uninspectable" for f in findings):
            findings.append(Finding("archive-uninspectable", SUSPICIOUS,
                                    f"{prefix}it is a {kind} archive whose contents can't be checked here"))
        elif ext == ".eml":
            findings += self._eml(data, budget, depth, where)
        return findings

    @staticmethod
    def _mismatch(filename: str, ext: str, kind: str | None, prefix: str) -> list[Finding]:
        name = PurePosixPath(filename).name
        if ext == ".pdf" and kind != "pdf":
            return [Finding("type-mismatch", SUSPICIOUS, f"{prefix}{name} is named .pdf but is not a PDF")]
        if ext in IMAGE_EXTENSIONS and kind is not None and kind not in IMAGE_KINDS:
            return [Finding("type-mismatch", SUSPICIOUS, f"{prefix}{name} is named like an image but contains {kind} data")]
        if ext in OOXML_EXTENSIONS | ODF_EXTENSIONS and kind is not None and kind not in ("zip", "ole", "rtf"):
            return [Finding("type-mismatch", SUSPICIOUS, f"{prefix}{name} is named {ext} but contains {kind} data")]
        if ext in LEGACY_OFFICE_EXTENSIONS and kind is not None and kind not in ("ole", "rtf", "zip", "html"):
            return [Finding("type-mismatch", SUSPICIOUS, f"{prefix}{name} is named {ext} but contains {kind} data")]
        return []

    # ---- containers

    def _member(self, name: str, read, size: int, encrypted: bool, budget: _Budget, depth: int,
                where: str) -> list[Finding]:
        """Checks for one archive member; `read(n)` returns its first n bytes (everything if n is None)."""
        norm = name.replace("\\", "/")
        parts = [p for p in norm.split("/") if p]
        base = parts[-1] if parts else name
        if not parts or norm.startswith("__MACOSX/") or (base.startswith("._") and "__MACOSX" in parts):
            return []
        label = f"{where} → {base}" if where else base
        out: list[Finding] = []
        if ".." in parts or norm.startswith("/"):
            return [Finding("path-traversal", DANGEROUS, f"{label}: the archive tries to write outside its folder")]
        if any(p.lower().endswith(".app") for p in parts[:-1]) or base.lower().endswith(".app"):
            return [Finding("archive-executable", DANGEROUS, f"{label}: contains a macOS application")]
        out += [Finding("archive-executable" if f.code == "dangerous-type" else f.code, f.level,
                        f"contains {base}" if f.code == "dangerous-type" else f.detail)
                for f in name_findings(base, self.settings, "")
                if f.code != "archive-uninspectable"]
        if any(f.level == DANGEROUS for f in out):
            return out
        if encrypted:
            return out + [Finding("archive-encrypted", SUSPICIOUS,
                                  f"{label} is password-protected, so its contents can't be checked")]
        if depth + 1 > MAX_DEPTH:
            return out + [Finding("archive-uninspectable", SUSPICIOUS, "archives are nested too deeply to check")]
        too_big = size > MEMBER_SCAN_LIMIT or budget.left < size
        try:
            data = read(HEAD if too_big else None)
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError, EOFError, zlib.error,
                tarfile.TarError):
            return out + [Finding("archive-uninspectable", SUSPICIOUS, f"{label} could not be read")]
        if too_big:  # too large to unpack and check fully, but never let a program hide behind its size
            kind = sniff(data)
            if kind in EXECUTABLE_KINDS or (kind == "script" and _ext(base) in BINARY_DOC_EXTENSIONS):
                out.append(Finding("disguised-executable", DANGEROUS, f"{label} is really a program"))
            return out
        budget.left -= len(data)
        inner = self._check(base, data, budget, depth + 1, where=label)
        return out + [f for f in inner if f not in out]

    def _zip(self, filename: str, data: bytes, budget: _Budget, depth: int, where: str) -> list[Finding]:
        prefix = f"{where}: " if where else ""
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
            infos = zf.infolist()
        except (zipfile.BadZipFile, OSError, EOFError, NotImplementedError, ValueError):
            return []  # damaged: no program can open it either
        if len(infos) > MAX_MEMBERS:
            return [Finding("archive-large", SUSPICIOUS, f"{prefix}the archive holds {len(infos):,} files, too many to check")]
        total = sum(i.file_size for i in infos)
        if total > budget.left or (total > 100 * 1024 * 1024 and total > 200 * max(1, len(data))):
            return [Finding("archive-bomb", SUSPICIOUS,
                            f"{prefix}the archive unpacks to {total // (1024 * 1024)} MB, far more than its size")]
        names = {i.filename.lower() for i in infos}
        out: list[Finding] = []
        office = "[content_types].xml" in names and any(
            n.startswith(("word/", "xl/", "ppt/", "visio/")) for n in names)
        odf = "mimetype" in names and "meta-inf/manifest.xml" in names

        if office:
            for i in infos:
                low = i.filename.lower()
                if low.endswith("vbaproject.bin"):
                    out.append(Finding("macro", SUSPICIOUS, f"{prefix}the Office file contains macros (VBA code)"))
                elif low.endswith(".rels"):
                    out += [Finding(f.code, f.level, prefix + f.detail) for f in _rels_findings(zf, i.filename)]
                elif "/embeddings/" in low and not i.is_dir():
                    out += self._member(i.filename, _zip_reader(zf, i), i.file_size, bool(i.flag_bits & 1),
                                        budget, depth, where)
        elif odf:
            if any(n.startswith(("basic/", "scripts/")) for n in names):
                out.append(Finding("macro", SUSPICIOUS, f"{prefix}the document contains macros"))
        else:
            for i in infos:
                if i.is_dir():
                    continue  # a .app folder is caught through the files inside it
                out += self._member(i.filename, _zip_reader(zf, i), i.file_size, bool(i.flag_bits & 1),
                                    budget, depth, where)
        return _collapse_unreadable(out, prefix)

    def _tar_or_compressed(self, filename: str, data: bytes, kind: str | None, budget: _Budget, depth: int,
                           where: str) -> list[Finding]:
        prefix = f"{where}: " if where else ""
        try:
            tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
        except (tarfile.TarError, OSError, EOFError, zlib.error, lzma.LZMAError):
            tf = None
        if tf is None:
            decoders = {"gzip": lambda: zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(data, 65536),
                        "bzip2": lambda: bz2.BZ2Decompressor().decompress(data, 65536),
                        "xz": lambda: lzma.LZMADecompressor().decompress(data, 65536)}
            if kind not in decoders:
                return []
            try:
                head = decoders[kind]()
            except (OSError, EOFError, zlib.error, lzma.LZMAError, ValueError):
                return []
            inner_name = PurePosixPath(filename).stem
            return self._check(inner_name, head, budget, depth + 1, where=where or filename)
        out: list[Finding] = []
        total, count = 0, 0
        with tf:
            try:
                for m in tf:  # lazily: a hostile archive is refused before its data is unpacked
                    count += 1
                    total += max(m.size, 0)
                    if count > MAX_MEMBERS:
                        return [Finding("archive-large", SUSPICIOUS,
                                        f"{prefix}the archive holds more than {MAX_MEMBERS:,} files, too many to check")]
                    if total > budget.left:
                        return [Finding("archive-bomb", SUSPICIOUS,
                                        f"{prefix}the archive unpacks to an enormous size")]
                    if not m.isfile():
                        continue
                    out += self._member(m.name, _tar_reader(tf, m), m.size, False, budget, depth, where)
            except (tarfile.TarError, OSError, EOFError, zlib.error, lzma.LZMAError):
                out.append(Finding("archive-uninspectable", SUSPICIOUS,
                                   f"{prefix}the archive is damaged or unreadable"))
        return _collapse_unreadable(out, prefix)

    def _eml(self, data: bytes, budget: _Budget, depth: int, where: str) -> list[Finding]:
        if depth + 1 > MAX_DEPTH:
            return []
        import email
        import email.policy

        try:
            msg = email.message_from_bytes(data, policy=email.policy.default)
            parts = [(p.get_filename(), p.get_payload(decode=True)) for p in msg.walk() if not p.is_multipart()]
        except Exception:  # noqa: BLE001 - malformed mail: nothing to unpack
            return []
        out: list[Finding] = []
        for name, payload in parts:
            if name and payload:
                out += self._check(name, payload, budget, depth + 1, where=where or "attached email")
        return list(dict.fromkeys(out))

    # ---- ClamAV

    def _clamav_cmd(self) -> list[str] | None:
        if self._clam_checked:
            return self._clam_cmd
        self._clam_checked = True
        mode = self.settings.clamav
        if mode == "off":
            return None
        search = os.environ.get("PATH", "") + os.pathsep + "/opt/homebrew/bin" + os.pathsep + "/usr/local/bin"
        names = {"auto": ["clamdscan"], "clamdscan": ["clamdscan"], "clamscan": ["clamscan"]}.get(mode, [])
        for name in names:
            path = shutil.which(name, path=search)
            if path:
                self._clam_cmd = [path, "--no-summary"] + (["--fdpass"] if name == "clamdscan" else [])
                return self._clam_cmd
        return None

    def clamav_path(self) -> str | None:
        """The ClamAV program that will be used, if any (for `filekeeper doctor`)."""
        cmd = self._clamav_cmd()
        return cmd[0] if cmd else None

    def _clamav(self, files: list[tuple[str, bytes]]) -> dict[int, str]:
        """Index → signature name for every file ClamAV flags."""
        cmd = self._clamav_cmd()
        if not cmd or not files or self.clam_broken:
            return {}
        with tempfile.TemporaryDirectory(prefix="filekeeper-scan-") as tmp:
            paths = []
            for i, (_name, content) in enumerate(files):
                p = os.path.join(tmp, f"{i:05d}.bin")
                with open(p, "wb") as fh:
                    fh.write(content)
                paths.append(p)
            try:
                proc = subprocess.run([*cmd, *paths], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900, check=False)
            except (OSError, subprocess.SubprocessError) as exc:
                log.warning("ClamAV could not run (%s); continuing without it", exc)
                self.clam_broken = True
                return {}
        if proc.returncode not in (0, 1):
            log.warning("ClamAV failed (%s); continuing without it", (proc.stderr or proc.stdout).strip()[:200])
            self.clam_broken = True
            return {}
        hits: dict[int, str] = {}
        for line in proc.stdout.splitlines():
            m = re.match(r"^(?P<path>.+?): (?P<sig>.+) FOUND$", line.strip())
            if m:
                idx = re.search(r"(\d{5})\.bin$", m.group("path"))
                if idx:
                    hits[int(idx.group(1))] = m.group("sig")
        return hits


# --------------------------------------------------------------------------- sender checks


def sender_findings(auth_results: list[str]) -> list[Finding]:
    """Raise a flag when the receiving server says the sender failed authentication.

    Only *negative* results are used: a forged "pass" can't make anything look
    safer, because passing is never a reason to skip a check.
    """
    text = " ".join(auth_results).lower()
    if not text:
        return []
    dmarc_fail = re.search(r"\bdmarc=fail\b", text) is not None
    spf_fail = re.search(r"\bspf=(?:fail|hardfail)\b", text) is not None
    dkim_pass = re.search(r"\bdkim=pass\b", text) is not None
    if dmarc_fail or (spf_fail and not dkim_pass):
        return [Finding("sender-spoofed", SUSPICIOUS,
                        "the sender failed email authentication (SPF/DKIM/DMARC), so the From address may be forged")]
    return []


def _sender_matches(pattern: str, email: str, name: str) -> bool:
    pattern = pattern.strip().lower()
    email = email.lower()
    if "@" in pattern:
        return fnmatch.fnmatchcase(email, pattern)
    domain = email.rpartition("@")[2]
    if any(ch in pattern for ch in "*?["):
        return fnmatch.fnmatchcase(domain, pattern) or fnmatch.fnmatchcase(name.lower(), pattern)
    return domain == pattern or domain.endswith("." + pattern)
