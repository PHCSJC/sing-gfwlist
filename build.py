#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Build a sing-box **domain** rule-set from gfwlist.

Input  : https://raw.githubusercontent.com/gfwlist/gfwlist/master/gfwlist.txt
         (a base64 blob of AutoProxy-format rules)
Output : dist/gfwlist.json   sing-box rule-set source (version 3)
         dist/gfwlist.txt    flat, human-readable pattern list
         dist/version        build timestamp, UTC, YYYYMMDDHHMM

Why convert instead of shipping gfwlist.txt
-------------------------------------------
sing-box has no AutoProxy parser. The base64 blob is useless to the core at
runtime: it has to become `domain` / `domain_suffix` / `domain_keyword`
entries before a profile can reference it. This script does that conversion
once, in CI, so the phone only ever loads a compiled rule-set.

AutoProxy -> sing-box mapping
-----------------------------
    ||example.com        host is example.com or any subdomain   -> domain_suffix
    |http://example.com  exact host only                        -> domain
    .example.com         same as ||                             -> domain_suffix
    example.com          bare token, same as ||                 -> domain_suffix
    ||goog                token with no dot: AutoProxy treats it as a
                          substring test                        -> domain_keyword
    ||cdn*.foo.com       wildcard in the host collapses to the
                          suffix                                -> domain_suffix foo.com
    @@||example.com      exception: every blacklist entry at or below it is
                          removed, because the profile must NOT proxy it
    /regex/              no regex matcher in a rule-set; the literal domain
                          inside is recovered as a keyword/suffix

Two details that silently break the list if handled naively
-----------------------------------------------------------
1. Exceptions. gfwlist ships 32 `@@` lines. `@@||fonts.gstatic.com` exists
   because that host is reachable from China and proxying it only adds
   latency. Ignore the exception and `||gstatic.com` swallows it, so fonts
   break whenever the proxy is down. A rule-set cannot express "match X
   except Y", so the pruning happens here, at build time, and is visible in
   dist/gfwlist.txt.

2. Wildcards in a path, not in a host. `||addons.mozilla.org/.../*.xpi` has a
   `*` in the path; splitting on `*` without separating the host first yields
   the "domain" `xpi`, which then keyword-matches every URL containing xpi.
   The host is isolated before any wildcard handling.
"""

import base64
import ipaddress
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone

SRC_URL = "https://raw.githubusercontent.com/gfwlist/gfwlist/master/gfwlist.txt"
UA = {"User-Agent": "sing-gfwlist-builder/1.0 (+https://github.com/PHCSJC/sing-gfwlist)"}
CACHE = "cache"
DIST = "dist"

# A hostname: >= 2 labels, last label >= 2 chars, no leading/trailing dash.
DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z0-9][a-z0-9-]{0,61}[a-z0-9]$"
)
BARE_RE = re.compile(r"^[a-z0-9_-]{2,}$")
# `a-z` / `0-9` style character classes left over from a regex body.
CHARCLASS_RE = re.compile(r"^[a-z0-9]-(?:[a-z0-9]|[a-z0-9]-[a-z0-9])")
LITERAL_DOMAIN_RE = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,63}")
LITERAL_DOTTED_RE = re.compile(r"[a-z0-9-]+\.(?=[^a-z0-9])")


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
            log("  retry %d/%d %s: %s" % (i, attempts, os.path.basename(dest), e))
    log("  FAILED  %-16s %s" % (os.path.basename(dest), last))
    return False


def is_ip(s):
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


def strip_url(u):
    """Reduce an AutoProxy token to a bare host."""
    u = u.strip()
    u = re.sub(r"^[a-z][a-z0-9+.-]*://", "", u, flags=re.I)
    u = re.split(r"[/?#]", u)[0]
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
    # The scheme must go first: `http://*.pimg.tw/` split on "/" would yield
    # the bogus host `http:`.
    body = re.sub(r"^[a-z][a-z0-9+.-]*://", "", body.strip(), flags=re.I)
    host_part = re.split(r"[/?#]", body)[0]
    if "*" in host_part:
        tail = host_part.rsplit("*", 1)[-1].lstrip(".")
        return strip_url(tail)
    return strip_url(body)


def regex_to_patterns(rx):
    """
    Recover usable patterns from an AutoProxy regex.

    A rule-set has no regex matcher, but gfwlist's two regexes are both
    "host contains this literal" tests:

        /^https?:\\/\\/[^\\/]+blogspot\\.(.*)/   -> every blogspot.<cc>
        ...\\.xn--ngstr-lra8j\\.com$            -> Google's punycode host

    Dropping them loses all blogspot mirrors, which is the single largest
    group in the list, so the literal is recovered instead.
    """
    body = rx.strip().strip("/").replace("\\/", "/").replace("\\.", ".").lower()
    out = []
    # `blogspot.` with no TLD can only be a substring test.
    for m in LITERAL_DOTTED_RE.finditer(body):
        out.append(("keyword", m.group(0).rstrip(".")))
    for m in LITERAL_DOMAIN_RE.finditer(body):
        lit = m.group(0).strip(".-")
        if CHARCLASS_RE.match(lit):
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
                # A negative regex cannot be honoured by a rule-set; report it
                # instead of pretending it was applied.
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

        # `|http://*.pimg.tw/` is an exact-anchor rule whose host is a
        # wildcard: it means "any host under pimg.tw", so the wildcard wins
        # over the anchor. Treating it as an exact host would only match the
        # bare `pimg.tw`, which no client ever requests.
        if "*" in re.sub(r"^[a-z][a-z0-9+.-]*://", "", body.strip(), flags=re.I).split("/")[0]:
            anchor = "suffix"

        host = host_of(body)

        if not host:
            skipped_other.append(raw.strip())
            continue
        if is_ip(host):
            # A bare IP cannot live in a domain rule-set; it belongs in an
            # ip_cidr rule-set. gfwlist has exactly one such line.
            skipped_ip.append(raw.strip())
            continue

        if not DOMAIN_RE.match(host):
            # `||goog` / `||gle` / `||google`: AutoProxy substring tokens.
            # Keeping them as keywords is what makes every google.<cc> and
            # googleusercontent-style host match without listing each one.
            if anchor == "suffix" and BARE_RE.match(host) and not exception:
                keyword.add(host)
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


def prune(exact, suffix, exceptions):
    """Drop blacklist entries that an `@@` exception covers."""

    def covered(d):
        for e in exceptions:
            if d == e or d.endswith("." + e):
                return e
        return None

    removed = []
    for coll in (exact, suffix):
        for d in list(coll):
            e = covered(d)
            if e:
                coll.discard(d)
                removed.append((d, e))
    return removed


def main():
    os.makedirs(CACHE, exist_ok=True)
    os.makedirs(DIST, exist_ok=True)

    blob_path = os.path.join(CACHE, "gfwlist.b64")
    if not fetch(SRC_URL, blob_path):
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
    removed = prune(exact, suffix, exceptions)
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
    # Two copies on purpose: cache/ is gitignored build scratch, dist/ is
    # committed so every weekly change shows up as a reviewable diff.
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
