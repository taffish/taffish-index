"""The visible Tool README section shared by the Index, Docker Hub and Hub pages."""
import re


HEADING = "## What's Included"
LIMIT = 12 * 1024
SHA = r"[0-9a-f]{40}"
INLINE = re.compile(r"`[^`\n]+`|\*\*[^*`<>\[\]\n]+\*\*|\[[^\[\]`*<>]+\]\(([^()\s]+)\)")
TABLE_RULE = re.compile(r":?-{3,}:?")
BLOCK = re.compile(r"(?:[#|>]|[-+]\s|\d+[.)]\s|~~~|---|===)")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def link_root(record):
    slug = record.get("repository_slug")
    source = record.get("source") or {}
    commit = source.get("commit")
    require(record.get("kind") == "tool" and isinstance(slug, str)
            and re.fullmatch(r"taffish/[A-Za-z0-9][A-Za-z0-9._-]*", slug)
            and source.get("repository", slug) == slug
            and isinstance(commit, str) and re.fullmatch(SHA, commit),
            "expected a Tool at an immutable TAFFISH release")
    return f"https://github.com/{slug}/blob/{commit}/"


def section(body, record, *, published=False, on_link=None):
    """Validate the shared Markdown subset. Only local file links are rewritten."""
    root = link_root(record)
    require(isinstance(body, str) and body and body == body.strip()
            and len(body.encode()) <= LIMIT and all(c == "\n" or c.isprintable() for c in body),
            "expected a nonempty printable section up to 12 KiB")

    def inline(text):
        def resolve(match):
            target = match[1]
            if target is None:
                return match[0]
            if published:
                require(target.startswith(root), "expected a link to the exact release")
                target = target[len(root):]
            require(re.fullmatch(r"[a-zA-Z0-9._+/-]+", target)
                    and all(part not in ("", ".", "..") for part in target.split("/")),
                    "expected a repository-relative file link")
            if on_link:
                on_link(target)
            return match[0][:match.start(1) - match.start()] + root + target + ")"

        plain = INLINE.sub("x", text)
        require(text.strip() and not re.search(r"[`\[\]*|]|://|~~|(?<!\w)_|_(?!\w)", plain)
                and "![" not in text and not re.search(r"[<>\\]", text),
                "unsupported markup (use text, inline code, bold or a local file link)")
        return INLINE.sub(resolve, text)

    result = []
    for block in body.split("\n\n"):
        lines = block.split("\n")
        require(all(s and s == s.strip() for s in lines), "unexpected whitespace or empty block")
        if lines[0].startswith("|"):
            require(all(s.endswith("|") and s.startswith("|") for s in lines),
                    "table rows need outer pipes")
            rows = [[cell.strip() for cell in s[1:-1].split("|")] for s in lines]
            require(len(rows) >= 3 and len(rows[0]) >= 2
                    and all(len(row) == len(rows[0]) for row in rows)
                    and all(TABLE_RULE.fullmatch(cell) for cell in rows[1]),
                    "expected a header, separator and matching table rows")
            result.append("\n".join("| " + " | ".join(inline(s) for s in row) + " |" for row in rows))
        elif lines[0].startswith("- "):
            require(all(s.startswith("- ") and s[2:] == s[2:].lstrip() and not BLOCK.match(s[2:])
                        for s in lines), "use one plain bullet per line")
            result.append("\n".join("- " + inline(s[2:]) for s in lines))
        else:
            require(not any(BLOCK.match(s) for s in lines),
                    "expected plain paragraphs, bullets or pipe tables")
            result.append(" ".join(inline(s) for s in lines))
    value = "\n\n".join(result)
    require(len(value.encode()) <= LIMIT, "section exceeds 12 KiB after resolving links")
    return value


def extract(text, record, *, on_link=None):
    """Return None for older READMEs. Never infer the App or version from prose."""
    lines = text.replace("\r\n", "\n").split("\n")
    if HEADING not in lines:
        return None
    pos = lines.index(HEADING)
    identity = "**TAFFISH Tool** · `{}` · `{}`".format(record["name"], record["version_id"])
    require(lines.count(HEADING) == 1 and lines.count("## Installation") == 1,
            "expected one What's Included and one Installation heading")
    end = lines.index("## Installation")
    names = [s for s in lines[:pos] if s.startswith("**TAFFISH ")]
    require(pos < end and len(names) == 1 and (names[0] == identity or names[0].startswith(identity + " · "))
            and not any(re.match(r"^\s*(?:##\s|```|~~~|<)", s) for s in lines[:pos]),
            "expected the matching Tool identity, then What's Included before Installation")
    return section("\n".join(lines[pos+1:end]).strip("\n"), record, on_link=on_link)


def validate(record):
    """Return only canonical data. A missing optional field preserves the old output."""
    if "readme" not in record:
        return None
    info = record["readme"]
    require(isinstance(info, dict) and info.keys() == {"commit", "included"}
            and isinstance(info["commit"], str) and re.fullmatch(SHA, info["commit"]),
            "invalid README source")
    body = info["included"]
    require(section(body, record, published=True) == body, "noncanonical README section")
    return body
