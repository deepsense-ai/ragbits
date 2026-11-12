"""A throwaway OIDC issuer on :9000 (or ``DEV_OIDC_PORT``) — enough of the spec to drive a real browser sign-in.

Stands in for a company IdP (Okta, Auth0, Keycloak, Entra) so the generic OIDC provider
(`OidcSignInProvider`, ADR 0050) can be exercised end to end with no Docker, no cloud tenant and no
account. `mise run dev` starts it; nothing else depends on it.

**Not a product, and not a reference.** No PKCE, no consent screen, and the login form lets the
caller type their own subject and email — which is the point: it makes the directory rules (who
claims a pre-created grant, what an unverified address may do) easy to poke at from a browser. Never
point anything real at it.

**The signatures, though, are real.** ragbits verifies the ID token against this issuer's published
keys and refuses one it cannot verify (ADR 0059), so an issuer that signed nothing would not be a
simpler toy — it would be one nothing can sign in against. The key is generated at startup rather
than pinned, which makes **a restart a key rotation** — the cheapest way to see the unknown-`kid`
path by hand. The first sign-in after a restart normally just works: the token names a key ragbits
does not hold, so ragbits refetches the key set at once. It is refused only when ragbits already asked
for the keys less than a minute ago — refetching on an unknown key id is floored to once a minute
per provider, because that id is three bytes an attacker chooses — and then the next attempt, a
minute on, works. `OIDC_JWKS_MIN_REFETCH_S` shortens that floor while you are poking at it.
"""

import hashlib
import os
import time

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Form, Header
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

#: ``mise run dev`` sets ``DEV_OIDC_PORT`` to the first free port from 9000, so a second checkout
#: runs its own issuer beside the first.
PORT = int(os.environ.get("DEV_OIDC_PORT") or 9000)
ISSUER = f"http://localhost:{PORT}"

app = FastAPI(title="dev OIDC issuer")

#: This issuer's signing key, for as long as the process lives. RSA-2048 rather than EC only because
#: RS256 is the algorithm every OIDC client is required to support, so a deployment debugging against
#: this issuer is debugging the common path.
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

#: Derived from the key itself, so a restart changes it — which is what makes a restart a rotation
#: rather than the same key wearing a new name.
KID = (
    "dev-"
    + hashlib.sha256(
        _KEY.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    ).hexdigest()[:8]
)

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
          <li><code>/token</code> — redeemed server-to-server, answers a signed ID token</li>
          <li><code>/jwks.json</code> — the key that signed it (new on every restart)</li>
        </ul>
        <p class="note">No PKCE, no passwords: anyone who reaches it is whoever they type. The
           signatures are real, because ragbits refuses a token it cannot verify — but the key is new
           on every restart, so restarting is a key rotation. Never point anything real at it.</p>""",
    )


@app.get("/.well-known/openid-configuration")
def discovery() -> dict:
    return {
        "issuer": ISSUER,
        "authorization_endpoint": f"{ISSUER}/authorize",
        "token_endpoint": f"{ISSUER}/token",
        "userinfo_endpoint": f"{ISSUER}/userinfo",
        "jwks_uri": f"{ISSUER}/jwks.json",
        "id_token_signing_alg_values_supported": ["RS256"],
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "scopes_supported": ["openid", "email", "profile"],
        "claims_supported": ["sub", "email", "email_verified", "name"],
    }


@app.get("/jwks.json")
def jwks() -> dict:
    """The public half of the signing key, as a JWK set — what a relying party verifies against."""
    published = jwt.algorithms.RSAAlgorithm.to_jwk(_KEY.public_key(), as_dict=True)
    return {"keys": [{**published, "kid": KID, "use": "sig", "alg": "RS256"}]}


@app.get("/authorize", response_class=HTMLResponse)
def authorize(
    redirect_uri: str,
    state: str,
    client_id: str = "",
    scope: str = "",
    response_type: str = "code",
    prompt: str = "",
    nonce: str = "",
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
          <input type="hidden" name="nonce" value="{nonce}">
          <input type="hidden" name="client_id" value="{client_id}">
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
    nonce: str = Form(default=""),
    client_id: str = Form(default="dev-client"),
) -> RedirectResponse:
    """Mint a code for those claims and bounce back, exactly as an issuer does.

    ``nonce`` and ``client_id`` are carried through from the authorization request because both end
    up *in* the ID token — the nonce as the binding to this flow, the client id as the audience — and
    a token missing either is one ragbits refuses.
    """
    code = f"code-{len(CODES) + 1}"
    CODES[code] = {
        "sub": sub,
        "email": email,
        "email_verified": verified.strip().lower() in ("1", "true", "yes"),
        "name": sub.replace("-", " ").title(),
        "nonce": nonce,
        "aud": client_id or "dev-client",
    }
    return RedirectResponse(f"{redirect_uri}?code={code}&state={state}", status_code=302)


@app.post("/token", response_model=None)
def token(code: str = Form(), grant_type: str = Form(default="authorization_code")) -> JSONResponse | dict:
    """Trade a code for a signed ID token (and an access token nothing reads). Redeemable once."""
    claims = CODES.pop(code, None)
    if claims is None:
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    issued = f"at-{code}"
    CODES[issued] = claims
    now = int(time.time())
    id_token = jwt.encode(
        {
            "iss": ISSUER,
            "aud": claims["aud"],
            "azp": claims["aud"],
            "sub": claims["sub"],
            "email": claims["email"],
            "email_verified": claims["email_verified"],
            "name": claims["name"],
            "nonce": claims["nonce"],
            "iat": now,
            "exp": now + 300,
        },
        _KEY,
        algorithm="RS256",
        headers={"kid": KID},
    )
    return {"access_token": issued, "id_token": id_token, "token_type": "Bearer", "expires_in": 3600}


@app.get("/userinfo", response_model=None)
def userinfo(authorization: str = Header(default="")) -> JSONResponse | dict:
    """The claims behind a token.

    Nothing in ragbits reads this any more — identity comes from the signed ID token (ADR 0059) — but
    it is kept because the landing page advertises it and because `curl`-ing it is the quickest way
    to see what this issuer thinks it just asserted. `Header(...)` on purpose: a bare `str` default
    would make this a *query* parameter, and the endpoint would answer `{}` to every real bearer
    request."""
    claims = CODES.get(authorization.removeprefix("Bearer "))
    if claims is None:
        return JSONResponse({"error": "invalid_token"}, status_code=401)
    return claims


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
