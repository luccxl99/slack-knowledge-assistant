import re

SECTION_LIMIT = 2900  # Slack rejeita blocos section com mais de 3000 caracteres
_FILE_EXT = re.compile(r"\.(docx?|pptx?|xlsx?|pdf)$", re.IGNORECASE)


def escape(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def to_slack_mrkdwn(text):
    """Converte o markdown do Gemini (**negrito**, * item, # título, [t](url)) para mrkdwn do Slack."""
    text = escape(text.strip())
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", text)

    lines = []
    for line in text.split("\n"):
        bullet = re.match(r"^(\s*)[*\-+]\s+(.*)$", line)
        heading = re.match(r"^#{1,6}\s+(.*)$", line)
        if bullet:
            nested = len(bullet.group(1).expandtabs(4)) >= 2
            line = f"    ◦ {bullet.group(2)}" if nested else f"• {bullet.group(2)}"
        elif heading:
            line = f"**{heading.group(1).strip()}**"
        lines.append(line)
    text = "\n".join(lines)

    # Negrito vira placeholder para não ser confundido com itálico de um asterisco só
    text = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: "\x00" + (m.group(1) or m.group(2)) + "\x00", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"_\1_", text)
    text = text.replace("\x00", "*")
    return re.sub(r"\n{3,}", "\n\n", text)


def _split_sections(text):
    chunks, current = [], ""
    for paragraph in text.split("\n\n"):
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) <= SECTION_LIMIT:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(paragraph) > SECTION_LIMIT:
            chunks.append(paragraph[:SECTION_LIMIT])
            paragraph = paragraph[SECTION_LIMIT:]
        current = paragraph
    if current:
        chunks.append(current)
    return chunks


def _source_label(source):
    title = escape(_FILE_EXT.sub("", source["title"]).strip())
    url = source.get("url", "")
    return f"📄 <{url}|{title}>" if url.startswith("http") else f"📄 {title}"


def build_blocks(answer, sources):
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": chunk}}
        for chunk in _split_sections(to_slack_mrkdwn(answer))
    ]
    if sources:
        blocks.append({
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": _source_label(s)} for s in sources[:3]],
        })
    return blocks
