"""Update the existing ragbits.dev map and retain old wheel URLs for locked projects."""

import json
import re
import sys
from pathlib import Path


def promote(live, project, revision, version, digest):
    if not re.fullmatch(r"[a-z][a-z0-9-]+", project) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Invalid project or revision")
    if not re.fullmatch(r"2\.\d+\.\d+(rc\d+)?", version) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Invalid version or digest")
    backend = f"https://www.googleapis.com/compute/v1/projects/{project}/global/backendBuckets/ragbits-static"
    (matcher,) = live["pathMatchers"]
    if (
        live["name"] != "ragbits-site"
        or matcher["name"] != "release"
        or live["defaultService"] != backend
        or matcher["defaultService"] != backend
    ):
        raise ValueError("Unexpected site backend")
    old = matcher["defaultRouteAction"]["urlRewrite"]["pathPrefixRewrite"]
    if not re.fullmatch(r"/releases/[a-f0-9]{40}(-[a-f0-9]{64})?", old):
        raise ValueError("Unknown release prefix")
    prefix = f"/releases/{revision}-{digest}"
    # Output-only fields, which gcloud refuses in an imported map.
    for field in ("creationTimestamp", "selfLink", "kind", "id", "fingerprint", "status"):
        live.pop(field, None)
    for obj in (live, matcher):
        obj["defaultRouteAction"]["urlRewrite"]["pathPrefixRewrite"] = prefix
    rules = matcher["routeRules"]
    # Preserve the initial site's legacy asset paths across all subsequent promotions.
    if len(rules) == 4:
        for folder in ("wheels", "cli", "chat"):
            rules.append(
                {
                    "priority": len(rules) + 1,
                    "matchRules": [{"prefixMatch": f"/{folder}/"}],
                    "service": backend,
                    "routeAction": {"urlRewrite": {"pathPrefixRewrite": f"{old}/{folder}/"}},
                }
            )
        for pattern, target in [
            ("simple/", "simple/index.html"),
            ("simple/{package=*}/", "simple/{package}/index.html"),
        ]:
            base = "/versions/{tag=*}/"
            rules.append(
                {
                    "priority": len(rules) + 1,
                    "matchRules": [{"pathTemplateMatch": base + pattern}],
                    "service": backend,
                    "routeAction": {"urlRewrite": {"pathTemplateRewrite": "/versions/{tag}/" + target}},
                }
            )
        rules.append({"priority": 10, "matchRules": [{"prefixMatch": "/versions/"}], "service": backend})
    # Recipes are published apart from releases, so no promotion or rollback may move them.
    if len(rules) == 10:
        rules.append({"priority": 11, "matchRules": [{"prefixMatch": "/recipes/"}], "service": backend})
    if sorted(r["priority"] for r in rules) != list(range(1, 12)):
        raise ValueError("Review unexpected route rules before switching")
    for rule in rules:
        if rule["priority"] in (2, 3, 4):
            rewrite = rule["routeAction"]["urlRewrite"]
            (key,) = rewrite
            if not rewrite[key].startswith(old + "/"):
                raise ValueError("Unexpected release rewrite")
            rewrite[key] = prefix + rewrite[key][len(old) :]
    base = f"/versions/v{version}"
    cases = {
        "/": prefix + "/index.html",
        "/init": prefix + "/init",
        "/version": prefix + "/version",
        "/docs.html": prefix + "/docs.html",
        "/simple/rb2/": prefix + "/simple/rb2/index.html",
        base + "/simple/rb2/": base + "/simple/rb2/index.html",
        base + "/SHA256SUMS": base + "/SHA256SUMS",
        "/recipes/v1/index.json": "/recipes/v1/index.json",
        "/recipes/v1/recipes.txt": "/recipes/v1/recipes.txt",
    }
    live["tests"] = [
        {"host": "ragbits.dev", "path": path, "service": backend}
        # Google reports an empty output URL for a path that is served unchanged.
        | ({} if target == path else {"expectedOutputUrl": target})
        for path, target in cases.items()
    ]
    return live


if __name__ == "__main__":
    print(json.dumps(promote(json.loads(Path(sys.argv[1]).read_text()), *sys.argv[2:]), indent=2))
