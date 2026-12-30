#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Build a sing-box **domain** rule-set from gfwlist.

Input  : https://raw.githubusercontent.com/gfwlist/gfwlist/master/gfwlist.txt
         (a base64 blob of AutoProxy-format rules)
Output : dist/gfwlist.json   sing-box rule-set source (version 3)
         dist/gfwlist.txt    flat, human-readable pattern list
         dist/version        build timestamp, UTC, YYYYMMDDHHMM

AutoProxy -> sing-box mapping
-----------------------------
    ||example.com        host is example.com or any subdomain   -> domain_suffix
    |http://example.com  exact host only                        -> domain
    .example.com         same as ||                             -> domain_suffix
    example.com          bare token, same as ||                 -> domain_suffix
    ||gle / ||goog       short bare token (<6 chars, no dot):
                         emitted as domain_suffix (matches *.gle / *.goog)
                         so it does NOT substring-match unrelated hosts such
                         as single.com, angle.cn, or eagle.com
    ||google             longer bare token (>=6 chars, no dot)  -> domain_keyword
    ||cdn*.foo.com       wildcard in the host collapses to the
                         suffix                                 -> domain_suffix foo.com
    @@||example.com      exception: exact/child blacklist entries are pruned.
                         NOTE: sing-box rule-sets cannot subtract a child
                         exception (e.g. @@||fonts.gstatic.com) from a broader
                         parent suffix (gstatic.com) via simple pruning. Any
                         such shadowed exceptions are reported in build logs so
                         profiles can add explicit direct rules if desired.
    /regex/              no regex matcher in a rule-set; literal domains inside
                         are recovered safely (generic labels filtered out).
"""

import base64
import ipaddress
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone

SRC_URL = "https://raw.githubusercontent.com/gfwlist/gfwlist/master/gfwlist.txt"
SRC_URLS = [
    SRC_URL,
    "https://cdn.jsdelivr.net/gh/gfwlist/gfwlist@master/gfwlist.txt",
    "https://gcore.jsdelivr.net/gh/gfwlist/gfwlist@master/gfwlist.txt",
]
UA = {"User-Agent": "sing-gfwlist-builder/1.1 (+https://github.com/PHCSJC/sing-gfwlist)"}
CACHE = "cache"
DIST = "dist"

# A hostname: >= 2 labels, last label >= 2 chars, no leading/trailing dash.
DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z0-9][a-z0-9-]{0,61}[a-z0-9]$"
)
BARE_RE = re.compile(r"^[a-z0-9_-]{2,}$")
# Minimum length for emitting a bare token or regex literal as domain_keyword.
# Shorter tokens (notably "gle" and "goog") act as TLD suffixes in practice and
# cause massive false positives as substrings (single.*, angle.*, eagle.*).
MIN_KEYWORD_LEN = 6
# Extra custom suffixes always forced via remote DNS + proxy (survives upstream rebuilds).
EXTRA_DOMAIN_SUFFIX = (
    "google.cn",
    "googleapis.cn",
    "gstatic.cn",
)
GENERIC_KEYWORDS = frozenset({
    "www", "http", "https", "com", "net", "org", "edu", "gov", "mil",
    "cn", "io", "co", "app", "dev", "api", "cdn", "static", "img",
    "mail", "blog", "news", "web", "mobile", "html", "index", "login",
    "search", "download", "forum", "video", "music", "media", "cloud",
})
# `a-z` / `0-9` style character classes left over from a regex body.
CHARCLASS_RE = re.compile(r"^[a-z0-9]-(?:[a-z0-9]|[a-z0-9]-[a-z0-9])")
LITERAL_DOMAIN_RE = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,63}")
LITERAL_DOTTED_RE = re.compile(r"[a-z0-9-]+\.(?=[^a-z0-9])")
SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*://", re.I)


def log(msg):
    print(msg, flush=True)


def fetch(url, dest, attempts=3):
    last = None
    for i in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=180) as r:
                data = r.read()
            if not data:
                raise ValueError("empty response")
            with open(dest, "wb") as f:
                f.write(data)
            log("  fetched %-16s %8d bytes" % (os.path.basename(dest), len(data)))
            return True
        except Exception as e:  # noqa: BLE001 - reported, then retried
            last = e
            log("  retry %d/%d %s (%s): %s" % (i, attempts, os.path.basename(dest), url, e))
            if i < attempts:
                time.sleep(i * 2)
    log("  FAILED  %-16s %s" % (os.path.basename(dest), last))
    return False


def is_ip(s):
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


def split_host_part(body):
    """Strip scheme and cut at path/query/fragment boundary."""
    stripped = SCHEME_RE.sub("", body.strip())
    return re.split(r"[/?#]", stripped)[0]


def strip_url(u):
    """Reduce an AutoProxy token to a bare host."""
    u = split_host_part(u)
    u = u.split("@")[-1]
    if u.startswith("["):          # [::1]:443
        u = u.split("]")[0].lstrip("[")
    elif ":" in u:                 # host:port
        u = u.split(":")[0]
    return u.lower().rstrip(".")


def host_of(body):
    """
    Extract the host from an AutoProxy body, collapsing a wildcard host.

    `cdn*.i-scmp.com`            -> `i-scmp.com`
    `http://*.pimg.tw/`          -> `pimg.tw`
    `addons.mozilla.org/x/*.xpi` -> `addons.mozilla.org` (the `*` is a path)
    """
    host_part = split_host_part(body)
    if "*" in host_part:
        tail = host_part.rsplit("*", 1)[-1].lstrip(".")
        return strip_url(tail)
    return strip_url(host_part)


def regex_to_patterns(rx):
    """
    Recover usable patterns from an AutoProxy regex.

    Guarded against overly generic or short literal fragments (e.g. `www.`,
    `com.`, `http.`) that would match huge swathes of unrelated traffic if
    emitted as `domain_keyword`.
    """
    body = rx.strip().strip("/").replace("\\/", "/").replace("\\.", ".").lower()
    out = []
    for m in LITERAL_DOTTED_RE.finditer(body):
        lit = m.group(0).rstrip(".")
        if len(lit) < MIN_KEYWORD_LEN or lit in GENERIC_KEYWORDS:
            continue
        out.append(("keyword", lit))
    for m in LITERAL_DOMAIN_RE.finditer(body):
        lit = m.group(0).strip(".-")
        if CHARCLASS_RE.match(lit):
            continue
        if not DOMAIN_RE.match(lit):
            continue
        out.append(("suffix", lit))
    return out


def parse(text):
    exact, suffix, keyword = set(), set(), set()
    exceptions = set()
    skipped_regex, skipped_ip, skipped_other = [], [], []

    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("!") or s.startswith("["):
            continue

        exception = s.startswith("@@")
        if exception:
            s = s[2:].strip()

        if s.startswith("/") and s.endswith("/"):
            if exception:
                skipped_regex.append("@@" + s)
                continue
            patterns = regex_to_patterns(s)
            if not patterns:
                skipped_regex.append(s)
                continue
            for kind, lit in patterns:
                (keyword if kind == "keyword" else suffix).add(lit)
            continue

        if s.startswith("||"):
            anchor, body = "suffix", s[2:]
        elif s.startswith("|"):
            anchor, body = "exact", s[1:]
        else:
            anchor, body = "suffix", s

        # Use the exact same host boundary splitting (`[/?#]`) as host_of(),
        # so wildcards in query/fragment do not flip an exact anchor to suffix.
        if "*" in split_host_part(body):
            anchor = "suffix"

        host = host_of(body)

        if not host:
            skipped_other.append(raw.strip())
            continue
        if is_ip(host):
            skipped_ip.append(raw.strip())
            continue

        if not DOMAIN_RE.match(host):
            # Bare tokens without a dot (e.g. `||gle`, `||goog`, `||google`).
            # Short tokens (< 6 chars) are emitted as `domain_suffix` so they
            # match the TLD (`*.gle`, `*.goog`) instead of substring-matching
            # unrelated hosts like `single.com` or `angle.cn`.
            if anchor == "suffix" and BARE_RE.match(host) and not exception:
                if len(host) >= MIN_KEYWORD_LEN and host not in GENERIC_KEYWORDS:
                    keyword.add(host)
                else:
                    suffix.add(host)
            else:
                skipped_other.append(raw.strip())
            continue

        if exception:
            exceptions.add(host)
        elif anchor == "exact":
            exact.add(host)
        else:
            suffix.add(host)

    return exact, suffix, keyword, exceptions, skipped_regex, skipped_ip, skipped_other


def prune(exact, suffix, keyword, exceptions):
    """
    Drop blacklist entries that are equal to or subdomains of an `@@` exception.
    Also report exceptions that remain shadowed by a broader parent suffix or
    keyword, since a plain rule-set cannot subtract them from the parent rule.
    """

    def covered_by_exception(d):
        for e in exceptions:
            if d == e or d.endswith("." + e):
                return e
        return None

    removed = []
    for coll in (exact, suffix):
        for d in list(coll):
            e = covered_by_exception(d)
            if e:
                coll.discard(d)
                removed.append((d, e))

    shadowed = []
    for e in sorted(exceptions):
        reasons = []
        for s in sorted(suffix):
            if e == s or e.endswith("." + s):
                reasons.append("suffix:" + s)
        for k in sorted(keyword):
            if k in e:
                reasons.append("keyword:" + k)
        if reasons:
            shadowed.append((e, reasons))

    return removed, shadowed


def main():
    os.makedirs(CACHE, exist_ok=True)
    os.makedirs(DIST, exist_ok=True)

    blob_path = os.path.join(CACHE, "gfwlist.b64")
    fetched = False
    for u in SRC_URLS:
        if fetch(u, blob_path):
            fetched = True
            break
    if not fetched:
        if os.path.exists(blob_path):
            log("  -> using cached copy")
        else:
            log("ERROR: gfwlist unavailable and no cache")
            return 1

    try:
        text = base64.b64decode(open(blob_path, "rb").read()).decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        log("ERROR: gfwlist is not valid base64: %s" % e)
        return 1

    exact, suffix, keyword, exceptions, rx, ips, other = parse(text)
    removed, shadowed = prune(exact, suffix, keyword, exceptions)
    suffix.update(EXTRA_DOMAIN_SUFFIX)
    suffix -= exact

    if not exact and not suffix and not keyword:
        log("ERROR: nothing parsed")
        return 1

    rules = {}
    if exact:
        rules["domain"] = sorted(exact)
    if suffix:
        rules["domain_suffix"] = sorted(suffix)
    if keyword:
        rules["domain_keyword"] = sorted(keyword)

    src = {"version": 3, "rules": [rules]}
    for path in (os.path.join(CACHE, "rule-set-src.json"),
                 os.path.join(DIST, "gfwlist.json")):
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(src, f, ensure_ascii=False, separators=(",", ":"))

    log("")
    log("  domain (exact)   : %d" % len(exact))
    log("  domain_suffix    : %d" % len(suffix))
    log("  domain_keyword   : %d %s" % (len(keyword), sorted(keyword)))
    log("  exceptions       : %d" % len(exceptions))
    log("  pruned           : %d %s" % (len(removed), ["%s<=@@%s" % r for r in removed]))
    log("  shadowed (note)  : %d" % len(shadowed))
    for e, reasons in shadowed:
        log("    @@%s shadowed by %s" % (e, ", ".join(reasons)))
    log("  skipped regex    : %d %s" % (len(rx), rx))
    log("  skipped IP       : %d %s" % (len(ips), ips))
    log("  skipped other    : %d %s" % (len(other), other))

    txt_path = os.path.join(DIST, "gfwlist.txt")
    with open(txt_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# sing-box domain rule-set generated from gfwlist\n")
        f.write("# source: %s\n#\n" % SRC_URL)
        f.write("# [domain] exact host match\n")
        for d in sorted(exact):
            f.write(d + "\n")
        f.write("#\n# [domain_suffix] host and every subdomain\n")
        for d in sorted(suffix):
            f.write(d + "\n")
        f.write("#\n# [domain_keyword] substring match\n")
        for d in sorted(keyword):
            f.write(d + "\n")
    log("  wrote %s" % txt_path)

    ver = datetime.now(timezone.utc).strftime("%Y%m%d%H%M")
    with open(os.path.join(DIST, "version"), "w", encoding="utf-8", newline="\n") as f:
        f.write(ver + "\n")
    log("  version: %s" % ver)
    return 0


if __name__ == "__main__":
    sys.exit(main())
