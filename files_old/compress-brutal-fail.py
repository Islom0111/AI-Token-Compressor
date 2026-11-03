#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Универсальный компрессор текстовых данных для LLM (Gemini, Claude, GPT)
с параллельным анализом на CPU, логированием и умным словарём n-грамм.
"""

import sys
import os
import re
import json
import time
import logging
import argparse
import subprocess
from datetime import datetime
from collections import Counter
import concurrent.futures

# --- Определение базовых директорий скрипта ---
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
COMPRESSED_DIR = os.path.join(SCRIPT_DIR, "compressed_files")
LOGS_DIR = os.path.join(SCRIPT_DIR, "logs")

os.makedirs(COMPRESSED_DIR, exist_ok=True)
os.makedirs(LOGS_DIR, exist_ok=True)

# --- Инициализация логирования и ротации ---
def setup_logging(enable_cleanup: bool = True):
    today_str = datetime.now().strftime("%Y-%m-%d")
    log_file = os.path.join(LOGS_DIR, f"compress_{today_str}.log")

    logger = logging.getLogger("LLM_Compressor")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    # Запись в файл
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh_formatter = logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    fh.setFormatter(fh_formatter)
    logger.addHandler(fh)

    # Вывод в консоль
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch_formatter = logging.Formatter("%(message)s")
    ch.setFormatter(ch_formatter)
    logger.addHandler(ch)

    if enable_cleanup:
        cleanup_old_logs(logger, max_days=90)

    return logger

def cleanup_old_logs(logger: logging.Logger, max_days: int = 90):
    """Удаляет логи старше указанного количества дней (по умолчанию 3 месяца / 90 дней)."""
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
                        logger.debug(f"Удален устаревший лог-файл: {fname}")
                    except Exception as e:
                        logger.warning(f"Не удалось удалить файл лога {fname}: {e}")
        if deleted_count > 0:
            logger.info(f"[*] Ротация логов: удалено {deleted_count} файлов старше {max_days} дней.")
    except Exception as e:
        logger.warning(f"Ошибка при проверке старых логов: {e}")

# --- Работа с буфером обмена Windows ---
def copy_file_to_clipboard(file_path: str, logger: logging.Logger) -> bool:
    """Копирует файл в буфер обмена Windows как HDROP объект для мгновенной вставки через Ctrl+V."""
    abs_path = os.path.abspath(file_path).replace("'", "''")
    cmd = f"powershell -NoProfile -Command \"Set-Clipboard -Path '{abs_path}'\""
    try:
        subprocess.run(cmd, shell=True, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        logger.info("[+] Файл скопирован в буфер обмена как файл (готов к Ctrl+V в AI Studio / чат).")
        return True
    except Exception as e:
        logger.error(f"[!] Ошибка копирования в буфер обмена: {e}")
        return False

# --- Параллельный анализ кандидатов на CPU (Worker) ---
def _extract_candidates_worker(chunk: str) -> Counter:
    """
    Запускается в отдельных процессах на каждом ядре CPU.
    Собирает длинные слова, частые устойчивые словосочетания и ссылки.
    """
    counts = Counter()
    
    # 1. Ссылки длиной от 20 символов
    urls = re.findall(r'https?://[^\s()<>"]+', chunk)
    for u in urls:
        if len(u) >= 20:
            counts[u] += 1

    # 2. Длинные слова (от 7 символов, кириллица/латиница)
    words = re.findall(r'\b[a-zA-Zа-яА-ЯёЁ0-9_-]{7,}\b', chunk)
    for w in words:
        counts[w] += 1

    # 3. Устойчивые фразы из 2 слов
    p2 = re.findall(r'\b[a-zA-Zа-яА-ЯёЁ]{4,}\s+[a-zA-Zа-яА-ЯёЁ]{4,}\b', chunk)
    for p in p2:
        counts[p] += 1

    # 4. Устойчивые фразы из 3 слов
    p3 = re.findall(r'\b[a-zA-Zа-яА-ЯёЁ]{3,}\s+[a-zA-Zа-яА-ЯёЁ]{3,}\s+[a-zA-Zа-яА-ЯёЁ]{3,}\b', chunk)
    for p in p3:
        counts[p] += 1

    return counts

# --- Модуль умного сжатия словаря (Smart Vocabulary Induction) ---
def build_universal_dictionary(text: str, mode: str, logger: logging.Logger, max_workers: int = None) -> tuple[str, dict]:
    """
    Параллельно обдумывает текст на всех ядрах CPU, высчитывает математическую
    выгоду (Net Token Benefit) и заменяет только эффективные повторы.
    """
    if len(text) < 1500:
        return text, {}

    cores = max_workers or os.cpu_count() or 4
    chunk_size = len(text) // cores
    chunks = []
    start = 0

    # Разделение текста по границам строк, чтобы не разрезать фразы посередине
    for i in range(cores):
        if i == cores - 1:
            chunks.append(text[start:])
        else:
            end = text.rfind('\n', start, start + chunk_size + 2000)
            if end == -1 or end <= start:
                end = start + chunk_size
            chunks.append(text[start:end])
            start = end

    logger.debug(f"Запуск CPU-анализа: {len(chunks)} чанков на {cores} ядрах...")
    t0 = time.time()

    total_counts = Counter()
    with concurrent.futures.ProcessPoolExecutor(max_workers=cores) as executor:
        for chunk_counts in executor.map(_extract_candidates_worker, chunks):
            total_counts.update(chunk_counts)

    logger.debug(f"CPU-анализ завершен за {time.time() - t0:.2f} сек. Кандидатов: {len(total_counts)}")

    # Пороги выгоды в зависимости от режима
    thresholds = {
        "high": {"min_count": 3, "min_profit": 80, "max_entries": 35},
        "max": {"min_count": 2, "min_profit": 50, "max_entries": 80},
        "brutal": {"min_count": 2, "min_profit": 25, "max_entries": 160}
    }
    cfg = thresholds.get(mode, thresholds["max"])

    # Оценка математической выгоды:
    # Замена экономит: count * (len(фразы) - len(тега))
    # Но тратит место в заголовке словаря: len(тег) + len(фразы) + 3
    profitable_candidates = []
    for phrase, count in total_counts.items():
        if count < cfg["min_count"]:
            continue
        p_len = len(phrase)
        tag_len = 3  # например, $W1
        overhead = p_len + tag_len + 3
        savings = count * (p_len - tag_len)
        net_profit = savings - overhead

        if net_profit >= cfg["min_profit"]:
            profitable_candidates.append((net_profit, phrase, count))

    # Сортировка по наибольшей чистой выгоде
    profitable_candidates.sort(key=lambda x: x[0], reverse=True)
    profitable_candidates = profitable_candidates[:cfg["max_entries"]]

    if not profitable_candidates:
        return text, {}

    # Назначаем короткие теги
    token_dict = {}
    for idx, (_, phrase, _) in enumerate(profitable_candidates):
        tag = f"$W{idx}"
        token_dict[phrase] = tag

    # Замена в тексте: сначала заменяются самые длинные фразы, чтобы исключить конфликты
    sorted_phrases = sorted(token_dict.keys(), key=len, reverse=True)

    def make_regex_safe(phr: str) -> str:
        esc = re.escape(phr)
        # Если фраза начинается/заканчивается словом — ставим \b, иначе границы пробела
        prefix = r'\b' if re.match(r'^\w', phr) else r'(?<!\S)'
        suffix = r'\b' if re.match(r'.*\w$', phr) else r'(?!\S)'
        return f"{prefix}{esc}{suffix}"

    master_pattern = re.compile('|'.join(f"(?:{make_regex_safe(p)})" for p in sorted_phrases))
    compressed_text = master_pattern.sub(lambda m: token_dict[m.group(0)], text)

    logger.debug(f"Создан словарь из {len(token_dict)} элементов, сэкономлено ~{sum(x[0] for x in profitable_candidates)} символов.")
    return compressed_text, {v: k for k, v in token_dict.items()}


# --- Модули структурной обработки ---

def detect_file_type(content: str, ext: str) -> str:
    ext = ext.lower()
    if ext in ['.py', '.js', '.ts', '.jsx', '.tsx', '.cpp', '.c', '.cs', '.java', '.go', '.rs', '.php', '.html', '.css', '.sql']:
        return 'code'
    if ext in ['.json']:
        return 'json'
    
    chat_patterns = [
        r'\d{2}:\d{2}',
        r'###\s+\d+\s+[а-яА-Яa-zA-Z]+',
        r'\[(фото|видео|стикер|голосовое сообщение)\]',
        r'>\s*💬\s*\*\*Обсуждение'
    ]
    matches = sum(1 for p in chat_patterns if re.search(p, content[:3000]))
    return 'chat' if matches >= 2 else 'text'

def clean_chat_structure(text: str, mode: str) -> str:
    """Удаляет мусор логов, нормализует авторов до U0, U1..."""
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
    skip_discussion = False

    for line in lines:
        clean = line.strip()
        if not clean or clean in ['---', '>', '>>'] or re_reactions.match(clean):
            continue
        if clean.startswith('> **Экспорт текста') or clean.startswith('> Тип: Канал'):
            continue

        d_match = re_date.match(clean)
        if d_match:
            if current_msg:
                events.append(current_msg)
                current_msg = None
            events.append({"type": "date", "val": d_match.group(1)})
            continue

        if '💬 **Обсуждение' in clean:
            skip_discussion = True
            continue

        if clean.startswith('>'):
            clean = re.sub(r'^>\s*', '', clean).strip()

        if skip_discussion:
            if '↩' in clean or (clean.startswith('**') and '·' in clean):
                skip_discussion = False
            else:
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
            txt = re.sub(r'[\U00010000-\U0010ffff]', '', txt)  # Вырезать все тяжелые эмодзи

        can_merge = (
            prev_msg and 
            prev_msg["sender"] == ev["sender"] and 
            prev_msg["target"] == ev["target"]
        )

        if can_merge:
            formatted[-1] += f" // {txt}"
        else:
            tgt = f">{ev['target']}" if ev['target'] else ""
            if mode == 'brutal':
                formatted.append(f"{ev['sender']}{tgt}: {txt}")
            else:
                formatted.append(f"{ev['time']} {ev['sender']}{tgt}: {txt}")
            prev_msg = ev

    body = "\n".join(formatted)
    header = "[УЧАСТНИКИ]: " + " ".join([f"{u}={name}" for u, name in id_to_user.items()]) + "\n"
    return header + body

def clean_code_structure(code: str, mode: str, ext: str) -> str:
    """Удаляет комментарии и уменьшает отступы кода для экономии токенов."""
    if ext == '.py':
        code = re.sub(r'#.*', '', code)
        if mode in ['max', 'brutal']:
            code = re.sub(r'""".*?"""', '', code, flags=re.DOTALL)
            code = re.sub(r"'''.*?'''", '', code, flags=re.DOTALL)
    else:
        code = re.sub(r'//.*', '', code)
        code = re.sub(r'/\*.*?\*/', '', code, flags=re.DOTALL)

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

    return ("\n" if mode != 'brutal' or ext == '.py' else "").join(processed)

def clean_text_structure(text: str, mode: str) -> str:
    """Нормализует пробелы, Markdown и пустые строки."""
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


# --- Главная точка входа ---
def main():
    parser = argparse.ArgumentParser(
        description="LLM Context Compressor — Универсальное параллельное сжатие для ИИ"
    )
    parser.add_argument("file", nargs="?", help="Путь к исходному файлу")
    parser.add_argument("-m", "--mode", choices=["high", "max", "brutal"], default="max", help="Уровень сжатия")
    parser.add_argument("-t", "--type", choices=["auto", "chat", "code", "json", "text"], default="auto")
    parser.add_argument("-o", "--output", help="Кастомный путь сохранения (по умолчанию папка compressed_files)")
    parser.add_argument("--workers", type=int, default=None, help="Количество ядер CPU (по умолчанию все)")
    parser.add_argument("--no-clip", action="store_true", help="Не копировать результат в буфер обмена")
    parser.add_argument("--no-log-cleanup", action="store_true", help="Отключить автоудаление логов старше 3 месяцев")

    args = parser.parse_args()
    logger = setup_logging(enable_cleanup=not args.no_log_cleanup)

    logger.info("=" * 60)
    logger.info(">>> СТАРТ СЕССИИ КОМПРЕССИИ ДЛЯ LLM")

    # 1. Поиск исходного файла
    input_file = args.file
    if not input_file:
        for cand in ["input.markdown", "input.md", "input.txt"]:
            if os.path.exists(cand):
                input_file = cand
                break
        if not input_file:
            for f in os.listdir("."):
                if (f.endswith(".md") or f.endswith(".txt") or f.endswith(".markdown")) and "_compressed" not in f:
                    input_file = f
                    break

    if not input_file or not os.path.exists(input_file):
        logger.error("[!] Файл для обработки не найден.")
        parser.print_help()
        sys.exit(1)

    abs_input_file = os.path.abspath(input_file)
    logger.info(f"Входной файл: {abs_input_file}")

    with open(abs_input_file, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()

    orig_bytes = len(content.encode("utf-8"))
    logger.info(f"Размер оригинала: {orig_bytes / 1024:.2f} КБ (~{int(orig_bytes / 2.7)} токенов)")

    # 2. Определение формата выходного файла и сохранение в compressed_files скрипта
    _, base_name = os.path.split(abs_input_file)
    stem, ext = os.path.splitext(base_name)
    out_ext = ext if ext else ".txt"

    if args.output:
        output_file = os.path.abspath(args.output)
    else:
        out_filename = f"{stem}_compressed-{args.mode}{out_ext}"
        output_file = os.path.join(COMPRESSED_DIR, out_filename)

    # 3. Шаг 1: Структурная очистка в зависимости от типа
    ctype = args.type
    if ctype == "auto":
        ctype = detect_file_type(content, ext)
    logger.info(f"Тип содержимого: {ctype.upper()} | Режим: {args.mode.upper()}")

    if ctype == "chat":
        cleaned_text = clean_chat_structure(content, args.mode)
    elif ctype == "code":
        cleaned_text = clean_code_structure(content, args.mode, ext)
    elif ctype == "json":
        try:
            data = json.loads(content)
            cleaned_text = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
        except Exception:
            cleaned_text = clean_text_structure(content, args.mode)
    else:
        cleaned_text = clean_text_structure(content, args.mode)

    # 4. Шаг 2: Универсальное сжатие n-грамм на CPU
    logger.info("[*] Запуск многопроцессорного анализа повторяющихся длинных фраз/слов...")
    compressed_body, vocab_dict = build_universal_dictionary(
        cleaned_text, 
        args.mode, 
        logger, 
        max_workers=args.workers
    )

    # 5. Формирование заголовка с точной датой и словарем
    # Точная дата компрессии: часы, минуты, секунды, день, месяц, год
    now_dt = datetime.now().strftime("%H:%M:%S %d.%m.%Y")
    
    header_parts = [
        f"=== [ДАТА КОМПРЕССИИ: {now_dt}] ===",
        "// ИНСТРУКЦИЯ ДЛЯ НЕЙРОСЕТИ: Это максимально сжатый контекст. Раскрывай теги по словарю ниже."
    ]

    if vocab_dict:
        header_parts.append("[СЛОВАРЬ ПОДСТАНОВОК]: " + " ".join([f"{k}={v}" for k, v in vocab_dict.items()]))
    
    header_parts.append("=== [ТЕКСТ] ===\n")
    final_output = "\n".join(header_parts) + compressed_body

    # 6. Сохранение файла
    with open(output_file, "w", encoding="utf-8") as f:
        f.write(final_output)

    new_bytes = len(final_output.encode("utf-8"))
    ratio = orig_bytes / max(new_bytes, 1)

    logger.info("-" * 40)
    logger.info(f"УСПЕШНО СОХРАНЕНО: {output_file}")
    logger.info(f"Новый размер:     {new_bytes / 1024:.2f} КБ (~{int(new_bytes / 2.7)} токенов)")
    logger.info(f"Эффективность:    в {ratio:.2f} раз(а) компактнее")
    logger.info("-" * 40)

    # 7. Копирование в буфер обмена как файла
    if not args.no_clip:
        copy_file_to_clipboard(output_file, logger)

    logger.info(">>> СЕССИЯ УСПЕШНО ЗАВЕРШЕНА\n")


if __name__ == "__main__":
    main()