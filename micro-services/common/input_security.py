"""Constrain evaluation files and untrusted XLSX archive decompression."""
import io
import os
import re
import zipfile
from pathlib import Path
from fastapi import HTTPException

def workbook_path(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}\.xlsx", name):
        raise HTTPException(422, "Nombre de archivo inválido")
    root = Path(os.getenv("EVALUATION_DIR", "evaluation_files")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    if path.is_symlink() or path.resolve().parent != root:
        raise HTTPException(422, "Ruta de archivo inválida")
    return path

def validate_workbook(data):
    if not data or len(data) > 16 * 1024 * 1024:
        raise HTTPException(413, "Archivo demasiado grande o vacío")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            entries = z.infolist()
            if len(entries) > 2000 or sum(i.file_size for i in entries) > 64*1024*1024 or "[Content_Types].xml" not in z.namelist() or "xl/workbook.xml" not in z.namelist():
                raise ValueError()
            if any(i.flag_bits & 1 or i.filename.startswith("/") or ".." in i.filename.split("/") for i in entries):
                raise ValueError()
    except (zipfile.BadZipFile, ValueError, OSError):
        raise HTTPException(422, "Archivo XLSX inválido")
