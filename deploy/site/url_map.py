"""Write the global HTTPS load balancer's URL map for a single verified release."""

import argparse
import json
import re


def url_map(project: str, revision: str) -> dict:
    if not re.fullmatch(r"[a-z][a-z0-9-]+", project) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Expected a Google Cloud project ID and full Git commit SHA")
    backend = f"https://www.googleapis.com/compute/v1/projects/{project}/global/backendBuckets/ragbits-static"
    prefix = f"/releases/{revision}/"
    # The default rewrite prepends to the entire request path, including its initial slash.
    default = {
        "defaultService": backend,
        "defaultRouteAction": {"urlRewrite": {"pathPrefixRewrite": prefix.rstrip("/")}},
    }
    # The private bucket has no website index. Keep PEP 503 directory URLs intact for relative wheel links.
    rules = [
        {
            "priority": 1,
            "matchRules": [{"fullPathMatch": "/docs"}],
            "urlRedirect": {"pathRedirect": "/docs.html", "redirectResponseCode": "FOUND", "stripQuery": False},
        },
        {
            "priority": 2,
            "matchRules": [{"fullPathMatch": "/"}],
            "service": backend,
            "routeAction": {"urlRewrite": {"pathPrefixRewrite": prefix + "index.html"}},
        },
        {
            "priority": 3,
            "matchRules": [{"fullPathMatch": "/simple/"}],
            "service": backend,
            "routeAction": {"urlRewrite": {"pathPrefixRewrite": prefix + "simple/index.html"}},
        },
        {
            "priority": 4,
            "matchRules": [{"pathTemplateMatch": "/simple/{package=*}/"}],
            "service": backend,
            "routeAction": {"urlRewrite": {"pathTemplateRewrite": prefix + "simple/{package}/index.html"}},
        },
    ]
    examples = {
        "/": "index.html",
        "/docs.html": "docs.html",
        "/init": "init",
        "/simple/": "simple/index.html",
        "/simple/rb2/": "simple/rb2/index.html",
        "/cli/ragbits-linux-x86_64": "cli/ragbits-linux-x86_64",
    }
    return {
        "name": "ragbits-site",
        **default,
        "hostRules": [{"hosts": ["*"], "pathMatcher": "release"}],
        "pathMatchers": [{"name": "release", **default, "routeRules": rules}],
        "tests": [
            {
                "description": "Read " + path,
                "host": "ragbits.dev",
                "path": path,
                "service": backend,
                "expectedOutputUrl": prefix + obj,
            }
            for path, obj in examples.items()
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--revision", required=True)
    args = parser.parse_args()
    print(json.dumps(url_map(args.project, args.revision), indent=2))
