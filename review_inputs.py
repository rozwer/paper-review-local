"""Local document conversion and storage for Paper Review."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from email import policy
from email.parser import BytesParser
from pathlib import Path

LIBRARY = Path.cwd() / ".paper-review"
SOURCE_TYPES = {".tex", ".pptx"}
INPUT_TYPES = SOURCE_TYPES | {".pdf"}
MAX_UPLOAD = 150 * 1024 * 1024


def source_path(pdf):
    folder = pdf.with_name(pdf.name + ".review") / "source"
    marker = folder / "current"
    if not marker.is_file():
        return None
    key = marker.read_text(encoding="utf-8")
    if not re.fullmatch("[a-f0-9]{32}", key):
        return None
    return next((file for file in (folder / key).iterdir()
                 if file.is_file() and file.suffix.lower() in SOURCE_TYPES), None)


def attach_source(pdf, name, data):
    current = source_path(pdf)
    if current and current.name == name and current.read_bytes() == data:
        return
    folder = pdf.with_name(pdf.name + ".review") / "source"
    key = uuid.uuid4().hex
    target = folder / key
    target.mkdir(parents=True)
    (target / name).write_bytes(data)
    (folder / "current").write_text(key, encoding="utf-8")


def read_upload(handler):
    length = int(handler.headers.get("Content-Length", "0"))
    if not 0 < length <= MAX_UPLOAD:
        raise ValueError("ファイルの合計を150 MB未満にしてください。")
    content_type = handler.headers.get("Content-Type", "")
    if not content_type.startswith("multipart/form-data;"):
        raise ValueError("ファイルを選択してください。")
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + handler.rfile.read(length))
    files = {}
    for part in message.iter_parts():
        field = part.get_param("name", header="content-disposition")
        name = part.get_filename()
        if not name or field not in ("document", "source"):
            continue
        if (name.startswith((".", "-")) or any(ch in name for ch in '/\\:\x00\r\n')
                or Path(name).name != name):
            raise ValueError("ファイル名を変更してから取り込んでください。")
        types = INPUT_TYPES if field == "document" else SOURCE_TYPES
        if Path(name).suffix.lower() not in types:
            raise ValueError("原稿はPDF・TeX・PPTX、元ファイルはTeX・PPTXに対応しています。")
        files[field] = (name, part.get_payload(decode=True))
    return files


def convert(source, target):
    """Convert into an isolated output directory. Never overwrite the author's PDF."""
    source = source.absolute()
    work = Path(tempfile.mkdtemp(prefix="paper-review-"))
    env = os.environ.copy()
    if source.suffix.lower() == ".pptx":
        if sys.platform == "darwin":
            # The generic headless backend can emit blank Japanese glyphs on macOS.
            env["SAL_USE_VCLPLUGIN"] = "osx"
        office = shutil.which("soffice") or shutil.which("libreoffice")
        for exe in ("/Applications/LibreOffice.app/Contents/MacOS/soffice",
                    r"C:\Program Files\LibreOffice\program\soffice.exe"):
            if not office and Path(exe).is_file():
                office = exe
        if not office:
            raise ValueError("PPTXの変換にはLibreOfficeが必要です。PDFと元ファイルの組でも開けます。")
        cmd = [office, "-env:UserInstallation=" + (work / "profile").as_uri(), "--headless",
               "--convert-to", "pdf:impress_pdf_Export", "--outdir", str(work), str(source)]
        output = work / (source.stem + ".pdf")
        runs = 1
    else:
        head = source.read_text(encoding="utf-8", errors="replace")[:4096]
        engine = "lualatex"
        magic = re.search(r"(?im)^%\s*!TEX\s+program\s*=\s*(pdflatex|xelatex|lualatex)\b", head)
        if magic:
            engine = magic.group(1).lower()
        if sys.platform == "darwin":
            env["PATH"] = env.get("PATH", "") + os.pathsep + "/Library/TeX/texbin"
        if not shutil.which(engine, path=env["PATH"]):
            raise ValueError(f"TeXの変換には {engine} が必要です。PDFと元ファイルの組でも開けます。")
        env.update(openout_any="p", TEXMFOUTPUT=str(work))
        cmd = [engine, "-no-shell-escape", "-halt-on-error", "-interaction=nonstopmode",
               "-jobname=preview", "-output-directory=" + str(work), "./" + source.name]
        output = work / "preview.pdf"
        runs = 2
    for _ in range(runs):
        result = subprocess.run(cmd, cwd=source.parent, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
        if result.returncode or not output.is_file():
            log = result.stdout.decode(errors="replace")
            print(log[-1500:], flush=True)
            detail = next((line[:160] for line in log.splitlines() if line.startswith("!")), "")
            raise ValueError(f"変換できませんでした。{detail} 起動した端末のログを確認してください。")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(output, target)


def import_file(files, available):
    if "document" not in files:
        raise ValueError("取り込むファイルを選択してください。")
    name, data = files["document"]
    is_pdf = Path(name).suffix.lower() == ".pdf"
    base = Path(name).stem if is_pdf else name
    key = name if is_pdf else name + ".pdf"
    n = 2
    names = set(available) | {p.name for p in saved_pdfs()}
    while key in names:
        key = f"{base} ({n}).pdf"
        n += 1
    folder = LIBRARY / uuid.uuid4().hex
    folder.mkdir(parents=True)
    pdf = folder / key
    if is_pdf:
        pdf.write_bytes(data)
        if "source" in files:
            attach_source(pdf, *files["source"])
    else:
        attach_source(pdf, name, data)
        convert(source_path(pdf), pdf)
    return pdf


def saved_pdfs():
    for folder in sorted(LIBRARY.glob("*")):
        if not re.fullmatch("[a-f0-9]{32}", folder.name):
            continue
        for pdf in folder.iterdir():
            if pdf.is_file() and pdf.suffix.lower() == ".pdf" and (folder / "ready").is_file():
                yield pdf
