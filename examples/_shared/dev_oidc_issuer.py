"""A throwaway OIDC issuer on :9000 — enough of the spec to drive a real browser sign-in.

Stands in for a company IdP (Okta, Auth0, Keycloak, Entra) so the generic OIDC provider
(`OidcSignInProvider`, ADR 0050) can be exercised end to end with no Docker, no cloud tenant and no
account. `mise run server` starts it; nothing else depends on it.

**Not a product, and not a reference.** No PKCE, no consent screen, no signature anywhere, and the
login form lets the caller type their own subject and email — which is the point: it makes the
directory rules (who claims a pre-created grant, what an unverified address may do) easy to poke at
from a browser. Never point anything real at it.
"""

from fastapi import FastAPI, Form, Header
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

ISSUER = "http://localhost:9000"

app = FastAPI(title="dev OIDC issuer")

#: code -> the claims its access token will buy. In-memory and never expired: a restart is the
#: reset button, and nothing here outlives a demo.
CODES: dict[str, dict] = {}

_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>{title}</title><style>
 body {{ font: 15px/1.5 system-ui, sans-serif; max-width: 34rem; margin: 4rem auto; padding: 0 1rem;
         background: #fbfbfa; color: #1a1a19; }}
 h1 {{ font-size: 1.3rem; margin-bottom: .2rem }}
 p.sub {{ color: #6b6b68; margin-top: 0 }}
 label {{ display: block; margin: .7rem 0 }}
 input {{ width: 100%; padding: .5rem; border: 1px solid #d5d5d2; border-radius: 6px; font: inherit }}
 button {{ margin-top: 1rem; padding: .6rem 1.2rem; border: 0; border-radius: 6px;
           background: #1a1a19; color: #fff; font: inherit; cursor: pointer }}
 code {{ background: #efefec; padding: .1rem .3rem; border-radius: 4px }}
 .note {{ margin-top: 2rem; font-size: .85rem; color: #6b6b68 }}
</style></head><body>{body}</body></html>"""


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    """A landing page, because a bare 404 here reads as "the issuer is broken" when it is fine.

    Nothing consumes it — the ragbits provider only ever reads the discovery document below.
    """
    return _PAGE.format(
        title="dev OIDC issuer",
        body="""
        <h1>Dev OIDC issuer</h1>
        <p class="sub">A stand-in company IdP for local testing. It signs in anyone, as anyone.</p>
        <p>There is nothing to do here. Start a sign-in from the app — click
           <strong>Company SSO</strong> — and you will land on this issuer's login form with the
           parameters that make it a real OIDC round trip.</p>
        <p>What it serves:</p>
        <ul>
          <li><a href="/.well-known/openid-configuration"><code>/.well-known/openid-configuration</code></a>
              — the discovery document the provider reads on its first sign-in</li>
          <li><code>/authorize</code> — the login form (needs the query the app sends)</li>
          <li><code>/token</code>, <code>/userinfo</code> — redeemed server-to-server</li>
        </ul>
        <p class="note">No PKCE, no signatures, no passwords: anyone who reaches it is whoever they
           type. Never point anything real at it.</p>""",
    )


@app.get("/.well-known/openid-configuration")
def discovery() -> dict:
    return {
        "issuer": ISSUER,
        "authorization_endpoint": f"{ISSUER}/authorize",
        "token_endpoint": f"{ISSUER}/token",
        "userinfo_endpoint": f"{ISSUER}/userinfo",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "scopes_supported": ["openid", "email", "profile"],
        "claims_supported": ["sub", "email", "email_verified", "name"],
    }


@app.get("/authorize", response_class=HTMLResponse)
def authorize(
    redirect_uri: str,
    state: str,
    client_id: str = "",
    scope: str = "",
    response_type: str = "code",
    prompt: str = "",
) -> str:
    """The login form.

    Every parameter is named explicitly and every optional one has a default — a FastAPI endpoint
    cannot collect the rest with ``**kwargs`` (it reads that as one more *required* query field and
    answers 422), and an issuer that rejects an authorization request it should accept looks exactly
    like a broken provider from the browser.
    """
    return _PAGE.format(
        title="Sign in — dev issuer",
        body=f"""
        <h1>Company SSO (dev)</h1>
        <p class="sub">Sign in as anyone. This is a test issuer, not a real one.</p>
        <form method="post" action="/approve">
          <input type="hidden" name="redirect_uri" value="{redirect_uri}">
          <input type="hidden" name="state" value="{state}">
          <label>subject (<code>sub</code>, the identity the directory keys on)
            <input name="sub" value="user-1"></label>
          <label>email <input name="email" value="ada@corp.example"></label>
          <label>email verified — <code>true</code> claims a pre-created grant, anything else does not
            <input name="verified" value="true"></label>
          <button>Sign in</button>
        </form>
        <p class="note">client_id <code>{client_id or "(none)"}</code> · scope
           <code>{scope or "(none)"}</code> · response_type <code>{response_type}</code>
           {"· prompt <code>" + prompt + "</code>" if prompt else ""}</p>""",
    )


@app.post("/approve")
def approve(
    redirect_uri: str = Form(),
    state: str = Form(),
    sub: str = Form(),
    email: str = Form(),
    verified: str = Form(),
) -> RedirectResponse:
    """Mint a code for those claims and bounce back, exactly as an issuer does."""
    code = f"code-{len(CODES) + 1}"
    CODES[code] = {
        "sub": sub,
        "email": email,
        "email_verified": verified.strip().lower() in ("1", "true", "yes"),
        "name": sub.replace("-", " ").title(),
    }
    return RedirectResponse(f"{redirect_uri}?code={code}&state={state}", status_code=302)


@app.post("/token", response_model=None)
def token(code: str = Form(), grant_type: str = Form(default="authorization_code")) -> JSONResponse | dict:
    """Trade a code for an access token. Redeemable once, like the real thing."""
    claims = CODES.pop(code, None)
    if claims is None:
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    issued = f"at-{code}"
    CODES[issued] = claims
    return {"access_token": issued, "token_type": "Bearer", "expires_in": 3600}


@app.get("/userinfo", response_model=None)
def userinfo(authorization: str = Header(default="")) -> JSONResponse | dict:
    """The claims behind a token. `Header(...)` on purpose: a bare `str` default would make this a
    *query* parameter, and the endpoint would answer `{}` to every real bearer request."""
    claims = CODES.get(authorization.removeprefix("Bearer "))
    if claims is None:
        return JSONResponse({"error": "invalid_token"}, status_code=401)
    return claims


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=9000, log_level="warning")
