"""Check the built docs site for broken internal links.

Zensical has no strict mode yet (``zensical build --strict`` is "currently
unsupported"), so a link to a missing page, a missing heading anchor, or a
file outside ``docs/`` builds without a warning. This walks every page of the
built site and fails on any of those.

A link that leaves the site counts as broken. ``../../sciencehands/app.py``
works when the Markdown is read on GitHub but is a 404 on the published site,
so source files should be linked by their GitHub URL instead.

Usage: python scripts/ci/check_docs_links.py [SITE_DIR] [--site-url URL]
SITE_DIR defaults to ``site``; the site URL defaults to ``site_url`` in
mkdocs.yml and is used to resolve root-relative links such as ``/sciencehands/``.
Only the standard library is used, so it runs before any install.
"""

from __future__ import annotations

import argparse
import html
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse, urlsplit

HREF_RE = re.compile(r"<a\s[^>]*?href=\"([^\"]*)\"", re.IGNORECASE)
ID_RE = re.compile(r"\sid=\"([^\"]+)\"")
SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def site_url_path(config: Path) -> str:
    """The path part of ``site_url`` in mkdocs.yml, e.g. ``/sciencehands/``."""
    if not config.is_file():
        return "/"
    match = re.search(r"^site_url:\s*(\S+)", config.read_text(), re.MULTILINE)
    path = urlparse(match.group(1)).path if match else "/"
    return path if path.endswith("/") else path + "/"


def resolve(page: Path, href_path: str, root: Path, base: str) -> Path | None:
    """The file a link points at, or None if it leaves the site."""
    if href_path.startswith("/"):
        if not href_path.startswith(base):
            return None
        target = root / unquote(href_path[len(base) :])
    else:
        target = page.parent / unquote(href_path)
    target = target.resolve()
    if not target.is_relative_to(root):
        return None
    if target.is_dir():
        target = target / "index.html"
    return target


def check(root: Path, base: str) -> list[str]:
    pages = sorted(root.rglob("*.html"))
    anchors = {
        p.resolve(): {html.unescape(i) for i in ID_RE.findall(p.read_text(errors="replace"))}
        for p in pages
    }
    problems = []
    for page in pages:
        text = page.read_text(errors="replace")
        for raw in sorted(set(HREF_RE.findall(text))):
            href = html.unescape(raw)
            if not href or SCHEME_RE.match(href) or href.startswith("//"):
                continue
            # The query never names a file, and the fragment is matched against
            # ids, which are not percent-encoded.
            parts = urlsplit(href)
            path, fragment = parts.path, unquote(parts.fragment)
            where = page.relative_to(root)
            target = page.resolve() if not path else resolve(page, path, root, base)
            if target is None:
                problems.append(f"{where}: {href} leaves the site")
            elif not target.exists():
                problems.append(f"{where}: {href} does not exist")
            elif fragment and target.suffix == ".html" and fragment not in anchors.get(target, set()):
                problems.append(f"{where}: {href} has no #{fragment} anchor")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("site_dir", nargs="?", default="site")
    parser.add_argument("--site-url", help="overrides site_url from mkdocs.yml")
    args = parser.parse_args(argv)

    root = Path(args.site_dir).resolve()
    if not (root / "index.html").is_file():
        print(f"{root} has no index.html; run `zensical build` first", file=sys.stderr)
        return 2
    base = urlparse(args.site_url).path if args.site_url else site_url_path(Path("mkdocs.yml"))
    base = base if base.endswith("/") else base + "/"

    problems = check(root, base)
    for problem in problems:
        print(problem)
    pages = len(list(root.rglob("*.html")))
    print(f"{pages} pages checked, {len(problems)} broken links")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
