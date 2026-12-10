"""v1.7 T7: проверка содержимого CV — сигнатуры файлов.

Раньше CV проверялся только по расширению имени и заявленному file_size:
блоб в БД мог оказаться чем угодно (exe под именем cv.pdf). Теперь байты
сверяются с сигнатурой формата (магические числа заголовка).
"""
from __future__ import annotations

from pathlib import PurePosixPath

# допустимые расширения CV — из визарда кандидата (B2.3)
_CV_SIGNATURE_MAX = 1024      # PDF: %PDF- ищем в первом килобайте
_TXT_ZERO_MAX = 8192          # TXT: бинарные нули ищем в первых 8 КБ


def cv_bytes_match(file_name: str, data: bytes) -> bool:
    """Похожи ли байты на резюме заявленного формата (v1.7 T7)?

    Расширение — по имени файла (регистр не важен), сигнатуры:
      .pdf  — b"%PDF-" в первых 1024 байтах;
      .docx/.odt — ZIP-контейнер: начинается с b"PK\\x03\\x04";
      .doc  — OLE2: начинается с b"\\xd0\\xcf\\x11\\xe0";
      .rtf  — data.lstrip() начинается с b"{\\\\rtf";
      .txt  — в первых 8192 байтах нет байта b"\\x00" (не бинарный).
    Неизвестное расширение или пустые байты → False.
    """
    if not data:
        return False
    ext = PurePosixPath((file_name or "").lower()).suffix
    if ext == ".pdf":
        return b"%PDF-" in data[:_CV_SIGNATURE_MAX]
    if ext in (".docx", ".odt"):
        return data.startswith(b"PK\x03\x04")
    if ext == ".doc":
        return data.startswith(b"\xd0\xcf\x11\xe0")
    if ext == ".rtf":
        return data.lstrip().startswith(b"{\\rtf")
    if ext == ".txt":
        return b"\x00" not in data[:_TXT_ZERO_MAX]
    return False
