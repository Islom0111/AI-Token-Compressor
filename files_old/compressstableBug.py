#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Универсальный компрессор текстовых данных для LLM (Gemini, Claude, GPT)
с поддержкой файлов и папок, умным парсингом путей, символическими ссылками (Path Aliases),
многопроцессорным анализом и безопасной обработкой синтаксиса.
"""

import sys
import os
import re
import json
import time
import logging
import argparse
import subprocess
import platform
from pathlib import Path
from datetime import datetime
from collections import Counter
import concurrent.futures

# --- Базовые директории скрипта ---
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
COMPRESSED_DIR = os.path.join(SCRIPT_DIR, "compressed_files")
LOGS_DIR = os.path.join(SCRIPT_DIR, "logs")

os.makedirs(COMPRESSED_DIR, exist_ok=True)
os.makedirs(LOGS_DIR, exist_ok=True)

# Игнорируемые служебные папки при сканировании директорий
IGNORED_DIRS = {
    '.git', '.svn', '.hg', 'node_modules', '__pycache__', '.venv', 'venv',
    '.idea', '.vscode', 'dist', 'build', 'bin', 'obj', '.pytest_cache'
}

# Игнорируемые бинарные/медиа расширения
BINARY_EXTENSIONS = {
    '.exe', '.dll', '.so', '.dylib', '.bin', '.obj', '.o', '.a',
    '.zip', '.tar', '.gz', '.7z', '.rar', '.iso',
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico', '.svg',
    '.mp3', '.wav', '.flac', '.ogg', '.m4a', '.mp4', '.mkv', '.avi', '.mov',
    '.pdf', '.docx', '.xlsx', '.pptx', '.sqlite', '.db'
}

# --- Инициализация логирования ---
def setup_logging(enable_cleanup: bool = True) -> logging.Logger:
    today_str = datetime.now().strftime("%Y-%m-%d")
    log_file = os.path.join(LOGS_DIR, f"compress_{today_str}.log")

    logger = logging.getLogger("LLM_Compressor")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    # Запись в файл
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh_fmt = logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    fh.setFormatter(fh_fmt)
    logger.addHandler(fh)

    # Вывод в консоль
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch_fmt = logging.Formatter("%(message)s")
    ch.setFormatter(ch_fmt)
    logger.addHandler(ch)

    if enable_cleanup:
        cleanup_old_logs(logger, max_days=90)

    return logger

def cleanup_old_logs(logger: logging.Logger, max_days: int = 90):
    """Удаляет логи старше указанного количества дней."""
    now = time.time()
    cutoff = now - (max_days * 86400)
    deleted_count = 0

    try:
        for fname in os.listdir(LOGS_DIR):
            if fname.startswith("compress_") and fname.endswith(".log"):
                fpath = os.path.join(LOGS_DIR, fname)
                if os.path.isfile(fpath) and os.path.getmtime(fpath) < cutoff:
                    try:
                        os.remove(fpath)
                        deleted_count += 1
                    except Exception as e:
                        logger.warning(f"Не удалось удалить лог {fname}: {e}")
        if deleted_count > 0:
            logger.info(f"[*] Ротация логов: удалено {deleted_count} файлов старше {max_days} дней.")
    except Exception as e:
        logger.warning(f"Ошибка при очистке логов: {e}")

# --- Кросс-платформенная работа с буфером обмена ---
def copy_file_to_clipboard(file_path: str, logger: logging.Logger) -> bool:
    """Универсально копирует путь или файл в буфер обмена."""
    abs_path = os.path.abspath(file_path)
    system = platform.system()

    try:
        if system == "Windows":
            # Безопасное экранирование одинарных кавычек для PowerShell
            ps_path = abs_path.replace("'", "''")
            cmd = f'powershell -NoProfile -Command "Set-Clipboard -LiteralPath \'{ps_path}\'"'
            res = subprocess.run(cmd, shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if res.returncode == 0:
                logger.info("[+] Файл скопирован в буфер обмена Windows (готов к Ctrl+V в чат/проводник).")
                return True
        elif system == "Darwin":  # macOS
            cmd = f"osascript -e 'set the clipboard to POSIX file \"{abs_path}\"'"
            res = subprocess.run(cmd, shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if res.returncode == 0:
                logger.info("[+] Файл скопирован в буфер обмена macOS.")
                return True
        elif system == "Linux":
            for tool, args in [("xclip", ["-selection", "clipboard", "-t", "text/uri-list"]), ("wl-copy", [])]:
                if subprocess.call(f"which {tool}", shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0:
                    uri = Path(abs_path).as_uri()
                    subprocess.run([tool] + args, input=uri.encode('utf-8'), check=True)
                    logger.info(f"[+] Путь скопирован в буфер через {tool}.")
                    return True
    except Exception as e:
        logger.debug(f"Буфер обмена не сработал: {e}")

    logger.warning(f"[-] Автокопирование в буфер недоступно. Результат сохранен в: {abs_path}")
    return False

# --- Безопасная нормализация путей файловой системы ---
def normalize_fs_path(raw_path: str) -> Path:
    """
    Корректно обрабатывает сырые пути:
    - Удаляет случайные внешние кавычки (из CMD/PowerShell)
    - Раскрывает ~ (домашний каталог) и переменные окружения ($VAR / %VAR%)
    - Разрешает реальные системные симлинки и канонизирует разделители
    """
    clean = raw_path.strip().strip('\'"')
    expanded = os.path.expandvars(os.path.expanduser(clean))
    path_obj = Path(expanded).resolve()
    return path_obj

def is_text_file(filepath: Path) -> bool:
    """Проверяет, является ли файл текстовым (без бинарных нулевых байтов)."""
    if filepath.suffix.lower() in BINARY_EXTENSIONS:
        return False
    try:
        with open(filepath, "rb") as f:
            chunk = f.read(4096)
            if b'\x00' in chunk:
                return False
        return True
    except Exception:
        return False

def read_input_target(target_path: Path, logger: logging.Logger) -> tuple[str, str, str]:
    """
    Универсально читает входную цель:
    Если передан файл — возвращает его содержимое.
    Если передана папка (например, C:\\Users\\User\\Music) — сканирует и объединяет
    все текстовые файлы в структурированный дамп.
    """
    if not target_path.exists():
        raise FileNotFoundError(f"Путь не найден: {target_path}")

    if target_path.is_file():
        logger.info(f"Обработка одиночного файла: {target_path}")
        with open(target_path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(), target_path.stem, target_path.suffix

    if target_path.is_dir():
        logger.info(f"[*] Передана папка. Запуск рекурсивного сбора контекста: {target_path}")
        combined_text = []
        file_count = 0

        for root, dirs, files in os.walk(target_path):
            dirs[:] = [d for d in dirs if d not in IGNORED_DIRS and not d.startswith('.')]
            for file in sorted(files):
                file_p = Path(root) / file
                if is_text_file(file_p):
                    try:
                        rel_path = file_p.relative_to(target_path).as_posix()
                        with open(file_p, "r", encoding="utf-8", errors="replace") as f:
                            file_content = f.read()
                        combined_text.append(f"\n=== [FILE: {rel_path}] ===\n{file_content}\n")
                        file_count += 1
                    except Exception as e:
                        logger.warning(f"Не удалось прочитать {file_p}: {e}")

        logger.info(f"[+] Собрано файлов из папки: {file_count}")
        bundle_content = "".join(combined_text)
        return bundle_content, f"{target_path.name}_bundle", ".txt"

    raise ValueError(f"Неизвестный тип объекта: {target_path}")

# --- Модуль парсинга путей в тексте и создание виртуальных симлинков (Path Aliasing) ---

# Регулярные выражения для Windows (буквы дисков, UNC-пути) и Unix/Posix путей
RE_WIN_PATH = re.compile(r'(?:[a-zA-Z]:\\|\\\\)[a-zA-Z0-9_\.\-\\]{4,}', re.UNICODE)
RE_WIN_ALT_PATH = re.compile(r'[a-zA-Z]:/[a-zA-Z0-9_\.\-/]{4,}', re.UNICODE)
RE_UNIX_PATH = re.compile(r'(?:~|/)[a-zA-Z0-9_\.\-]+(?:/[a-zA-Z0-9_\.\-]+){2,}', re.UNICODE)

def extract_and_alias_paths(text: str, mode: str, logger: logging.Logger) -> tuple[str, dict]:
    """
    Находит все системные пути внутри содержимого (например, C:\\Users\\User\\Music\\...),
    вычисляет наиболее частотные базовые директории и заменяет их на виртуальные
    символические ссылки (@SYM0@, @SYM1@...).
    """
    logger.debug("Анализ и нормализация системных путей в тексте...")
    
    # Сбор всех найденных в тексте путей
    found_paths = []
    found_paths.extend(RE_WIN_PATH.findall(text))
    found_paths.extend(RE_WIN_ALT_PATH.findall(text))
    found_paths.extend(RE_UNIX_PATH.findall(text))

    if not found_paths:
        return text, {}

    # Вычисление родительских директорий
    dir_counter = Counter()
    for p in found_paths:
        # Нормализуем слэши для группировки
        p_clean = p.rstrip('\\/')
        parts = re.split(r'[\\/]', p_clean)
        
        # Если путь достаточно глубокий, строим иерархию префиксов
        if len(parts) >= 3:
            sep = '\\' if '\\' in p else '/'
            # Проверяем возможные корневые пути разной длины
            for i in range(2, len(parts)):
                prefix = sep.join(parts[:i])
                if len(prefix) >= 10:  # Минимальная длина корня
                    dir_counter[prefix] += 1

    # Порог для превращения пути в символическую ссылку
    min_repeats = 2 if mode in ['max', 'brutal'] else 3
    profitable_dirs = [
        (d, count, len(d) * count - (len(d) + 15)) 
        for d, count in dir_counter.items() 
        if count >= min_repeats
    ]

    # Фильтруем те, которые приносят реальную экономию
    profitable_dirs = [item for item in profitable_dirs if item[2] > 20]
    profitable_dirs.sort(key=lambda x: (len(x[0]), x[1]), reverse=True)

    if not profitable_dirs:
        return text, {}

    # Назначаем виртуальные симлинки
    symlink_map = {}
    used_prefixes = []

    for d, count, _ in profitable_dirs:
        # Проверяем, не поглощен ли путь более длинным уже добавленным
        if any(d in p for p in used_prefixes):
            continue
        tag = f"@SYM{len(symlink_map)}@"
        symlink_map[tag] = d
        used_prefixes.append(d)
        if len(symlink_map) >= (40 if mode == 'brutal' else 20):
            break

    # Сортируем пути от самых длинных к коротким перед заменой
    sorted_syms = sorted(symlink_map.items(), key=lambda x: len(x[1]), reverse=True)
    
    replaced_text = text
    for tag, full_path in sorted_syms:
        # Экранируем спецсимволы и заменяем вхождения
        esc = re.escape(full_path)
        replaced_text = re.sub(esc, tag, replaced_text)

    logger.debug(f"[+] Создано {len(symlink_map)} символических ссылок для путей.")
    return replaced_text, symlink_map

# --- Параллельный анализ кандидатов на CPU (Worker) ---
def _extract_candidates_worker(chunk: str) -> Counter:
    """Собирает URL, идентификаторы переменных, частые фразы."""
    counts = Counter()

    # Ссылки URL
    for u in re.findall(r'https?://[^\s()<>"\']+', chunk):
        if len(u) >= 15:
            counts[u] += 1

    # Составные имена переменных и пути без дисков (camelCase, snake_case, kebab-case)
    for ident in re.findall(r'\b[a-zA-Z0-9_]{3,}(?:[_\-\.\/][a-zA-Z0-9_]{3,})+\b', chunk):
        counts[ident] += 1

    # Длинные слова (от 8 символов)
    for w in re.findall(r'\b[a-zA-Zа-яА-ЯёЁ0-9_-]{8,}\b', chunk):
        counts[w] += 1

    # Устойчивые фразы из 2-3 слов
    for p2 in re.findall(r'\b[a-zA-Zа-яА-ЯёЁ]{4,}\s+[a-zA-Zа-яА-ЯёЁ]{4,}\b', chunk):
        counts[p2] += 1
    for p3 in re.findall(r'\b[a-zA-Zа-яА-ЯёЁ]{3,}\s+[a-zA-Zа-яА-ЯёЁ]{3,}\s+[a-zA-Zа-яА-ЯёЁ]{3,}\b', chunk):
        counts[p3] += 1

    return counts

# --- Модуль умного сжатия словаря n-грамм ---
def build_universal_dictionary(text: str, mode: str, logger: logging.Logger, max_workers: int = None) -> tuple[str, dict]:
    """Параллельно находит и сжимает повторяющиеся токены."""
    if len(text) < 1500:
        return text, {}

    cores = max_workers or os.cpu_count() or 4
    chunk_size = len(text) // cores
    chunks = []
    start = 0

    for i in range(cores):
        if i == cores - 1:
            chunks.append(text[start:])
        else:
            end = text.rfind('\n', start, start + chunk_size + 2000)
            if end == -1 or end <= start:
                end = start + chunk_size
            chunks.append(text[start:end])
            start = end

    logger.debug(f"Запуск CPU n-грамм анализа: {len(chunks)} потоков на {cores} ядрах...")
    t0 = time.time()

    total_counts = Counter()
    with concurrent.futures.ProcessPoolExecutor(max_workers=cores) as executor:
        for chunk_counts in executor.map(_extract_candidates_worker, chunks):
            total_counts.update(chunk_counts)

    logger.debug(f"CPU-анализ выполнен за {time.time() - t0:.2f} сек. Найдено кандидатов: {len(total_counts)}")

    thresholds = {
        "high": {"min_count": 3, "min_profit": 80, "max_entries": 40},
        "max": {"min_count": 2, "min_profit": 45, "max_entries": 90},
        "brutal": {"min_count": 2, "min_profit": 20, "max_entries": 180}
    }
    cfg = thresholds.get(mode, thresholds["max"])

    profitable_candidates = []
    for phrase, count in total_counts.items():
        if count < cfg["min_count"]:
            continue
        p_len = len(phrase)
        tag_len = 3  # $W0
        overhead = p_len + tag_len + 3
        savings = count * (p_len - tag_len)
        net_profit = savings - overhead

        if net_profit >= cfg["min_profit"]:
            profitable_candidates.append((net_profit, phrase, count))

    profitable_candidates.sort(key=lambda x: x[0], reverse=True)
    profitable_candidates = profitable_candidates[:cfg["max_entries"]]

    if not profitable_candidates:
        return text, {}

    token_dict = {}
    for idx, (_, phrase, _) in enumerate(profitable_candidates):
        tag = f"$W{idx}"
        token_dict[phrase] = tag

    sorted_phrases = sorted(token_dict.keys(), key=len, reverse=True)

    def make_boundary_regex(phr: str) -> str:
        esc = re.escape(phr)
        prefix = r'(?<!\w)' if re.match(r'^\w', phr) else r'(?<!\S)'
        suffix = r'(?!\w)' if re.match(r'.*\w$', phr) else r'(?!\S)'
        return f"{prefix}{esc}{suffix}"

    master_pattern = re.compile('|'.join(f"(?:{make_boundary_regex(p)})" for p in sorted_phrases))
    compressed_text = master_pattern.sub(lambda m: token_dict[m.group(0)], text)

    return compressed_text, {v: k for k, v in token_dict.items()}

# --- Модули безопасной очистки синтаксиса ---

def clean_code_safely(code: str, mode: str, ext: str) -> str:
    """
    Безопасно удаляет комментарии без повреждения строковых литералов
    (URL-адреса, hex-цвета, регулярки внутри строк остаются целыми).
    """
    if ext == '.py':
        # Безопасное удаление комментариев Python с защитой строк в кавычках
        pattern = r'("""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')|(#.*)'
        def py_sub(m):
            return "" if m.group(2) else m.group(1)
        code = re.sub(pattern, py_sub, code)
    else:
        # C-style комментарии (JS, TS, C++, Go, Java, Rust и т.д.)
        pattern = r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`)|(/\*[\s\S]*?\*/|//.*)'
        def c_sub(m):
            return "" if m.group(2) else m.group(1)
        code = re.sub(pattern, c_sub, code)

    lines = code.splitlines()
    processed = []
    for line in lines:
        stripped = line.rstrip()
        if not stripped:
            continue
        if ext == '.py':
            indent = len(line) - len(line.lstrip(' '))
            new_indent = ' ' * (indent // 2) if mode in ['max', 'brutal'] else ' ' * indent
            processed.append(new_indent + stripped.lstrip(' '))
        else:
            processed.append(stripped.strip() if mode == 'brutal' else stripped)

    return "\n".join(processed)

def clean_chat_structure(text: str, mode: str) -> str:
    """Универсальная очистка логов бесед и чатов."""
    text = text.replace(r'\_', '_').replace('\r\n', '\n')
    lines = text.splitlines()

    re_msg_header = re.compile(r'^\s*>?\s*\*{0,2}(.*?)\*{0,2}\s+·\s+`?(\d{2}:\d{2})`?')
    author_counts = Counter()
    for line in lines:
        m = re_msg_header.match(line)
        if m:
            author = m.group(1).replace('*', '').strip()
            if author:
                author_counts[author] += 1

    user_to_id = {author: f"U{idx}" for idx, (author, _) in enumerate(author_counts.most_common())}
    id_to_user = {v: k for k, v in user_to_id.items()}

    re_date = re.compile(r'^###\s+(\d+\s+[а-яА-Яa-zA-Z0-9]+)')
    re_reply = re.compile(r'^\s*>?\s*\*?↩\s*(.*?):')
    re_reactions = re.compile(r'^\s*>?\s*\*?[👁❤👍👎🔥💋💩🦄🍓🍌🌭💯⭐🫡🙏🎉👏]+.*')

    media_map = [
        (re.compile(r'\*?\[(\d+)\s+фото\]\*?'), r'$\1P'),
        (re.compile(r'\*?\[(\d+)\s+видео\]\*?'), r'$\1V'),
        (re.compile(r'\*?\[фото\]\*?'), r'$P'),
        (re.compile(r'\*?\[видео\]\*?'), r'$V'),
        (re.compile(r'\*?\[стикер\]\*?'), r'$S'),
        (re.compile(r'\*?\[голосовое сообщение\]\*?'), r'$A'),
        (re.compile(r'\*?\[документ\]\*?'), r'$D'),
    ]

    events = []
    current_msg = None

    for line in lines:
        clean = line.strip()
        if not clean or clean in ['---', '>', '>>'] or re_reactions.match(clean):
            continue

        d_match = re_date.match(clean)
        if d_match:
            if current_msg:
                events.append(current_msg)
                current_msg = None
            events.append({"type": "date", "val": d_match.group(1)})
            continue

        m_head = re_msg_header.match(clean)
        if m_head:
            if current_msg:
                events.append(current_msg)
            raw_author = m_head.group(1).replace('*', '').strip()
            current_msg = {
                "type": "msg",
                "time": m_head.group(2),
                "sender": user_to_id.get(raw_author, raw_author),
                "target": None,
                "text": []
            }
            continue

        m_rep = re_reply.match(clean)
        if m_rep and current_msg:
            raw_target = m_rep.group(1).replace('*', '').strip()
            current_msg["target"] = user_to_id.get(raw_target, raw_target)
            continue

        for pat, repl in media_map:
            clean = pat.sub(repl, clean)

        if current_msg:
            current_msg["text"].append(clean)

    if current_msg:
        events.append(current_msg)

    formatted = []
    prev_msg = None

    for ev in events:
        if ev["type"] == "date":
            formatted.append(f"\n#{ev['val']}")
            prev_msg = None
            continue

        txt = " ".join(ev["text"]).strip()
        if not txt:
            continue

        if mode == 'brutal':
            txt = re.sub(r'[\U00010000-\U0010ffff]', '', txt)

        if prev_msg and prev_msg["sender"] == ev["sender"] and prev_msg["target"] == ev["target"]:
            formatted[-1] += f" // {txt}"
        else:
            tgt = f">{ev['target']}" if ev['target'] else ""
            if mode == 'brutal':
                formatted.append(f"{ev['sender']}{tgt}: {txt}")
            else:
                formatted.append(f"{ev['time']} {ev['sender']}{tgt}: {txt}")
            prev_msg = ev

    header = "[УЧАСТНИКИ]: " + " ".join([f"{u}={name}" for u, name in id_to_user.items()]) + "\n" if id_to_user else ""
    return header + "\n".join(formatted)

def clean_text_structure(text: str, mode: str) -> str:
    """Универсальная нормализация текстовых данных."""
    text = text.replace('\r\n', '\n')
    text = re.sub(r'[\u200b\u200c\u200d\uFEFF]', '', text)
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'^\s*[-=_*~]{3,}\s*$', '', text, flags=re.MULTILINE)

    if mode in ['max', 'brutal']:
        text = re.sub(r'\*{1,3}(.*?)\*{1,3}', r'\1', text)
        text = re.sub(r'_{1,3}(.*?)_{1,3}', r'\1', text)
        text = re.sub(r'^#{1,6}\s*', '', text, flags=re.MULTILINE)

    if mode == 'brutal':
        text = re.sub(r'[\U00010000-\U0010ffff]', '', text)
        text = re.sub(r'\n+', '\n', text)
    else:
        text = re.sub(r'\n{3,}', '\n\n', text)

    return text.strip()

def detect_file_type(content: str, ext: str) -> str:
    ext = ext.lower()
    if ext in ['.py', '.js', '.ts', '.jsx', '.tsx', '.cpp', '.c', '.cs', '.java', '.go', '.rs', '.php', '.html', '.css', '.sql']:
        return 'code'
    if ext in ['.json']:
        return 'json'
    chat_patterns = [r'\d{2}:\d{2}', r'###\s+\d+\s+[а-яА-Яa-zA-Z]+', r'\[(фото|видео|стикер|голосовое сообщение)\]']
    matches = sum(1 for p in chat_patterns if re.search(p, content[:3000]))
    return 'chat' if matches >= 2 else 'text'


# --- Главная точка входа ---
def main():
    parser = argparse.ArgumentParser(
        description="LLM Context Compressor — Сжатие контекста, умные симлинки путей и код-клинер."
    )
    parser.add_argument("target", nargs="?", help="Путь к файлу или папке (например, C:\\Users\\User\\Music)")
    parser.add_argument("-m", "--mode", choices=["high", "max", "brutal"], default="max", help="Уровень компрессии")
    parser.add_argument("-t", "--type", choices=["auto", "chat", "code", "json", "text"], default="auto")
    parser.add_argument("-o", "--output", help="Кастомный путь сохранения")
    parser.add_argument("--workers", type=int, default=None, help="Количество ядер CPU")
    parser.add_argument("--no-clip", action="store_true", help="Не копировать результат в буфер обмена")
    parser.add_argument("--no-log-cleanup", action="store_true", help="Отключить автоудаление старых логов")

    args = parser.parse_args()
    logger = setup_logging(enable_cleanup=not args.no_log_cleanup)

    logger.info("=" * 60)
    logger.info(">>> СТАРТ СЕССИИ КОМПРЕССИИ ДЛЯ LLM")

    # 1. Разрешение целевого пути
    target_raw = args.target
    if not target_raw:
        for cand in ["input.markdown", "input.md", "input.txt"]:
            if os.path.exists(cand):
                target_raw = cand
                break
        if not target_raw:
            for f in os.listdir("."):
                if (f.endswith(".md") or f.endswith(".txt")) and "_compressed" not in f:
                    target_raw = f
                    break

    if not target_raw:
        logger.error("[!] Целевой файл или папка не указаны.")
        parser.print_help()
        sys.exit(1)

    try:
        target_path = normalize_fs_path(target_raw)
        content, base_name, ext = read_input_target(target_path, logger)
    except Exception as e:
        logger.error(f"[!] Ошибка открытия целевого объекта: {e}")
        sys.exit(1)

    orig_bytes = len(content.encode("utf-8"))
    logger.info(f"Объект обработки: {target_path}")
    logger.info(f"Размер оригинала: {orig_bytes / 1024:.2f} КБ (~{int(orig_bytes / 2.7)} токенов)")

    # 2. Выходной файл
    out_ext = ext if ext else ".txt"
    if args.output:
        output_file = str(normalize_fs_path(args.output))
    else:
        out_filename = f"{base_name}_compressed-{args.mode}{out_ext}"
        output_file = os.path.join(COMPRESSED_DIR, out_filename)

    # 3. Шаг 1: Превращение системных путей в виртуальные символические ссылки
    content_aliased, symlink_map = extract_and_alias_paths(content, args.mode, logger)

    # 4. Шаг 2: Структурная очистка
    ctype = args.type
    if ctype == "auto":
        ctype = detect_file_type(content_aliased, ext)
    logger.info(f"Тип содержимого: {ctype.upper()} | Режим: {args.mode.upper()}")

    if ctype == "chat":
        cleaned_text = clean_chat_structure(content_aliased, args.mode)
    elif ctype == "code":
        cleaned_text = clean_code_safely(content_aliased, args.mode, ext)
    elif ctype == "json":
        try:
            data = json.loads(content_aliased)
            cleaned_text = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
        except Exception:
            cleaned_text = clean_text_structure(content_aliased, args.mode)
    else:
        cleaned_text = clean_text_structure(content_aliased, args.mode)

    # 5. Шаг 3: Универсальное сжатие n-грамм на CPU
    logger.info("[*] Многопроцессорный n-грамм анализ текста...")
    compressed_body, vocab_dict = build_universal_dictionary(
        cleaned_text,
        args.mode,
        logger,
        max_workers=args.workers
    )

    # 6. Формирование шапки
    now_dt = datetime.now().strftime("%H:%M:%S %d.%m.%Y")
    header_parts = [
        f"=== [ДАТА КОМПРЕССИИ: {now_dt}] ===",
        "// ИНСТРУКЦИЯ ДЛЯ НЕЙРОСЕТИ: Раскрывай контекст по словарям подстановок и символических ссылок."
    ]

    if symlink_map:
        header_parts.append("[СИМВОЛИЧЕСКИЕ ПУТИ / PATH SYMLINKS]:")
        for sym, full_path in symlink_map.items():
            header_parts.append(f"{sym} => {full_path}")

    if vocab_dict:
        header_parts.append("[СЛОВАРЬ ПОДСТАНОВОК]: " + " ".join([f"{k}={v}" for k, v in vocab_dict.items()]))

    header_parts.append("=== [ТЕКСТ КОНТЕКСТА] ===\n")
    final_output = "\n".join(header_parts) + compressed_body

    # 7. Сохранение
    with open(output_file, "w", encoding="utf-8") as f:
        f.write(final_output)

    new_bytes = len(final_output.encode("utf-8"))
    ratio = orig_bytes / max(new_bytes, 1)

    logger.info("-" * 40)
    logger.info(f"УСПЕШНО СОХРАНЕНО: {output_file}")
    logger.info(f"Новый размер:     {new_bytes / 1024:.2f} КБ (~{int(new_bytes / 2.7)} токенов)")
    logger.info(f"Эффективность:    в {ratio:.2f} раз(а) компактнее")
    logger.info("-" * 40)

    # 8. Копирование в буфер обмена
    if not args.no_clip:
        copy_file_to_clipboard(output_file, logger)

    logger.info(">>> СЕССИЯ УСПЕШНО ЗАВЕРШЕНА\n")


if __name__ == "__main__":
    main()