#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Token Density Compressor for LLMs (Optimized for Gemini / OpenAI tokenizers)
"""

import sys
import os
import re
import json
import argparse
import subprocess
from collections import Counter

# --- Утилиты буфера обмена Windows (Копирование файла как объекта) ---
def copy_file_to_clipboard(file_path: str):
    """
    Копирует файл в буфер обмена Windows как HDROP (файл),
    чтобы в AI Studio или Проводнике сработал Ctrl+V как прикрепление файла.
    """
    abs_path = os.path.abspath(file_path).replace("'", "''")
    cmd = f"powershell -NoProfile -Command \"Set-Clipboard -Path '{abs_path}'\""
    try:
        subprocess.run(cmd, shell=True, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception as e:
        print(f"[!] Не удалось скопировать файл в буфер обмена: {e}")
        return False

# --- Определение типа контента ---
def detect_file_type(content: str, ext: str) -> str:
    ext = ext.lower()
    if ext in ['.py', '.js', '.ts', '.jsx', '.tsx', '.cpp', '.c', '.cs', '.java', '.go', '.rs', '.php', '.html', '.css', '.sql']:
        return 'code'
    if ext in ['.json']:
        return 'json'
    
    # Эвристика детекции логов чата / каналов
    chat_patterns = [
        r'\d{2}:\d{2}',
        r'###\s+\d+\s+[а-яА-Яa-zA-Z]+',
        r'\[(фото|видео|стикер|голосовое сообщение)\]',
        r'>\s*💬\s*\*\*Обсуждение'
    ]
    matches = sum(1 for p in chat_patterns if re.search(p, content[:3000]))
    if matches >= 2:
        return 'chat'
    
    return 'text'

# --- Модули сжатия ---

def compress_chat(text: str, mode: str) -> str:
    """Сжатие экспортов чатов/каналов с максимальной плотностью токенов."""
    # Нормализация
    text = text.replace(r'\_', '_').replace('\r\n', '\n')
    lines = text.splitlines()

    # Сбор участников
    re_msg_header = re.compile(r'^\s*>?\s*\*{0,2}(.*?)\*{0,2}\s+·\s+`?(\d{2}:\d{2})`?')
    author_counts = Counter()
    for line in lines:
        m = re_msg_header.match(line)
        if m:
            author = m.group(1).replace('*', '').strip()
            if author:
                author_counts[author] += 1

    # Назначаем короткие токены (U0, U1, ...)
    user_to_id = {}
    id_to_user = {}
    for idx, (author, _) in enumerate(author_counts.most_common()):
        uid = f"U{idx}"
        user_to_id[author] = uid
        id_to_user[uid] = author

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
        if not clean or clean in ['---', '>', '>>']:
            continue
        if clean.startswith('> **Экспорт текста') or clean.startswith('> Тип: Канал'):
            continue
        if re_reactions.match(clean):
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
            time_str = m_head.group(2)
            current_msg = {
                "type": "msg",
                "time": time_str,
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

    # Форматирование и объединение сообщений подряд
    formatted = []
    prev_msg = None

    def to_min(t):
        try:
            h, m = map(int, t.split(':'))
            return h * 60 + m
        except:
            return 0

    for ev in events:
        if ev["type"] == "date":
            formatted.append(f"\n#{ev['val']}")
            prev_msg = None
            continue

        txt = " ".join(ev["text"]).strip()
        if not txt:
            continue

        # В режиме brutal удаляем декоративные ссылки и эмодзи
        if mode == 'brutal':
            txt = re.sub(r'[\U00010000-\U0010ffff]', '', txt) # Вырезать все 4-байтовые эмодзи

        can_merge = False
        if prev_msg and prev_msg["sender"] == ev["sender"] and prev_msg["target"] == ev["target"]:
            delta = to_min(ev["time"]) - to_min(prev_msg["last_time"])
            if 0 <= delta <= (5 if mode != 'brutal' else 15):
                can_merge = True

        if can_merge:
            formatted[-1] += f" // {txt}"
            prev_msg["last_time"] = ev["time"]
        else:
            tgt = f">{ev['target']}" if ev['target'] else ""
            if mode == 'brutal':
                # В brutal вырезаем даже таймстемпы внутри дня (модели важен порядок и автор)
                formatted.append(f"{ev['sender']}{tgt}:{txt}")
            else:
                formatted.append(f"{ev['time']} {ev['sender']}{tgt}: {txt}")
            ev["last_time"] = ev["time"]
            prev_msg = ev

    body = "\n".join(formatted)

    # Поиск повторяющихся URL для создания сжатого словаря ссылок
    links = re.findall(r'https?://[^\s()<>]+', body)
    link_counts = Counter(links)
    link_dict = {}
    l_idx = 0
    for link, cnt in link_counts.most_common():
        if cnt >= 2 and len(link) > 25:
            tag = f"$L{l_idx}"
            link_dict[tag] = link
            body = body.replace(link, tag)
            l_idx += 1

    # Заголовок словаря
    header = "[META]\n"
    header += "Users: " + " ".join([f"{u}={name}" for u, name in id_to_user.items()]) + "\n"
    if link_dict:
        header += "Links: " + " ".join([f"{t}={u}" for t, u in link_dict.items()]) + "\n"
    header += "Format: SENDER>REPLY_TO: TEXT. // = sequential msg. $P=photo,$V=video,$S=sticker,$A=audio\n"
    header += "[LOG]\n"

    return header + body


def compress_code(code: str, mode: str, ext: str) -> str:
    """Удаление комментариев, лишних отступов и пустых строк из кода."""
    # Удаление однострочных комментариев (Python, JS, C, etc.)
    if ext in ['.py']:
        # Удаление докстрингов и комментариев
        code = re.sub(r'#.*', '', code)
        if mode in ['max', 'brutal']:
            code = re.sub(r'""".*?"""', '', code, flags=re.DOTALL)
            code = re.sub(r"'''.*?'''", '', code, flags=re.DOTALL)
    else:
        # C-style комментарии
        code = re.sub(r'//.*', '', code)
        code = re.sub(r'/\*.*?\*/', '', code, flags=re.DOTALL)

    lines = code.splitlines()
    processed_lines = []
    for line in lines:
        stripped = line.rstrip()
        if not stripped:
            continue
        
        # Сжатие отступов: в Python отступы критичны, но 4 пробела меняем на 2 (экономия токенов 50% на отступах)
        if ext == '.py':
            indent = len(line) - len(line.lstrip(' '))
            new_indent = ' ' * (indent // 2) if mode in ['max', 'brutal'] else ' ' * indent
            processed_lines.append(new_indent + stripped.lstrip(' '))
        else:
            if mode == 'brutal':
                # Для языков с фигурными скобками убираем отступы почти полностью
                processed_lines.append(stripped.strip())
            else:
                processed_lines.append(stripped)

    separator = "" if (mode == 'brutal' and ext not in ['.py']) else "\n"
    return separator.join(processed_lines)


def compress_json(text: str, mode: str) -> str:
    """Минификация JSON без единого лишнего пробела."""
    try:
        data = json.loads(text)
        return json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    except Exception:
        return text


def compress_generic_text(text: str, mode: str) -> str:
    """Сжатие общего текста, Markdown, статей."""
    # Нормализация переносов
    text = text.replace('\r\n', '\n')
    
    # Удаление невидимых unicode-символов и мусора
    text = re.sub(r'[\u200b\u200c\u200d\uFEFF]', '', text)

    # Замена множественных пробелов и табуляций на 1 пробел
    text = re.sub(r'[ \t]+', ' ', text)

    # Удаление декоративных разделителей (---, ===, ***)
    text = re.sub(r'^\s*[-=_*~]{3,}\s*$', '', text, flags=re.MULTILINE)

    if mode in ['max', 'brutal']:
        # Удаление синтаксиса жирности/курсива (модель понимает контекст и без звездочек)
        text = re.sub(r'\*{1,3}(.*?)\*{1,3}', r'\1', text)
        text = re.sub(r'_{1,3}(.*?)_{1,3}', r'\1', text)
        # Сжатие markdown-заголовков (# Title -> Title)
        text = re.sub(r'^#{1,6}\s*', '', text, flags=re.MULTILINE)

    if mode == 'brutal':
        # Вырезаем все эмодзи (колоссальная экономия токенов)
        text = re.sub(r'[\U00010000-\U0010ffff]', '', text)
        # Схлопываем все переносы строк: максимум 1 перевод строки
        text = re.sub(r'\n+', '\n', text)
    else:
        # Не больше двух переводов строк
        text = re.sub(r'\n{3,}', '\n\n', text)

    return text.strip()


# --- Главная функция оркестрации ---
def main():
    parser = argparse.ArgumentParser(
        description="LLM Token Optimizer — экстремальное сжатие контекста для Gemini / GPT"
    )
    parser.add_argument("file", nargs="?", help="Путь к исходному файлу (текст, код, лог чата)")
    parser.add_argument(
        "-m", "--mode",
        choices=["high", "max", "brutal"],
        default="max",
        help="Степень сжатия: high (аккуратный), max (баланс/высокая плотность), brutal (экстремальный)"
    )
    parser.add_argument(
        "-t", "--type",
        choices=["auto", "chat", "code", "json", "text"],
        default="auto",
        help="Тип контента (по умолчанию auto)"
    )
    parser.add_argument("-o", "--output", help="Кастомный путь выходного файла")
    parser.add_argument("--no-clip", action="store_true", help="Не копировать файл в буфер обмена")

    args = parser.parse_args()

    # 1. Поиск файла
    input_file = args.file
    if not input_file:
        # Автопоиск если файл не передан аргументом
        for cand in ["input.markdown", "input.md", "input.txt"]:
            if os.path.exists(cand):
                input_file = cand
                break
        if not input_file:
            # Ищем первый md/txt файл в текущей папке
            for f in os.listdir("."):
                if (f.endswith(".md") or f.endswith(".txt") or f.endswith(".markdown")) and "_compressed" not in f:
                    input_file = f
                    break

    if not input_file or not os.path.exists(input_file):
        print("[!] Ошибка: Файл для обработки не найден.")
        parser.print_help()
        sys.exit(1)

    # 2. Имя выходного файла: name_compressed-<mode>.ext
    dir_name, base_name = os.path.split(input_file)
    file_stem, file_ext = os.path.splitext(base_name)
    
    if args.output:
        output_file = args.output
    else:
        output_file = os.path.join(dir_name, f"{file_stem}_compressed-{args.mode}{file_ext if file_ext else '.txt'}")

    print(f"[*] Обработка: {base_name} | Режим: {args.mode.upper()}")

    with open(input_file, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()

    orig_bytes = len(content.encode("utf-8"))
    # Приблизительная оценка токенов (для смешанного кириллического/кодового текста ~ 2.5 - 3 байта на токен)
    est_orig_tokens = int(orig_bytes / 2.7)

    # 3. Определение типа
    ctype = args.type
    if ctype == "auto":
        ctype = detect_file_type(content, file_ext)
    print(f"[*] Распознан тип содержимого: {ctype.upper()}")

    # 4. Выполнение сжатия
    if ctype == "chat":
        result = compress_chat(content, args.mode)
    elif ctype == "code":
        result = compress_code(content, args.mode, file_ext)
    elif ctype == "json":
        result = compress_json(content, args.mode)
    else:
        result = compress_generic_text(content, args.mode)

    # 5. Запись результата
    with open(output_file, "w", encoding="utf-8") as f:
        f.write(result)

    new_bytes = len(result.encode("utf-8"))
    est_new_tokens = int(new_bytes / 2.7)
    ratio = orig_bytes / max(new_bytes, 1)

    print("\n" + "=" * 45)
    print(f"  ГОТОВО: {os.path.basename(output_file)}")
    print("=" * 45)
    print(f"Размер исходный:  {orig_bytes / 1024:.1f} KB  (~{est_orig_tokens} токенов)")
    print(f"Размер сжатый:    {new_bytes / 1024:.1f} KB  (~{est_new_tokens} токенов)")
    print(f"Коэффициент:      в {ratio:.2f} раз(а) эффективнее!")

    # 6. Копирование в буфер обмена Windows как файла
    if not args.no_clip:
        if copy_file_to_clipboard(output_file):
            print("\n[+] ФАЙЛ СКОПИРОВАН В БУФЕР ОБМЕНА!")
            print("    Теперь просто перейдите в Google AI Studio и нажмите Ctrl+V.")
    print("=" * 45)


if __name__ == "__main__":
    main()