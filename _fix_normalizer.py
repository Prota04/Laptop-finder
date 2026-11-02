#!/usr/bin/env python3
"""One-shot cleanup of spec_normalizer.py issues (run once, then delete)."""
from pathlib import Path

p = Path("/workspace/src/services/spec_normalizer.py")
s = p.read_text(encoding="utf-8")

# 1. timezone import + drop hacky _UTC import line
s = s.replace(
    "from datetime import datetime, timedelta",
    "from datetime import datetime, timedelta, timezone",
)
s = s.replace('_UTC = __import__("datetime").timezone.utc\n\n\n', "")
s = s.replace("tzinfo=_UTC", "tzinfo=timezone.utc")

# 2. bare 'iX' pattern must require the word 'core' before it
old_bare_line = r'''        (r"\bi([3579])\b", "Intel Core i\\1", "Intel Core i"),'''
new_bare_line = r'''        (r"\b(?:intel\s+)?core\s*i([3579])\b", "Intel Core i\\1", "Intel Core i"),'''
assert old_bare_line in s, "bare iX line"
s = s.replace(old_bare_line, new_bare_line)

# 3. group substitution: replace literal \1 tokens directly (no regex at all)
old_sub = '''            groups = [g for g in m.groups()]
            canon = re.sub(
                r"\\\\(\\d)",
                lambda mm: groups[int(mm.group(1)) - 1] or "",
                tmpl,
            )
            canon = re.sub(r"\\s+", " ", canon).strip()'''
new_sub = '''            canon = tmpl
            for gi, gval in enumerate(m.groups(), start=1):
                canon = canon.replace("\\\\" + str(gi), gval or "")
            canon = re.sub(r"\\s+", " ", canon).strip()'''
assert old_sub in s, "substitution block"
s = s.replace(old_sub, new_sub)

# 4. GPU family label fix (RTX 3050 -> family 'RTX 3xx')
s = s.replace('f"RTX {model[:2]}0"', 'f"RTX {model[0]}xx"')

# 5. Integrated GPU canonical casing ("Intel Uhd Graphics" -> "Intel UHD Graphics")
old_int = '''        raw = clean_text(m.group(0)).title().replace("Iris Xe", "Iris Xe")
        canonical = raw if raw.lower().startswith("intel") else f"Intel {raw}" if "hd " in raw.lower() or "uhd" in raw.lower() else raw
        return GpuNorm(canonical, True, False, canonical)'''
new_int = '''        words = []
        for w in clean_text(m.group(0)).split():
            lw = w.lower()
            words.append(
                {"hd": "HD", "uhd": "UHD", "iris": "Iris", "xe": "Xe", "arc": "Arc",
                 "graphics": "Graphics"}.get(lw, w.title())
            )
        joined = " ".join(words)
        canonical = joined if joined.lower().startswith("intel") else f"Intel {joined}"
        return GpuNorm(canonical, True, False, canonical)'''
assert old_int in s, "integrated gpu block"
s = s.replace(old_int, new_int)

# 6. Storage capacity regex: allow unit-less numbers and Bosnian unit words
old_cap = '''_STORAGE_CAPACITY_RE = re.compile(
    r"\\b(\\d{2,4})\\s*(tb|gb|terabajta?|gigabajta?)?\\b(?!\\s*(?:ram|ddr))", re.IGNORECASE
)'''
new_cap = '''_STORAGE_CAPACITY_RE = re.compile(
    r"\\b(\\d{1,4})\\s*(tb|terabajta?|gb|gigabajta?|g)?\\b(?!\\s*(?:ram|ddr|%))",
    re.IGNORECASE,
)'''
assert old_cap in s, "capacity regex"
s = s.replace(old_cap, new_cap)

# is_tb detection robust to 'terabajta'
old_tb = '''        is_tb = unit.startswith("tb") or unit.startswith("tera") or num in (1, 2, 4) and not unit and "tb" in surrounding'''
new_tb = '''        is_tb = bool(unit) and (unit.startswith("tb") or unit.startswith("tera")) or (
            not unit and num in (1, 2, 4) and "tb" in surrounding
        )'''
assert old_tb in s, "is_tb line"
s = s.replace(old_tb, new_tb)

p.write_text(s, encoding="utf-8")
print("cleanup applied")
