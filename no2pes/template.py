import hashlib
import re


class TemplateError(RuntimeError):
    pass


_PATTERNS = {
    "r": re.compile(r"^(\s*roo\s*=\s*)(\S+)(.*)$", re.IGNORECASE),
    "R": re.compile(r"^(\s*R\s*=\s*)(\S+)(.*)$", re.IGNORECASE),
    "theta": re.compile(r"^(\s*theta\s*=\s*)(\S+)(.*)$", re.IGNORECASE),
}


def format_number(value):
    text = f"{float(value):.6f}".rstrip("0").rstrip(".")
    if "." not in text:
        text += ".0"
    return text


def render_template_text(text, r, R, theta):
    values = {"r": r, "R": R, "theta": theta}
    lines = text.splitlines(keepends=True)
    counts = {key: 0 for key in _PATTERNS}
    for index, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        ending = line[len(stripped):]
        for key, pattern in _PATTERNS.items():
            match = pattern.match(stripped)
            if match:
                lines[index] = (
                    match.group(1)
                    + format_number(values[key])
                    + match.group(3)
                    + ending
                )
                counts[key] += 1
    for key, count in counts.items():
        if count == 0:
            raise TemplateError(f"template has no {key} assignment")
        if count > 1:
            raise TemplateError(f"template has {count} {key} assignments")
    return "".join(lines)


def render_template(path, r, R, theta):
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    rendered = render_template_text(text, r, R, theta)
    return (
        rendered,
        hashlib.sha256(text.encode("utf-8")).hexdigest(),
        hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
    )
